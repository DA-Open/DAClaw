"""Bounded product generation only. Grade independently with sheet_batch in Linux."""
import argparse
import asyncio
from pathlib import Path

from .formal_client import ask_text
from .product import formal_config, write_json
from .sheet_batch import solve


async def generate(root, out, partition, task, max_calls):
    config = formal_config()
    config.api_key()
    out.mkdir(parents=True, exist_ok=False)
    meta = dict(model=config.model, effort=config.reasoning_effort, credential_env=config.api_key_env,
                partition=partition, task=task, max_calls=max_calls, status="failed", turns=0)

    async def ask(prompt):
        meta["turns"] += 1
        return await ask_text(prompt, out / f"step-{meta['turns']}")

    try:
        await solve(root, out, ask, partition=partition, task_id=task, max_calls=max_calls)
        meta["status"] = "submitted"
    finally:
        write_json(out / "run.json", meta)


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--root", type=Path, required=True)
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--partition", required=True)
    p.add_argument("--task", required=True)
    p.add_argument("--max-calls", type=int, required=True)
    p.add_argument("--formal-gpt", action="store_true", required=True)
    args = p.parse_args()
    asyncio.run(generate(args.root.resolve(), args.out.resolve(), args.partition, args.task, args.max_calls))
