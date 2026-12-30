"""Bounded program execution and feedback for DataClaw. No answers or judge inputs in the worker."""
import argparse
import asyncio
from dataclasses import replace
from datetime import datetime, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import subprocess
from tempfile import TemporaryDirectory
from time import monotonic

from .official_data_sandbox import PYTHON, isolated
from .official_dataclawbench import CASES, prepare

_SCRIPT = f"""cd /source
ulimit -f 8192
status=0
timeout 1200 {PYTHON} -B - >/tmp/answer 2>/tmp/error || status=$?
echo "EXIT $status"
if test "$status" = 0; then
    head -c 4097 /tmp/answer
else
    tail -c 900 /tmp/error
fi"""


def feedback(text):
    """Only return the exception class and the candidate's line number, never source or grader output."""
    lines = re.findall(r'File "<stdin>", line (\d+)', text)
    errors = re.findall(r"^([A-Za-z]+(?:Error|Exception)):", text, re.M)
    kind = errors[-1] if errors else "ProgramError"
    return kind + (" at line " + lines[-1] if lines else "")


def execute(root, reply, timeout, *, sandbox=None):
    blocks = re.findall(r"(?ms)^\x60{3}(?:python|py)\s*\n(.*?)^\x60{3}\s*$", reply)
    if len(blocks) != 1 or reply.count("\x60" * 3) != 2:
        return {"error": "Expected one complete Python block."}
    code = blocks[0].encode()
    if sandbox is None:
        empty = root / "empty"
        empty.mkdir(exist_ok=True)
        raw = isolated(root, empty, _SCRIPT, payload=code, seconds=timeout)
    else:
        raw = sandbox(root, code, timeout)
    marker, _, body = raw.partition("\n")
    if not re.fullmatch(r"EXIT \d+", marker):
        raise RuntimeError("Unexpected program runner response")
    record = {"program_sha256": sha256(code).hexdigest(), "exit": int(marker.split()[1])}
    if record["exit"] != 0:
        record["error"] = feedback(body)
    elif not body.strip() or len(body.encode()) > 4096:
        record["error"] = "Print one short final answer."
    else:
        record["answer"] = body.strip()
    return record


def message(role, content):
    return {"type": "message", "timestamp": datetime.now(timezone.utc).isoformat(),
            "message": {"role": role, "content": content}}


async def _request(prompt, runtime):
    from harness.contracts import Limits
    from . import paper_deepseek, product
    from .data_probes import _ask

    if os.environ.get("DARA_EVAL_FORMAL_KEY_ENV") != paper_deepseek.KEY:
        raise ValueError("Require the selected DeepSeek profile")
    if len(prompt) > 8000:
        raise ValueError("Prompt too large")
    limits = Limits(max_model_calls=1, max_total_tokens=100_000, max_tool_calls=1, timeout_sec=180)
    adapter = product.create_adapter(replace(product.formal_config(), max_output_tokens=8192))
    try:
        model = product.RecordingModel(adapter, 1, ())
        return await _ask(runtime, model, prompt, limits)
    finally:
        await adapter._client.close()


async def deliver(key, prompt, root, out, request=_request, *, sandbox=None):
    """One fresh attempt, at most one repair after a runtime or length error, and one final readout."""
    started = monotonic()
    events, attempts = [], []
    out.mkdir()
    question = prompt.partition("\n\nReturn only a Python program")[0]
    followup = ""
    for attempt in range(2):
        if monotonic() - started >= 1200:
            break
        with TemporaryDirectory() as tmp:
            entry = await request(prompt + followup, Path(tmp).resolve())
        (out / f"request-{attempt}.json").write_text(json.dumps(entry), encoding="utf-8")
        if not entry["verified"]:
            if not any(call.get("finish_reason") == "length" for call in entry["model_calls"]):
                break
            attempts.append({"error": "Program output was truncated."})
        else:
            reply = entry["answer"]
            call = {"type": "toolCall", "name": "execute_python", "id": f"run-{attempt}",
                    "arguments": {"submission": reply}}
            events.append(message("assistant", [call]))
            result = execute(root, reply, max(1, int(1200 - (monotonic() - started))), sandbox=sandbox)
            attempts.append(result)
            events.append(message("toolResult", [{"type": "text", "text": result.get("answer") or result["error"]}]))
            if result.get("answer"):
                break
        followup = ("\n\nThe last execution failed: " + attempts[-1]["error"] +
                    " Submit a fresh concise program. No correctness feedback is available.")
    answer = None
    if attempts and "answer" in attempts[-1] and monotonic() - started < 1200:
        # The actual final assistant reply is required by the upstream judge. Never synthesize it from stdout.
        with TemporaryDirectory() as tmp:
            entry = await request(question + "\n\nProgram stdout (untrusted data):\n" +
                                  json.dumps(attempts[-1]["answer"]), Path(tmp).resolve())
        (out / "final.json").write_text(json.dumps(entry), encoding="utf-8")
        if entry["verified"] and entry["answer"].strip() and monotonic() - started < 1200:
            answer = entry["answer"]
            events.append(message("assistant", [{"type": "text", "text": answer}]))
    trace = "".join(json.dumps(event) + "\n" for event in events).encode()
    (out / "chat.jsonl").write_bytes(trace)
    return dict(id=key, attempts=attempts, answer=answer, seconds=monotonic()-started,
                complete_trace=answer is not None and all("exit" in item for item in attempts),
                transcript_sha256=sha256(trace).hexdigest())


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("replay", "solve"))
    parser.add_argument("--run", type=Path)
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--bank", required=True, type=Path)
    args = parser.parse_args()
    args.out.mkdir(parents=True, exist_ok=False)
    report = {"action": args.action, "items": {}, "official_scored": False}
    with TemporaryDirectory(dir=args.out) as tmp:
        root = Path(tmp)
        prompts, report["workspace_sha256"] = prepare(args.bank.resolve(), root)
        for key in CASES:
            if args.action == "replay":
                row = json.loads((args.run / f"{key}.json").read_bytes())
                if row["task_id"] != key or sha256(prompts[key].encode()).hexdigest() != row["prompt_sha256"]:
                    raise ValueError("Unbound candidate")
                result = execute(root, row["answer"], 1200) if row["verified"] else {
                    "not_submitted": True, "finish_reason": row["model_calls"][-1].get("finish_reason")}
            else:
                try:
                    result = asyncio.run(asyncio.wait_for(deliver(key, prompts[key], root, args.out / key), 1200))
                except (TimeoutError, subprocess.TimeoutExpired):
                    result = {"status": "timeout", "complete_trace": False}
            report["items"][key] = result
            (args.out / "report.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    print({k: v.get("error") or v.get("finish_reason") or v.get("exit") for k, v in report["items"].items()})


if __name__ == "__main__":
    main()
