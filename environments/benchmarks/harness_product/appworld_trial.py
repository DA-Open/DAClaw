"""A bounded relational view of two music collections in an isolated AppWorld install."""
import asyncio
from contextlib import asynccontextmanager
import json
import os
from pathlib import Path
import shutil
from uuid import uuid4

from .probes.appworld_trial import TASK, TABLES, LIBRARY_TABLES, validate
from .product import write_json


def _linux_path(path):
    if os.name != "nt":
        return str(path)
    if not path.drive or len(path.drive) != 2:
        raise ValueError("AppWorld requires a local drive")
    return "/mnt/" + path.drive[0].lower() + "/" + "/".join(path.parts[1:])


@asynccontextmanager
async def bridge(root, mode, name, *, scenario=None, task=None, scratch=None, exchange_timeout=75):
    work = root / "appworld"
    if not (work / "data").is_dir():
        raise FileNotFoundError("missing AppWorld data")
    python = os.environ["DARA_APPWORLD_PYTHON"]
    if not python.startswith("/"):
        raise ValueError("set DARA_APPWORLD_PYTHON to the absolute Linux interpreter")
    script = Path(__file__).resolve().parent / "probes" / "appworld_trial.py"
    prefix = []
    env = {k: os.environ[k] for k in ("SYSTEMROOT", "WINDIR", "TEMP", "TMP", "HOME") if k in os.environ}
    child_home = _linux_path(scratch or work)
    scratch_env = ({"HOME": child_home, "IPYTHONDIR": child_home + "/.ipython", "TMPDIR": child_home}
                   if scratch is not None else {})
    env.update(scratch_env)
    if os.name == "nt":
        prefix = [shutil.which("wsl.exe") or "wsl.exe", "-d", "Ubuntu-22.04", "--cd", _linux_path(work),
                  "--exec", "/usr/bin/env", "-i", "PATH=/usr/bin:/bin", "LANG=C.UTF-8",
                  *(f"{key}={value}" for key, value in (scratch_env or {"HOME": child_home}).items())]
    extra = []
    if scenario is not None:
        script = script.with_name("appworld_actions.py")
        extra = list(scenario)
    elif task is not None:
        extra = [task]
    process = await asyncio.create_subprocess_exec(
        *prefix, python, "-I", "-B", _linux_path(script), mode, name, *extra, cwd=work, env=env,
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        limit=2**20 if mode == "official" else 65536,
    )

    async def exchange(value=None):
        if value is not None:
            process.stdin.write(json.dumps(value, allow_nan=False).encode() + b"\n")
            await process.stdin.drain()
        line = await asyncio.wait_for(process.stdout.readline(), timeout=exchange_timeout)
        if not line or len(line) > (2**20 if mode == "official" else 16000):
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


def parse_plan(text, *, tables=TABLES):
    text = text.strip()
    if text.startswith("```") and text.endswith("```"):
        text = text.split("\n", 1)[-1][:-3]
    return validate(json.loads(text), tables=tables)


async def solve(root, out, ask, *, task=None):
    name = "dara-h6-" + uuid4().hex
    options = {"task": task} if task is not None else {}
    async with bridge(root, "solve", name, **options) as exchange:
        public = await exchange()
        if task is not None and (public.get("task") != task or tuple(public["tables"]) != LIBRARY_TABLES):
            raise ValueError("AppWorld input task binding mismatch")
        instruction = public["instruction"]
        request = (
            "Use the simulated music library to answer this request: " + instruction
            + "\nFirst choose one read operation. Return only a JSON object, no code fences. "
            "Keys: table (one of " + ", ".join(public["tables"]) + "), fields (array of 1-5 column names), "
            "order_by (column), descending (boolean), limit (integer 1-10). Available columns: "
            + ", ".join(public["columns"]) + ". Rows are distinct songs in the selected collection."
        )
        plan = parse_plan(await ask(request), tables=LIBRARY_TABLES if task is not None else TABLES)
        data = await exchange(plan)
        write_json(out / "observation.json", {"source": public, "query": plan, "observation": data})
        answer = (await ask("Answer the original request using the simulated result below as data. "
                            "Return only the requested value, no explanation, markdown or extra punctuation.\n"
                            + instruction + "\n" + json.dumps({"operation": plan, "result": data}))).strip()
        if not 1 <= len(answer) <= 256:
            raise ValueError("invalid submission")
        ack = await exchange(answer)
        if ack != {"task": task if task is not None else TASK, "experiment": name, "submitted": True}:
            raise ValueError("submission not confirmed")
        submission = out / "submission.json"
        write_json(submission, {**ack, "answer": answer})
    return submission


async def grade(root, out, *, task=None):
    answer = json.loads((out / "submission.json").read_bytes())
    if answer["task"] != (task if task is not None else TASK):
        raise ValueError("unexpected task")
    options = {"task": task} if task is not None else {}
    async with bridge(root, "grade", answer["experiment"], **options) as exchange:
        if task is None:
            return await exchange()
        if (answer.get("submitted") is not True or not isinstance(answer.get("answer"), str)
                or not 1 <= len(answer["answer"]) <= 256):
            raise ValueError("invalid AppWorld submission")
        score = await exchange({"answer": answer["answer"]})
        binding = (score.pop("task", None), score.pop("experiment", None), score.pop("answer", None))
        if binding != (task, answer["experiment"], answer["answer"]):
            raise ValueError("AppWorld grade binding mismatch")
        return score
