"""Two fixed public smoke tasks, opt-in paid generation and separate upstream judges."""
import argparse
import asyncio
import json
import os
from pathlib import Path
import time

from harness.evaluation_profile import isolated_profile

from . import appworld_trial, workbook
from .__main__ import revision
from .inputs import Case
from .product import FORMAL_MODEL, digest, formal_config, run_case, track_attempts, write_json

TASKS = {"appworld": appworld_trial.TASK, "sheet": workbook.SAMPLE}
FILES = {"appworld": "submission.json", "sheet": "submission.xlsx"}
MAX_CALLS = 2


class ProductTurns:
    """Each decision receives its full public observation through the regular product text route."""

    def __init__(self, out):
        self.out = out
        self.trace = []
        self.remaining = MAX_CALLS

    async def ask(self, prompt):
        if self.remaining < 1 or len(self.trace) >= MAX_CALLS:
            raise ValueError("trial exhausted")
        if not 0 < len(prompt) <= 8000:
            raise ValueError("invalid prompt length")
        label = f"step-{len(self.trace) + 1}"
        step = self.out / label
        case = Case("trial-text", label, prompt)
        result = await run_case(case, step, max_calls=1, retries=0, url=None, model_name=FORMAL_MODEL,
                                formal_gpt=True)
        self.remaining -= result["adapter_calls"]
        write_json(step / "result.json", result)
        (step / "input.txt").write_text(prompt, encoding="utf8")
        self.trace.append({
            "step": label, "status": result["status"], "adapter_calls": result["adapter_calls"],
            "elapsed_sec": result["elapsed_sec"], "tool_actions": result["tool_actions"],
            "measurements": [m for task in result["tasks"] for m in task["model_measurements"]],
            "provider_failures": [call["provider_failure"] for call in result["model_inputs"]
                                  if call.get("provider_failure")],
            "result_sha256": digest((step / "result.json").read_bytes()),
        })
        if result["status"] != "delivered" or result["adapter_calls"] != 1 or not result["hypothesis"]:
            raise RuntimeError("missing product reply")
        return result["hypothesis"]


def ensure_artifact(out, suite):
    path = out / FILES[suite]
    if path.resolve(strict=True) != path or not path.is_file() or not 0 < path.stat().st_size <= 8_000_000:
        raise ValueError("missing or invalid submission")
    return digest(path.read_bytes())


def run_metadata(suite, task, limit):
    config = formal_config()
    return dict(**revision(), product_profile=isolated_profile().model_dump(mode="json"),
                suite=suite, task=task, model=FORMAL_MODEL, reasoning_effort=config.reasoning_effort,
                max_calls=limit, max_output_tokens=config.max_output_tokens, sdk_retries=config.max_retries)


async def solve(suite, root, out):
    formal_config().api_key()
    if suite == "sheet":
        from . import sheet_trial as backend
        workbook.original(root)
    else:
        backend = appworld_trial
    out.mkdir(mode=0o700, parents=True, exist_ok=False)
    meta = run_metadata(suite, TASKS[suite], MAX_CALLS)
    meta.update(execution="isolated Harness API + Worker, bounded external tools",
                bridge_sha256=digest(Path(appworld_trial.__file__).with_name("probes")
                                     .joinpath("appworld_trial.py").read_bytes()))
    write_json(out / "run.json", meta)
    turns = ProductTurns(out)
    start = time.monotonic()
    result = {"denominator": 1, "suite": suite, "task": TASKS[suite], "model": FORMAL_MODEL,
              "run_sha256": digest((out / "run.json").read_bytes()),
              "reasoning_effort": meta["reasoning_effort"], "status": "failed", "steps": turns.trace, "score": None}
    try:
        with track_attempts(out):
            path = await backend.solve(root, out, turns.ask)
        if path != out / FILES[suite] or not turns.trace:
            raise RuntimeError("missing model submission")
        result.update(status="submitted", submission_sha256=ensure_artifact(out, suite))
    except Exception as exc:
        result["error_type"] = type(exc).__name__
        if any(step["provider_failures"] for step in turns.trace):
            result["status"] = "provider_unavailable"
        raise
    finally:
        result["elapsed_sec"] = round(time.monotonic() - start, 3)
        result["model_calls"] = MAX_CALLS - turns.remaining
        write_json(out / "summary.json", result)
    return result


async def grade(root, out):
    if os.environ.get("OPENAI_API_KEY") or os.environ.get("OPENAI_OFFICIAL_KEY"):
        raise ValueError("run scoring in a separate process without model keys")
    result = json.loads((out / "summary.json").read_bytes())
    suite = result["suite"]
    if (result["status"] != "submitted" or result["task"] != TASKS[suite]
            or result.get("submission_sha256") != ensure_artifact(out, suite)):
        raise ValueError("unsubmitted or changed artifact")
    if (out / "grade.json").exists():
        raise FileExistsError("result already graded")
    if suite == "sheet":
        from . import sheet_trial
        score = sheet_trial.grade(root, out)
    else:
        score = await appworld_trial.grade(root, out)
    if (score.get("graded", True) is not True or type(score.get("passed")) is not bool
            or not score.get("judge")):
        raise ValueError("no definitive judge result")
    if ensure_artifact(out, suite) != result["submission_sha256"]:
        raise ValueError("judge changed submission")
    score.update(task=TASKS[suite], suite=suite, denominator=1, leaderboard=False,
                 submission_sha256=result["submission_sha256"])
    with (out / "grade.json").open("x", encoding="utf8") as stream:
        json.dump(score, stream, ensure_ascii=False, indent=2, allow_nan=False)
    return score


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    commands = parser.add_subparsers(dest="command", required=True)
    run = commands.add_parser("solve")
    run.add_argument("--suite", choices=tuple(TASKS), required=True)
    run.add_argument("--formal-gpt", action="store_true", required=True, help="billable model requests")
    commands.add_parser("grade")
    args = parser.parse_args()
    root, out = args.root.resolve(strict=True), args.output.resolve()
    try:
        if args.command == "solve":
            data = asyncio.run(solve(args.suite, root, out))
        else:
            data = asyncio.run(grade(root, out))
    except Exception as exc:
        parser.exit(1, f"{args.command} failed ({type(exc).__name__}). Check environment and local run records.\n")
    print(json.dumps({k: data[k] for k in ("task", "status", "model_calls", "passed") if k in data}))


if __name__ == "__main__":
    main()
