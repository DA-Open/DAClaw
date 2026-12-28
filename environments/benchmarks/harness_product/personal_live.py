"""Run proactive benchmark environments with explicitly injected Dara models."""
import asyncio
from collections import Counter
from hashlib import sha256
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory

from harness.contracts import Acceptance, ContextBundle, RemainingBudget
from harness.proactive_progress import observation_key, terminal_state

from .interactive_worker import native_context
from .personal_p1 import _pinned_source


_CHILD = Path(__file__).with_name("personal_live_native.py")
_MAX_WIRE = 4 * 1024 * 1024
_ROLES = {"pare": {"observe", "user", "execute"}, "halo": {"agent"}}


class NativeBudgetExhausted(ValueError):
    """Combined or simulator-side model budget denied the next request."""


def _write(path, data):
    with path.open("x", encoding="utf-8") as stream:
        json.dump(data, stream, ensure_ascii=False, allow_nan=False, indent=2)


async def _call(child, callbacks, audit, cap, counts):
    while line := await child.stdout.readline():
        view = json.loads(line)
        if not isinstance(view, dict):
            raise RuntimeError("malformed native model turn")
        role = view.get("role")
        if (view.get("type") != "turn" or not isinstance(role, str) or role not in callbacks
                or not isinstance(view.get("messages"), list)):
            raise RuntimeError("invalid or unexpected native model turn")
        request = {"role": role, "number": counts[role] + 1, "request_sha256": sha256(line).hexdigest(),
                   "observation_sha256": observation_key(role, view)}
        try:
            if sum(counts.values()) >= cap:
                raise NativeBudgetExhausted("native model callback cap exhausted")
            counts[role] += 1
            reply = await callbacks[role](view)
        except NativeBudgetExhausted:
            request["outcome"] = "budget_stop"
            audit.write(json.dumps(request) + "\n")
            audit.flush()
            child.stdin.write(b'{"stop":"model_call_budget"}\n')
            await child.stdin.drain()
            return await child.wait()
        except Exception as exc:
            request["outcome"] = "callback_error"
            audit.write(json.dumps(request) + "\n")
            audit.flush()
            raise RuntimeError(f"{role} callback failed ({type(exc).__name__})") from exc
        if not isinstance(reply, str) or not reply.strip() or len(reply.encode("utf-8")) > _MAX_WIRE // 2:
            raise RuntimeError("expected a bounded nonempty text reply")
        request["outcome"] = "reply"
        audit.write(json.dumps(request) + "\n")
        audit.flush()
        child.stdin.write(json.dumps({"text": reply}, ensure_ascii=False).encode("utf-8") + b"\n")
        await child.stdin.drain()
    return await child.wait()


async def run_live(dataset, data, out, *, case, callbacks, native_python=None, repeat=1, max_calls=100,
                   max_turns=10, timeout=240, pare_execute_iterations=1, official=False, pare_run_number=None):
    """Select one published case and repeat fresh native runs.

    Callbacks accept a role and role-local messages, and return native-protocol text.
    The selected case, private oracle, and scoring artifacts never enter callback payloads.
    """
    if (dataset not in _ROLES or set(callbacks) != _ROLES[dataset] or not all(map(callable, callbacks.values()))
            or not isinstance(case, str) or not case or len(case) > 300
            or any(type(value) is not int or not 1 <= value <= bound for value, bound in
                   ((repeat, 20), (max_calls, 500), (max_turns, 100), (timeout, 3600)))):
        raise ValueError("invalid proactive benchmark selection or limits")
    if type(pare_execute_iterations) is not int or not 1 <= pare_execute_iterations <= 20:
        raise ValueError("PARE execute iterations must be between 1 and 20")
    if pare_run_number is not None and not (dataset == "pare" and official and repeat == 1
                                             and type(pare_run_number) is int and 1 <= pare_run_number <= 4):
        raise ValueError("select one official PARE repetition in 1..4")
    if official and dataset == "pare" and (max_turns != 10 or pare_execute_iterations != 10
                                           or (pare_run_number is None and repeat != 4)):
        raise ValueError("official PARE requires four numbered repetitions, 10 turns and 10 execute steps")
    data, out = Path(data).resolve(strict=True), Path(out).resolve()
    source = _pinned_source(dataset, data).resolve(strict=True)
    if out.is_relative_to(data) or out.is_relative_to(source):
        raise ValueError("write results outside the public input directory")
    if native_python is None:
        import sys
        native_python = sys.executable
    binary = Path(native_python).resolve(strict=True)
    out.mkdir(parents=True, exist_ok=False)
    env = {key: os.environ[key] for key in ("SYSTEMROOT", "WINDIR") if key in os.environ}
    trials = []
    for index in range(repeat):
        run_number = pare_run_number or index + 1
        trial = out / f"trial-{index:03}"
        trial.mkdir()
        receipt = trial / "native.json"
        counts = Counter()
        row = {"trial": index, "status": "failed", "path": trial.name}
        try:
            with TemporaryDirectory(prefix="dara-proactive-live-") as cwd, (
                trial / "native.log"
            ).open("xb") as log, (trial / "model-calls.jsonl").open("x", encoding="utf-8") as audit:
                settings = (["--pare-execute-iterations", str(pare_execute_iterations)] if dataset == "pare" else [])
                flags = ["-I"]
                child_env = env | dict.fromkeys(("TEMP", "TMP", "TMPDIR"), cwd)
                if official and dataset == "pare":
                    # -I ignores PYTHONHASHSEED. Retain safe paths, no user site and an allowlisted environment.
                    flags = ["-s", "-P"]
                    child_env["PYTHONHASHSEED"] = str(run_number)
                    settings.append("--official")
                child = await asyncio.create_subprocess_exec(
                    str(binary), *flags, "-B", "-X", "utf8", str(_CHILD), dataset, str(source), case,
                    str(trial), str(max_turns), str(run_number), *settings, cwd=cwd,
                    env=child_env, limit=_MAX_WIRE,
                    stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=log,
                )
                try:
                    async with asyncio.timeout(timeout):
                        code = await _call(child, callbacks, audit, max_calls, counts)
                finally:
                    child.stdin.close()
                    if child.returncode is None:
                        try:
                            child.kill()
                        except ProcessLookupError:
                            pass
                        await child.wait()
            if code or not receipt.is_file():
                raise RuntimeError(f"native process exit {code}; see native.log")
            row.update(json.loads(receipt.read_bytes()))
        except (ValueError, OSError, RuntimeError, TimeoutError) as exc:
            row["error"] = str(exc) if isinstance(exc, RuntimeError) else type(exc).__name__
        if dataset == "pare":
            complete = row["status"] == "native_evaluated"
            if official:
                row["requested_run_number"] = run_number
                if complete and (row.get("run_number") != run_number or not counts["user"] or not counts["observe"]):
                    row.update(status="incomplete", native_task_success=None)
                    complete = False
            row["goal_progress"] = terminal_state(
                ("native_trace", "terminal_state"),
                {"native_trace": row.get("trace_sha256"), "terminal_state": row.get("terminal_state_sha256")},
                rejected=complete and row["native_task_success"] is False,
            )
        row["model_calls"] = dict(counts)
        _write(trial / "receipt.json", row)
        trials.append(row)
    result = {"dataset": dataset, "case": case, "source_snapshot": source.name,
              "official_score": None, "trials_requested": repeat,
              "trials_failed": sum(row["status"] in {"failed", "incomplete", "budget_exhausted"} for row in trials),
              "trials": trials}
    if official and dataset == "pare":
        result["protocol"] = {"split": "full", "turns": 10, "user": 1, "observe": 5, "execute": 10,
                              "runs_per_scenario": 4, "run_numbers": [row["requested_run_number"] for row in trials]}
    _write(out / "run.json", result)
    return result


def dara_text(adapter, *, max_output_tokens=2048, json_retry=False, action_only=False):
    """Preserve the benchmark's text/JSON protocol through Dara's model adapter."""
    if type(max_output_tokens) is not int or max_output_tokens < 16:
        raise ValueError("invalid output token limit")
    output_limit = max_output_tokens

    async def choose(view, *, worker_context=None, max_output_tokens=None):
        messages = view["messages"]
        if not messages or any(
            row["role"] not in ("system", "user", "assistant") or not isinstance(row["content"], str)
            for row in messages
        ):
            raise ValueError("unexpected message in text-only proactive model protocol")
        goal = "Follow the simulated environment protocol."
        context = (native_context(worker_context, messages, [], goal, action_only=action_only)
                   if worker_context is not None else ContextBundle(
            task_id="proactive-" + view["role"], goal=goal,
            acceptance=Acceptance(), messages=messages, tool_specs=[],
            remaining_budget=RemainingBudget(model_calls=1, tool_calls=0, total_tokens=output_limit,
                                             seconds=0, fraction=1),
        ))
        cap = min(output_limit, max_output_tokens or output_limit)
        if json_retry and adapter.calls and adapter.calls[-1].get("output_limit_reached"):
            context = context.model_copy(update={"messages": [*context.messages, {
                "role": "system", "content": "The previous attempt reached its token limit. "
                "Emit only one compact JSON decision in the requested protocol. Do not explain your reasoning."
            }]})
        step = await adapter.next_step(context, max_output_tokens=cap)
        if json_retry and ((step.message or {}).get("native") or {}).get("finish_reason") == "length":
            from harness.runtime.models.base import ModelError
            adapter.calls[-1]["output_limit_reached"] = True
            # A length-limited fragment never reaches the simulator, even if it parses.
            raise ModelError("truncated interactive JSON", retryable=True, usage=step.usage,
                             responded=True, discarded_json_length=not step.tool_calls)
        if step.tool_calls or step.candidate is None:
            raise ValueError("expected a native-protocol text reply")
        return (step.candidate.summary, step) if worker_context is not None else step.candidate.summary

    return choose
