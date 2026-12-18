"""Offline entrypoint for R2 tasks that reuse Dara's daily product."""
import argparse
import asyncio
from importlib import import_module
import json
from pathlib import Path


_ADAPTERS = {
    "longmemeval-v2": "extended_m1",
    "agentabstain": "extended_m1",
    "tau2": "extended_tau2",
    "dabstep": "extended_data",
    "dv-world": "extended_data",
    "bird-interact": "extended_data",
}
_ACTIONS = ("inspect", "smoke", "grade-calibration")


async def execute(dataset, action, data, out, *, limit):
    if dataset not in _ADAPTERS or action not in _ACTIONS:
        raise ValueError("select a supported benchmark and offline action")
    if action == "grade-calibration" and dataset != "longmemeval-v2":
        raise ValueError("grade-calibration is available for the LongMemEval-V2 deterministic scorer")
    if type(limit) is not int or limit < 1:
        raise ValueError("select at least one case")
    data, out = data.resolve(strict=True), out.resolve()
    if not data.is_dir() or out.is_relative_to(data):
        raise ValueError("select a dataset directory and a new output location outside it")
    adapter = import_module("." + _ADAPTERS[dataset], __package__)
    out.mkdir(parents=True, exist_ok=False)
    operation = "grade" if action == "grade-calibration" else action
    result = await adapter.run(dataset, data, out, action=operation, limit=limit)
    receipt = {"version": 1, "dataset": dataset, "data_path": str(data), "action": action,
               "limit": limit, "mode": "offline", "result": result}
    with (out / "extended-run.json").open("x", encoding="utf-8") as stream:
        json.dump(receipt, stream, ensure_ascii=False, indent=2, allow_nan=False)
        stream.write("\n")
    return receipt


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=_ACTIONS)
    parser.add_argument("dataset", choices=tuple(_ADAPTERS))
    parser.add_argument("--data", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--limit", type=int, required=True)
    args = parser.parse_args(argv)
    receipt = asyncio.run(execute(args.dataset, args.action, args.data, args.out, limit=args.limit))
    status = receipt["result"].get("status", "executed")
    print(json.dumps({"dataset": args.dataset, "action": args.action,
                      "status": status,
                      "receipt": str(args.out.resolve() / "extended-run.json")}, ensure_ascii=False))
    return 2 if status in {"blocked", "failed"} else 0


if __name__ == "__main__":
    raise SystemExit(main())
