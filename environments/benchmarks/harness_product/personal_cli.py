"""Isolated CLI for the six memory, personalization and proactive benchmarks."""
import argparse
import asyncio
from importlib import import_module
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory

from .product import FORMAL_MODEL

_MODULES = {
    "longmemeval": "personal_m1",
    "memoryagentbench": "personal_m1",
    "mempabench": "personal_m2",
    "personamem-v3": "personal_m2",
    "pare": "personal_p1",
    "halo": "personal_p1",
}
_ACTIONS = ("inspect", "smoke", "formal", "score", "score-reference")


def _score_saved(data, predictions, out):
    output = out / "deterministic-scores.json"
    inherited = ("PATH", "PYTHONPATH", "SYSTEMROOT", "WINDIR", "TEMP", "TMP", "TMPDIR")
    env = {key: os.environ[key] for key in inherited if key in os.environ}
    env["PYTHONUTF8"] = "1"
    with TemporaryDirectory() as home:
        env.update(HOME=home, USERPROFILE=home)
        subprocess.run([sys.executable, "-s", "-m", __package__ + ".personal_m1_score",
                        str(data), str(predictions), str(output)], env=env, check=True, timeout=180)
    return json.loads(output.read_text(encoding="utf-8"))


async def execute(dataset, action, data, out, *, limit, predictions=None, question_cap=None,
                  task=None, max_calls=None):
    if task is not None and (_MODULES.get(dataset) != "personal_m1" or action not in {"formal", "smoke"}
                             or limit != 1 or question_cap is not None or not isinstance(task, str) or not task):
        raise ValueError("task selection is available for one M1 run")
    if max_calls is not None and (task is None or type(max_calls) is not int or not 1 <= max_calls <= 20):
        raise ValueError("invalid single-task call limit")
    if question_cap is not None and (dataset != "memoryagentbench" or action != "formal"
                                     or type(question_cap) is not int or question_cap < 1):
        raise ValueError("question cap requires a positive count for MemoryAgentBench formal generation")
    if dataset not in _MODULES or action not in _ACTIONS:
        raise ValueError("unknown benchmark or action")
    score_action = action in {"score", "score-reference"}
    if not score_action and (type(limit) is not int or limit < 1):
        raise ValueError("limit must be a positive integer")
    if score_action and limit is not None:
        raise ValueError("omit --limit when scoring an existing prediction or reference bundle")
    data = data.resolve(strict=True)
    if not data.is_dir():
        raise ValueError("data must be a directory")
    out = out.resolve()
    if out.is_relative_to(data):
        raise ValueError("write evidence outside the official dataset directory")
    if action == "score":
        if dataset != "memoryagentbench" or predictions is None or not predictions.is_dir():
            raise ValueError("score requires MemoryAgentBench and its existing --predictions upstream-format directory")
    else:
        if predictions is not None:
            raise ValueError("--predictions is only used by score")
        if action == "score-reference" and dataset != "mempabench":
            raise ValueError("score-reference is available for the published MemPABench trace")
        module = import_module("." + _MODULES[dataset], __package__)
    out.mkdir(parents=True, exist_ok=False)
    if action == "score":
        result = _score_saved(data, predictions.resolve(strict=True), out)
    else:
        options = {"question_cap": question_cap} if question_cap is not None else {}
        if task is not None:
            options.update(task=task, max_calls=max_calls)
        result = await module.run(dataset, data, out, action=action, limit=limit or 1, **options)
    receipt = {"schema_version": 1, "dataset": dataset, "action": action, "limit": limit, "data_path": str(data),
               "formal_model": FORMAL_MODEL, "formal_reasoning_effort": "low", "result": result}
    with (out / "personal-run.json").open("x", encoding="utf-8") as stream:
        json.dump(receipt, stream, ensure_ascii=False, indent=2, allow_nan=False)
        stream.write("\n")
    return receipt


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=_ACTIONS,
                        help="inspect, replay offline, run formally, or execute a supported offline scorer")
    parser.add_argument("dataset", choices=tuple(_MODULES))
    parser.add_argument("--data", type=Path, required=True, help="downloaded and pinned official data directory")
    parser.add_argument("--out", type=Path, required=True, help="a new output directory outside the dataset")
    parser.add_argument("--limit", type=int, help="maximum selected cases for inspect, smoke or formal")
    parser.add_argument("--question-cap", type=int, help="MemoryAgentBench maximum total queries across selected cases")
    parser.add_argument("--predictions", type=Path, help="MemoryAgentBench saved upstream-format predictions")
    parser.add_argument("--task", help="exact LongMemEval or MemoryAgentBench task ID")
    args = parser.parse_args(argv)
    receipt = asyncio.run(execute(args.dataset, args.action, args.data, args.out,
                                  limit=1 if args.task is not None and args.limit is None else args.limit,
                                  predictions=args.predictions, question_cap=args.question_cap, task=args.task))
    print(json.dumps(receipt, ensure_ascii=False, allow_nan=False))
    return 2 if args.action == "formal" and receipt["result"].get("status") == "blocked" else 0


if __name__ == "__main__":
    raise SystemExit(main())
