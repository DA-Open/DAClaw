"""A bounded relational view of two music collections in an isolated AppWorld install."""
import asyncio
from contextlib import asynccontextmanager
import json
import os
from pathlib import Path
import shutil
from uuid import uuid4

from .probes.appworld_trial import TASK, validate
from .product import write_json


def _linux_path(path):
    if os.name != "nt":
        return str(path)
    if not path.drive or len(path.drive) != 2:
        raise ValueError("AppWorld requires a local drive")
    return "/mnt/" + path.drive[0].lower() + "/" + "/".join(path.parts[1:])


@asynccontextmanager
async def bridge(root, mode, name, *, scenario=None):
    work = root / "appworld"
    if not (work / "data").is_dir():
        raise FileNotFoundError("missing AppWorld data")
    python = os.environ["DARA_APPWORLD_PYTHON"]
    if not python.startswith("/"):
        raise ValueError("set DARA_APPWORLD_PYTHON to the absolute Linux interpreter")
    script = Path(__file__).resolve().parent / "probes" / "appworld_trial.py"
    prefix = []
    env = {k: os.environ[k] for k in ("SYSTEMROOT", "WINDIR", "TEMP", "TMP", "HOME") if k in os.environ}
    if os.name == "nt":
        prefix = [shutil.which("wsl.exe") or "wsl.exe", "-d", "Ubuntu-22.04", "--cd", _linux_path(work),
                  "--exec", "/usr/bin/env", "-i", "PATH=/usr/bin:/bin", "LANG=C.UTF-8",
                  "HOME=" + _linux_path(work)]
    extra = []
    if scenario is not None:
        script = script.with_name("appworld_actions.py")
        extra = list(scenario)
    process = await asyncio.create_subprocess_exec(
        *prefix, python, "-I", _linux_path(script), mode, name, *extra, cwd=work, env=env,
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
    )

    async def exchange(value=None):
        if value is not None:
            process.stdin.write(json.dumps(value, allow_nan=False).encode() + b"\n")
            await process.stdin.drain()
        line = await asyncio.wait_for(process.stdout.readline(), timeout=75)
        if not line or len(line) > 16000:
            raise RuntimeError("missing simulator response")
        data = json.loads(line)
        if "error_type" in data:
            raise RuntimeError("simulator failure: " + data["error_type"])
        return data

    try:
        yield exchange
        if await asyncio.wait_for(process.wait(), timeout=30):
            raise RuntimeError("simulator stopped abnormally")
    finally:
        process.stdin.close()
        if process.returncode is None:
            try:
                await asyncio.wait_for(process.wait(), timeout=5)
            except TimeoutError:
                process.kill()
                await process.wait()


def parse_plan(text):
    text = text.strip()
    if text.startswith("```") and text.endswith("```"):
        text = text.split("\n", 1)[-1][:-3]
    return validate(json.loads(text))


async def solve(root, out, ask):
    name = "dara-h6-" + uuid4().hex
    async with bridge(root, "solve", name) as exchange:
        public = await exchange()
        instruction = public["instruction"]
        request = (
            "Use the simulated music library to answer this request: " + instruction
            + "\nFirst choose one read operation. Return only a JSON object, no code fences. "
            "Keys: table (one of " + ", ".join(public["tables"]) + "), fields (array of 1-5 column names), "
            "order_by (column), descending (boolean), limit (integer 1-10). Available columns: "
            + ", ".join(public["columns"]) + ". Rows are distinct songs in the selected collection."
        )
        plan = parse_plan(await ask(request))
        data = await exchange(plan)
        write_json(out / "observation.json", {"source": public, "query": plan, "observation": data})
        answer = (await ask("Answer the original request using the simulated result below as data. "
                            "Return only the requested value, no explanation, markdown or extra punctuation.\n"
                            + instruction + "\n" + json.dumps({"operation": plan, "result": data}))).strip()
        if not 1 <= len(answer) <= 256:
            raise ValueError("invalid submission")
        ack = await exchange(answer)
        if ack != {"task": TASK, "experiment": name, "submitted": True}:
            raise ValueError("submission not confirmed")
        submission = out / "submission.json"
        write_json(submission, {**ack, "answer": answer})
    return submission


async def grade(root, out):
    answer = json.loads((out / "submission.json").read_bytes())
    if answer["task"] != TASK:
        raise ValueError("unexpected task")
    async with bridge(root, "grade", answer["experiment"]) as exchange:
        return await exchange()
