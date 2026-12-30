"""Bound the original OpenClaw judge to a single DeepSeek completion per phase.

The container has only loopback. A Docker exec pipe carries HTTP bodies, never the account key.
"""
from base64 import b64decode, b64encode
from contextlib import contextmanager
from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path
import subprocess
import tarfile
from threading import Thread
from urllib.request import build_opener, HTTPRedirectHandler, Request

from . import paper_deepseek as ds

ENDPOINT = "http://127.0.0.1:17514/v1"
TOKEN = "dataclaw-local-only"


class OpenClawCommands:
    """Send official 0600 temporary files with the container user's UID, without adding capabilities."""

    def __init__(self, tag):
        self.tag = tag

    def __getattr__(self, name):
        return getattr(subprocess, name)

    def run(self, cmd, *args, **kwargs):
        if isinstance(cmd, list) and len(cmd) == 4 and cmd[:2] == ["docker", "cp"]:
            for path in ("/root/.openclaw/openclaw.json", "/tmp/judge_prompt.txt", "/tmp/agent_prompt.txt"):
                if cmd[3] != self.tag + ":" + path:
                    continue
                body = Path(cmd[2]).read_bytes()
                buf = BytesIO()
                with tarfile.open(fileobj=buf, mode="w") as package:
                    item = tarfile.TarInfo(Path(path).name)
                    item.mode, item.size = 0o600, len(body)
                    package.addfile(item, BytesIO(body))
                options = {k: v for k, v in kwargs.items() if k not in ("text", "encoding")}
                result = subprocess.run(["docker", "cp", "-", self.tag + ":" + Path(path).parent.as_posix() + "/"],
                                        *args, input=buf.getvalue(), **options)
                if kwargs.get("text") or kwargs.get("encoding"):
                    for key in ("stdout", "stderr"):
                        data = getattr(result, key)
                        if data is not None:
                            setattr(result, key, data.decode(kwargs.get("encoding") or "utf-8", "replace"))
                return result
        return subprocess.run(cmd, *args, **kwargs)


SERVER = r"""
from base64 import b64decode, b64encode
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        n = int(self.headers.get("content-length", "0"))
        if (self.path != "/v1/chat/completions" or not 0 < n <= 4194304 or
                self.headers.get("authorization") != "Bearer dataclaw-local-only"):
            self.send_error(403)
            return
        raw = self.rfile.read(n)
        print(b64encode(raw).decode(), flush=True)
        status, data = json.loads(input())
        response = b64decode(data)
        self.send_response(status)
        self.send_header("Content-Type", "text/event-stream" if json.loads(raw).get("stream") else "application/json")
        self.send_header("Content-Length", str(len(response)))
        self.end_headers()
        self.wfile.write(response)
server = HTTPServer(("127.0.0.1", 17514), Handler)
print("ready", flush=True)
server.serve_forever()
"""


class DirectOnly(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def forward(secret, body):
    request = Request(ds.BASE + "/chat/completions", data=body,
                      headers={"Authorization": "Bearer " + secret, "Content-Type": "application/json"})
    with build_opener(DirectOnly()).open(request, timeout=240) as response:
        return response.read(16 * 1024 * 1024)


def host_pipe(body):
    """A credential-free Linux child sends one authorized judge request to its parent."""
    import sys
    print("GRADE " + b64encode(body).decode("ascii"), flush=True)
    reply = sys.stdin.buffer.readline(24 * 1024 * 1024)
    if not reply or reply.strip() == b"DENY":
        raise RuntimeError("Judge transport declined")
    return b64decode(reply.strip(), validate=True)


class Budget:
    def __init__(self, out, send):
        self.out = out
        self.send = send
        self.phase = None

    def respond(self, body):
        request = json.loads(body)
        if (request.get("model") != ds.MODEL or request.get("n", 1) != 1 or not request.get("messages")
                or self.phase not in ("outcome", "process")):
            raise ValueError("Unexpected judge request")
        limit = request.get("max_tokens", request.get("max_completion_tokens"))
        if type(limit) is not int or not 0 < limit <= 16384:
            raise ValueError("Unexpected judge token budget")
        with (self.out / (self.phase + "-request.json")).open("x", encoding="utf-8") as stream:
            json.dump(dict(model=ds.MODEL, max_tokens=limit, sha256=sha256(body).hexdigest()), stream)
        return self.send(body)

    def handle(self, proc):
        for line in proc.stdout:
            try:
                result = [200, b64encode(self.respond(b64decode(line.strip(), validate=True))).decode()]
            except Exception:
                result = [403, ""]
            proc.stdin.write(json.dumps(result).encode() + b"\n")
            proc.stdin.flush()


@contextmanager
def relay(tag, budget):
    with subprocess.Popen(["docker", "exec", "-i", tag, "python3", "-u", "-c", SERVER],
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as proc:
        try:
            if proc.stdout.readline().strip() != b"ready":
                raise RuntimeError("OpenClaw local relay failed")
            handler = Thread(target=budget.handle, args=(proc,), daemon=True)
            handler.start()
            yield
        finally:
            proc.terminate()


def grade(upstream, task, source, target, image, send):
    from uuid import uuid4
    from unittest.mock import patch
    from dataclaw.utils import docker_utils, grading
    from dataclaw.utils.grading import _final_assistant_text

    from .official_dataclaw_judge import bound_trace
    from .official_dataclaw_native import openclaw_security

    key = task.task_id
    transcript, answer = bound_trace(source, key)
    if _final_assistant_text(transcript) != answer or not upstream.parse_trajectory(transcript):
        raise ValueError("Incomplete agent trace")
    target.mkdir()
    tag = "dara-dataclaw-judge-" + uuid4().hex
    gateway = None
    budget = Budget(target, send)
    subprocess.run(["docker", "run", "-d", "--name", tag, *openclaw_security(), image],
                   check=True, capture_output=True)
    try:
        workspace = source / "public-workspace"
        if (len(task.workspace_files) != 19 or any(f["source"] != f["dest"] for f in task.workspace_files)
                or {f["dest"] for f in task.workspace_files} != {
                    p.relative_to(workspace).as_posix() for p in workspace.rglob("*") if p.is_file()}):
            raise ValueError("Unexpected upstream workspace layout")
        subprocess.run(["docker", "exec", tag, "mkdir", "-p", "/root/.openclaw"],
                       check=True, capture_output=True)
        upstream.setup_workspace(tag, task.workspace_files, workspace)
        subprocess.run(["docker", "exec", tag, "test", "/root/.openclaw/workspace", "-ef", "/tmp_workspace"],
                       check=True, capture_output=True)
        commands = OpenClawCommands(tag)
        with (relay(tag, budget), patch.object(docker_utils, "subprocess", commands),
              patch.object(grading, "subprocess", commands)):
            upstream.onboard_openclaw(tag)
            gateway = upstream.start_gateway(tag, target / "gateway.log")
            upstream.set_model(tag, ds.MODEL)
            budget.phase = "outcome"
            outcome = upstream.grade_task(container_id=tag, task_id=key, task_prompt=task.prompt,
                                          expected_behavior=task.expected_behavior,
                                          grading_criteria=task.grading_criteria,
                                          llm_judge_rubric=task.llm_judge_rubric,
                                          agent_transcript_path=transcript, output_dir=target,
                                          judge_model=ds.MODEL)
            (target / "score.json").write_text(json.dumps(outcome.to_dict(), indent=2), encoding="utf-8")
            budget.phase = "process" if outcome.score < 1 else None
            gold = upstream._load_gold_process_data(task)
            process = upstream._run_process_grading(container_id=tag, task_id=key, transcript_path=transcript,
                                                    gold_data=gold, outcome_score=outcome.score, output_dir=target)
            budget.phase = None
            return dict(outcome=outcome.to_dict(), process=process)
    finally:
        if gateway is not None:
            gateway.terminate()
            upstream.close_proc_log(gateway)
        upstream.remove_container(tag)


def check_native_worker(info, key, *, live):
    """Admit only verified, complete native decisions from one recovery session."""
    rows = info["turns"]
    calls = info["calls"]
    result = info["items"][key]
    if (info["live"] is not live or not 1 <= len(rows) == len(calls) <= 40
            or info["max_output_tokens"] != 16384 or not result.get("complete_trace")
            or result["usage"]["request_count"] != len(rows) or not result["answer"]
            or rows[-1]["actions"] or any(not r["actions"] for r in rows[:-1])
            or any(not r["verified"] or r["attempts"] != 1 or r["errors"]
                   or r["model"] not in ((ds.MODEL, ds.RELEASE) if live else ("scripted",))
                   for r in rows)
            or any(c["blocked_fixture_label"] for c in calls)):
        raise ValueError("Incomplete native decision chain")


def main():
    import argparse
    from functools import partial
    import os
    from pathlib import Path
    import sys
    from tempfile import TemporaryDirectory
    from unittest.mock import patch

    from .official_dataclaw_judge import stage, CASES
    from .official_dataclaw_native import TAG, RELEASE_SHA256, pinned_image
    from .official_dataclaw_recovery import SOURCE_TAG, DOCKERFILE, SUBMISSIONS

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("check", "judge"))
    parser.add_argument("--host-pipe", action="store_true")
    for arg in ("bank", "run", "out"):
        parser.add_argument("--" + arg, type=Path, required=True)
    args = parser.parse_args()
    out = args.out.resolve()
    out.mkdir(parents=True, exist_ok=False)
    info = json.loads((args.run / "report.json").read_bytes())
    cases = tuple(info["expected"])
    native = info.get("protocol") == "openclaw-native-worker"
    if "sample" in info:
        if (not native or "prior" in info or info["sample"] not in CASES or cases != (info["sample"],)
                or info["max_solver_requests"] != 40):
            raise ValueError("Unexpected native sample")
        check_native_worker(info, cases[0], live=args.action == "judge")
    elif "prior" in info:
        eligible = tuple(k for k, digest in zip(CASES, SUBMISSIONS, strict=True)
                         if info["prior"][k]["eligible"] and info["prior"][k]["prior_sha256"] == digest)
        if cases != eligible or len(eligible) != 1 or info["max_solver_requests"] != (40 if native else 3):
            raise ValueError("Refuse a changed recovery selection")
        if native:
            check_native_worker(info, cases[0], live=args.action == "judge")
    elif cases != CASES or native:
        raise ValueError("Unexpected task selection")
    if args.action == "judge" and os.name == "nt":
        raise ValueError("Run from the isolated Linux environment")
    private = os.environ.pop(ds.KEY, "")
    if args.host_pipe and (private or args.action != "judge" or not native):
        raise ValueError("Host pipe requires a keyless isolated native grading session")
    profile = dict(OPENCLAW_CUSTOM_BASE_URL=ENDPOINT, OPENCLAW_CUSTOM_MODEL_ID=ds.MODEL,
                   OPENCLAW_CUSTOM_API_KEY=TOKEN, JUDGE_MODEL=ds.MODEL, PYTHON_DOTENV_DISABLED="1")
    clean = {k: v for k, v in os.environ.items() if k in ("PATH", "HOME", "LANG", "SystemRoot", "TMP", "TEMP")}
    with TemporaryDirectory(dir=out) as tmp, patch.dict(os.environ, {**clean, **profile}, clear=True):
        root = Path(tmp)
        stage(args.bank, root, cases=cases)
        sys.path.insert(0, str(root))
        from dataclaw.eval import run_batch as upstream
        from dataclaw.utils import docker_utils, grading

        if (not Path(upstream.__file__).resolve().is_relative_to(root)
                or docker_utils.OPENCLAW_CUSTOM_BASE_URL != ENDPOINT
                or docker_utils.OPENCLAW_CUSTOM_MODEL_ID != ds.MODEL
                or docker_utils.OPENCLAW_CUSTOM_API_KEY != TOKEN
                or upstream.DEFAULT_JUDGE_MODEL != ds.MODEL):
            raise ValueError("Unexpected provider configuration")
        loader = upstream.TaskLoader(root / "tasks")
        tasks = [loader.load_task(root / f"tasks/{k}.md") for k in cases]
        if any(not task.llm_judge_rubric or not upstream._load_gold_process_data(task) for task in tasks):
            raise ValueError("Missing judge materials")
        meta = dict(tasks=cases, image=info["image"], custom_model=ds.MODEL,
                    upstream_max_outcome_attempts=grading.MAX_JUDGE_PARSE_ATTEMPTS,
                    upstream_max_process_attempts=upstream.GPR_MAX_ATTEMPTS,
                    live=args.action == "judge", cap=2 * len(cases), grades={})
        report = out / "report.json"
        report.write_text(json.dumps(meta, indent=2), encoding="utf-8")
        if args.action == "check":
            return
        if info["tag"] == SOURCE_TAG:
            source = info["source"]
            if (not source["ready"] or source["image"] != info["image"] or source["dockerfile_sha256"] != DOCKERFILE
                    or source["openclaw"] != "2026.3.24" or "prior" not in info):
                raise ValueError("Unverified DataClaw build")
        elif info["tag"] != TAG or info.get("release_sha256") != RELEASE_SHA256:
            raise ValueError("Unverified DataClaw archive")
        if (not (private or args.host_pipe) or not info["live"] or not info["image"]
                or pinned_image(info["tag"]) != info["image"]):
            raise ValueError("Missing solver image or approved credential")
        public = args.run / "public-workspace"
        if public.is_symlink() or any(p.is_symlink() for p in public.rglob("*")):
            raise ValueError("Refuse redirected workspace")
        checked = {p.relative_to(public).as_posix(): sha256(p.read_bytes()).hexdigest()
                   for p in public.rglob("*") if p.is_file()}
        if len(checked) != 19 or checked != info["workspace_sha256"] or checked != info["workspace"]["files"]:
            raise ValueError("Workspace changed after product preflight")
        with patch.object(grading, "MAX_JUDGE_PARSE_ATTEMPTS", 1), patch.object(upstream, "GPR_MAX_ATTEMPTS", 1):
            for task in tasks:
                if "prior" in info or native:
                    (args.run / ("judge-attempt-" + task.task_id)).touch(exist_ok=False)
                send = host_pipe if args.host_pipe else partial(forward, private)
                meta["grades"][task.task_id] = grade(upstream, task, args.run, out / task.task_id,
                                                     info["image"], send)
                report.write_text(json.dumps(meta, indent=2), encoding="utf-8")


if __name__ == "__main__":
    main()
