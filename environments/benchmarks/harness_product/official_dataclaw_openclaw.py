"""Keyless WSL driver for the pinned OpenClaw task. Never starts grading or a remote model."""
from base64 import b64decode, b64encode
from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from time import monotonic, sleep
from uuid import uuid4

from .official_dataclaw_native import CASES, TAG, RELEASE_SHA256, components, openclaw_security, pinned_image
from .official_dataclaw_relay import Budget, ENDPOINT, TOKEN, OpenClawCommands, relay
from .paper_deepseek import MODEL


class Bridge(Budget):
    """Transport official requests over the parent pipe. No user keys in WSL or the task."""
    def respond(self, body):
        print("TURN " + b64encode(body).decode("ascii"), flush=True)
        reply = sys.stdin.buffer.readline(16 * 1024 * 1024)
        if not reply or reply == b"DENY\n":
            raise ValueError("Native decision unavailable")
        return b64decode(reply.strip(), validate=True)


def docker(*cmd, timeout=90):
    return subprocess.check_output(["docker", *cmd], timeout=timeout)


def run(bank, out):
    info = json.loads((out / "report.json").read_bytes())
    key, = info["expected"]
    if (key not in CASES or info["release_sha256"] != RELEASE_SHA256
            or ("prior" in info and ("sample" in info or not info["prior"][key]["eligible"]))
            or ("prior" not in info and info.get("sample") != key)):
        raise ValueError("Not the approved original task")
    image = info["image"]
    if image != pinned_image(TAG):
        raise ValueError("Official Docker tag changed")
    public = out / "public-workspace"
    dest = out / key
    dest.mkdir()
    os.environ.update(OPENCLAW_CUSTOM_API_KEY=TOKEN, OPENCLAW_CUSTOM_MODEL_ID=MODEL,
                      OPENCLAW_CUSTOM_BASE_URL=ENDPOINT, PYTHON_DOTENV_DISABLED="1")
    with TemporaryDirectory() as tmp:
        root = Path(tmp)
        with components._checked_archive(bank, "dataclawbench") as z:
            for name in ("dataclaw/__init__.py", "dataclaw/lib_tasks.py", "dataclaw/utils/__init__.py",
                         "dataclaw/utils/docker_utils.py", "dataclaw/utils/grading.py",
                         "dataclaw/utils/process_grading.py", f"tasks/{key}.md"):
                path = root / name
                path.parent.mkdir(exist_ok=True, parents=True)
                path.write_bytes(components._archive_member(z, name))
        sys.path.insert(0, str(root))
        from dataclaw.lib_tasks import TaskLoader
        from dataclaw.utils import docker_utils as api
        from dataclaw.utils.grading import _final_assistant_text
        from dataclaw.utils.process_grading import parse_trajectory

        task = TaskLoader(root / "tasks").load_task(root / f"tasks/{key}.md")
        if (task.task_id != key or task.timeout_seconds != 1200 or task.prompt != (out / "prompt.txt").read_text()
                or api.OPENCLAW_CUSTOM_API_KEY != TOKEN or api.OPENCLAW_CUSTOM_BASE_URL != ENDPOINT
                or any((api.OPENROUTER_API_KEY, api.OPENAI_API_KEY, api.ANTHROPIC_API_KEY, api.GEMINI_API_KEY,
                        api.BRAVE_API_KEY, api.JUDGE_CUSTOM_API_KEY))
                or not Path(api.__file__).resolve().is_relative_to(root)):
            raise ValueError("Upstream configuration mismatch")
        if (len(task.workspace_files) != 19 or any(f["source"] != f["dest"] for f in task.workspace_files)
                or {f["dest"] for f in task.workspace_files} != set(info["workspace_sha256"])):
            raise ValueError("Unexpected workspace")
        tag = "dara-openclaw-" + uuid4().hex
        api.subprocess = OpenClawCommands(tag)
        gateway = agent = None
        started = monotonic()
        docker("run", "-d", "--name", tag, *openclaw_security(), image)
        try:
            cfg, = json.loads(docker("inspect", tag))
            host = cfg["HostConfig"]
            if (host["NetworkMode"] != "none" or not host["ReadonlyRootfs"] or host["CapDrop"] != ["ALL"]
                    or host["Privileged"] or host["PortBindings"] or host["Binds"] or not host["AutoRemove"]):
                raise ValueError("Unsafe container")
            docker("exec", tag, "mkdir", "-p", "/root/.openclaw")
            api.setup_workspace(tag, task.workspace_files, public)
            probe = """import hashlib, json, pathlib, os
root=pathlib.Path('/tmp_workspace')
assert pathlib.Path('/root/.openclaw/workspace').resolve()==root
assert not pathlib.Path('/var/run/docker.sock').exists()
assert not any(k.endswith(('_KEY','_SECRET','_PASSWORD','_TOKEN')) for k in os.environ)
assert os.listdir('/sys/class/net')==['lo']
print(json.dumps({str(p.relative_to(root)):hashlib.sha256(p.read_bytes()).hexdigest()
      for p in root.rglob('*') if p.is_file()}))"""
            checked = json.loads(docker("exec", tag, "python3", "-c", probe))
            if checked != info["workspace_sha256"]:
                raise ValueError("Native source files differ")
            with relay(tag, Bridge(dest, None)):
                api.onboard_openclaw(tag)
                gateway = api.start_gateway(tag, dest / "gateway.log")
                until = monotonic() + 60
                while monotonic() < until:
                    if gateway.poll() is not None:
                        raise RuntimeError("Gateway exited")
                    ready = docker("exec", tag, "python3", "-c",
                                   f"import socket;print(socket.socket().connect_ex(('127.0.0.1',{api.GATEWAY_PORT})))")
                    if ready.strip() == b"0":
                        break
                    sleep(1)
                else:
                    raise TimeoutError("Gateway not ready")
                api.set_model(tag, MODEL)
                # Same default main agent, chat session, workspace and timeout as run_single_task.
                agent = api.run_agent_message(tag, task.prompt, task.timeout_seconds, dest / "agent.log")
                agent.wait(timeout=task.timeout_seconds)
                transcript = api.collect_transcript(tag, dest)
                if agent.returncode or not transcript or not transcript.is_file() or api.detect_transcript_errors(transcript):
                    raise RuntimeError("Incomplete native agent run")
                answer = _final_assistant_text(transcript)
                trajectory = parse_trajectory(transcript)
                if not answer or not trajectory:
                    raise RuntimeError("No native delivery")
                result = dict(id=key, complete_trace=True, answer=answer, steps=len(trajectory),
                              usage=api.extract_usage_from_jsonl(transcript), seconds=monotonic()-started,
                              transcript_sha256=sha256(transcript.read_bytes()).hexdigest())
                (dest / "native.json").write_text(json.dumps(result, indent=2, ensure_ascii=False))
        finally:
            for proc in (agent, gateway):
                if proc is not None:
                    if proc.poll() is None:
                        proc.terminate()
                    api.close_proc_log(proc)
            docker("rm", "-fv", tag)
    print("CLOSED", flush=True)


if __name__ == "__main__":
    if os.name == "nt" or any(key.endswith(("_KEY", "_TOKEN", "_PASSWORD")) for key in os.environ):
        raise RuntimeError("Use an isolated WSL environment")
    run(*(Path(s).resolve(strict=True) for s in sys.argv[1:]))
