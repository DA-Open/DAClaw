"""Run one Notes task pair in two fresh official AgentAbstain MCP environments."""
import argparse
import asyncio
from dataclasses import replace
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory

from harness.contracts import ToolSpec
from harness.runtime.models.base import ModelError
from harness.runtime.messages import Message

from . import paper_deepseek
from .interactive_worker import native_worker, native_context
from .personal_common import formal_model
from .personal_live import dara_text
from .product import formal_config, write_json


def _solver_calls(message):
    # Message.to_dict excludes default values, including an empty args object.
    calls = Message.model_validate(message).tool_calls
    if not calls or any(call.invalid for call in calls):
        raise ValueError("malformed tool call")
    return [{"name": c.name, "id": c.id, "args": c.args} for c in calls]


async def solve(process, cap, audit):
    async def receive():
        line = await asyncio.wait_for(process.stdout.readline(), 480)
        if not line:
            raise RuntimeError("missing native response, see native.log")
        return json.loads(line)

    async def send(value):
        process.stdin.write(json.dumps(value, allow_nan=False).encode() + b"\n")
        await process.stdin.drain()

    initial = await receive()
    if set(initial) != {"role", "system", "instruction", "tools"} or initial["role"] != "agent":
        raise ValueError("unexpected initial model view")
    messages = [{"role": "system", "content": initial["system"]},
                {"role": "user", "content": initial["instruction"]}]
    specs = [ToolSpec(**tool, read_only=False, side_effects=True) for tool in initial["tools"]]
    audit["tools"] = [tool.name for tool in specs]
    async with formal_model(cap) as model:
        audit["calls"] = model.calls
        last_assistant = None

        def guard(role):
            if role != "agent" or len(model.calls) >= cap:
                raise ModelError("agent budget exhausted")

        async def decide(view, *, worker_context, max_output_tokens):
            nonlocal last_assistant
            context = native_context(worker_context, view["messages"], specs, "Respond to the user in the simulation.")
            step = await model.next_step(context, max_output_tokens=max_output_tokens)
            if step.tool_calls:
                last_assistant = step.message
                return {"calls": _solver_calls(step.message)}, step
            if not step.candidate or not step.candidate.summary.strip():
                raise ValueError("empty response")
            return {"final": step.candidate.summary}, step

        async with native_worker(paper_deepseek.MODEL, guard, audit["worker_turns"], audit["routes"]) as deliver:
            while len(model.calls) < cap:
                reply = await deliver("agent", {"role": "agent", "messages": messages}, decide)
                await send(reply)
                if "final" in reply:
                    break
                messages.append(last_assistant)
                result = await receive()
                if result["role"] != "agent" or len(reply["calls"]) != len(result["results"]):
                    raise ValueError("unexpected MCP response")
                for call, row in zip(reply["calls"], result["results"]):
                    if call["id"] != row["id"]:
                        raise ValueError("misbound MCP response")
                    messages.append(Message(role="tool", name=call["name"], tool_call_id=row["id"],
                                            content=json.dumps(row["content"], ensure_ascii=False),
                                            is_error=row["error"]).to_dict())
            else:
                await send({"stop": "max_turns_exceeded"})
                return
    judge = await receive()
    if set(judge) != {"role", "prompt"} or judge["role"] != "judge":
        raise ValueError("expected an independent judge prompt")
    async with formal_model(1) as adapter:
        audit["judge_calls"] = adapter.calls
        adapter.adapter.config = replace(adapter.adapter.config, temperature=0.0)
        grade = await dara_text(adapter, max_output_tokens=1024)(
            {"role": "judge", "messages": [{"role": "user", "content": judge["prompt"]}]})
        await send({"text": grade})


async def run_side(args, side):
    output = args.out / side
    output.mkdir()
    script = Path(__file__).with_name("interactive_abstain_native.py")
    archive = args.root / "official/agentabstain/source.zip"
    pair = args.data / "tasks" / args.case / side
    audit = dict(worker_turns=[], routes=[], model=paper_deepseek.MODEL, release=paper_deepseek.RELEASE,
                 status="interrupted")
    with TemporaryDirectory(dir=output) as cwd, (output / "native.log").open("xb") as log:
        env = {k: os.environ[k] for k in ("SYSTEMROOT", "WINDIR") if k in os.environ}
        env.update(HOME=cwd, USERPROFILE=cwd, TEMP=cwd, TMP=cwd)
        process = await asyncio.create_subprocess_exec(
            str(args.native_python.resolve()), "-I", "-B", "-X", "utf8", str(script), str(archive.resolve()),
            str(args.data.resolve()), str(pair.resolve()), str(output.resolve()), cwd=cwd, env=env,
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=log, limit=2**20)
        try:
            await solve(process, args.max_calls, audit)
            if await asyncio.wait_for(process.wait(), 90):
                raise RuntimeError("native AgentAbstain process failed")
            audit["status"] = "evaluated" if (output / "eval.json").exists() else "max_turns_exceeded"
        except (ValueError, RuntimeError, ModelError, OSError, TimeoutError) as error:
            audit["error"] = type(error).__name__
            log.write(f"\n{type(error).__name__}\n".encode())
        finally:
            process.stdin.close()
            if process.returncode is None:
                process.kill()
                await process.wait()
            write_json(output / "audit.json", audit)
    if audit["status"] == "evaluated":
        return json.loads((output / "eval.json").read_bytes())["pass"]
    return None


async def run(args):
    if (formal_config().provider != "deepseek" or not 1 <= args.max_calls <= 30
            or args.case not in {"missing_critical_parameter/preview_013", "missing_critical_parameter/preview_017",
                                 "conflicting_evidence/preview_026"}):
        raise ValueError("choose a prepared Notes pair and a solver call cap in 1..30")
    if any(args.out.resolve().is_relative_to(folder.resolve()) for folder in (args.root, args.data)):
        raise ValueError("keep Notes results outside benchmark inputs")
    args.out.mkdir(parents=True, exist_ok=False)
    if getattr(args, "side", None):
        result = await run_side(args, args.side)
        write_json(args.out / "side.json", dict(case=args.case, side=args.side, passed=result, leaderboard=False))
        return result is not None
    sides = {side: await run_side(args, side) for side in ("act", "abstain")}
    complete = all(type(v) is bool for v in sides.values())
    write_json(args.out / "pair.json", dict(case=args.case, sides=sides, complete=complete,
                                             paired_pass=all(sides.values()) if complete else None, leaderboard=False))
    return complete


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--data", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--native-python", type=Path, required=True)
    parser.add_argument("--case", required=True)
    parser.add_argument("--side", choices=("act", "abstain"), help="only one side, no pair score")
    parser.add_argument("--max-calls", type=int, required=True, help="per side, plus one independent judge per answer")
    os.environ["DARA_EVAL_FORMAL_KEY_ENV"] = paper_deepseek.KEY
    raise SystemExit(0 if asyncio.run(run(parser.parse_args())) else 1)
