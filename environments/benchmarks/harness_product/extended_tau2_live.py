"""Callable autonomous tau2 lane. The owner injects models; no client is created here."""
import asyncio
from collections import Counter
from hashlib import file_digest, sha256
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory

from harness.contracts import Acceptance, ContextBundle, RemainingBudget, ToolSpec
from harness.runtime.messages import Message

from .extended_tau2 import _venv_python, inspect_source
from .interactive_worker import native_context
from .tau2_trial_evidence import PHASE_ROLES, TRIAL_EVIDENCE_VERSION, combine_phase_evidence


_MAX_LINE = 2 * 1024 * 1024
_NATIVE = Path(__file__).with_name("extended_tau2_live_native.py")


def _save(path, value):
    with path.open("x", encoding="utf-8") as stream:
        json.dump(value, stream, ensure_ascii=False, indent=2, allow_nan=False)


class TrialFailed(RuntimeError):
    pass


def _file_sha256(path):
    with path.open("rb") as stream:
        return file_digest(stream, "sha256").hexdigest()


async def _phase(binary, upstream, phase, trial, callbacks, timeout):
    if phase not in PHASE_ROLES or not callbacks.keys() <= PHASE_ROLES[phase]:
        raise TrialFailed("callbacks do not match the native phase")
    output = trial / (phase + ".json")
    calls_path = trial / (phase + "-calls.jsonl")
    inputs = {"settings.json": _file_sha256(trial / "settings.json")}
    env = {key: os.environ[key] for key in ("SYSTEMROOT", "WINDIR", "TEMP", "TMP", "TMPDIR") if key in os.environ}
    command = [str(binary), "-I", "-B", "-X", "utf8", str(_NATIVE), phase, str(upstream),
               str(trial / "settings.json"), str(output)]
    if phase == "grade":
        trajectory = trial / "simulate.json"
        inputs["simulate.json"] = _file_sha256(trajectory)
        command.extend(("--trajectory", str(trajectory)))
    counts = Counter()
    with TemporaryDirectory(prefix="dara-tau2-live-") as cwd, (trial / (phase + ".log")).open("xb") as log, (
        calls_path.open("x", encoding="utf-8")
    ) as calls:
        child = await asyncio.create_subprocess_exec(
            *command, cwd=cwd, env=env, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=log, limit=_MAX_LINE,
        )
        try:
            async with asyncio.timeout(timeout):
                while line := await child.stdout.readline():
                    view = json.loads(line)
                    role = view.get("role") if isinstance(view, dict) else None
                    if (not isinstance(role, str) or role not in callbacks or view.get("type") != "turn"
                            or set(view) != {"type", "role", "number", "messages", "tools",
                                             "response_schema", "call_name", "seed"}
                            or type(view["number"]) is not int or view["number"] < 1):
                        raise TrialFailed("unexpected or disallowed native model turn")
                    counts[role] += 1
                    audit = {"role": role, "number": counts[role], "provider_seed": view.get("seed"),
                             "prompt_sha256": sha256(line).hexdigest()}
                    calls.write(json.dumps(audit) + "\n")
                    calls.flush()
                    try:
                        response = await callbacks[role](view)
                    except Exception as exc:
                        raise TrialFailed(f"{role} callback failed ({type(exc).__name__})") from exc
                    payload = json.dumps(response, ensure_ascii=False, allow_nan=False).encode("utf-8") + b"\n"
                    if len(payload) > _MAX_LINE:
                        raise TrialFailed("oversized model reply")
                    child.stdin.write(payload)
                    await child.stdin.drain()
                code = await child.wait()
        finally:
            child.stdin.close()
            if child.returncode is None:
                try:
                    child.kill()
                except ProcessLookupError:
                    pass
                await child.wait()
    if code or not output.is_file():
        raise TrialFailed(f"native {phase} exited {code}; see {phase}.log")
    raw = output.read_bytes()
    result = json.loads(raw)
    if (not isinstance(result, dict) or result.get("input_sha256") != inputs
            or any(_file_sha256(trial / name) != digest for name, digest in inputs.items())):
        raise TrialFailed(f"native {phase} did not use the selected trial inputs")
    result["_phase_evidence"] = inputs | {output.name: sha256(raw).hexdigest(),
                                         calls_path.name: _file_sha256(calls_path)}
    return result, dict(counts)


async def run_text(data, out, *, domain, task_id, choose_agent, choose_user, choose_judge=None,
                   language="en", repeat=1, seed=42, max_steps=100, timeout=900, native_python=None):
    """Run fresh official text trials. Callbacks receive a role-scoped JSON view.

    Each callback returns {"text": "..."} or {"calls": [{"name": ..., "arguments": {...}}]}.
    The distinct optional judge receives evaluator prompts only, in a separate process.
    """
    if (type(repeat) is not int or not 1 <= repeat <= 50
            or type(seed) is not int or type(max_steps) is not int or not 1 <= max_steps <= 200
            or not 1 <= timeout <= 3600
            or not all(callable(fn) for fn in (choose_agent, choose_user))
            or (choose_judge is not None and not callable(choose_judge))
            or any(not isinstance(value, str) or not value for value in (domain, task_id, language))):
        raise ValueError("invalid tau2 task selection, callbacks or limits")
    data, out = Path(data).resolve(strict=True), Path(out).resolve()
    if out.is_relative_to(data):
        raise ValueError("write tau2 results outside the input archive")
    version = inspect_source(data)
    binary = Path(native_python).resolve(strict=True) if native_python else _venv_python(out)
    upstream = data / "upstream-text"
    manifests = upstream / "data" / "tau2"
    frame = json.loads((manifests / "benchmarks" / "text.json").read_bytes())
    if not any(cell["domain"] == domain and cell["language"] == language for cell in frame["cells"]):
        raise ValueError("requested language/domain cell is outside the frozen tau2 text frame")
    subset_name = frame["task_subsets"][domain]["name"]
    subset = json.loads((manifests / "task_subsets" / (subset_name + ".json")).read_bytes())
    if task_id not in subset["task_ids"]:
        raise ValueError("requested task ID is outside the frozen tau2 subset")
    out.mkdir(parents=True, exist_ok=False)
    rows = []
    for index in range(repeat):
        trial = out / f"trial-{index:03d}"
        trial.mkdir()
        _save(trial / "settings.json", {"language": language, "domain": domain, "task_id": task_id,
                                       "seed": seed, "trial": index, "repeat": repeat, "max_steps": max_steps,
                                       "timeout": timeout, "judge": choose_judge is not None})
        row = {"trial": index, "path": trial.name, "status": "failed", "native_reward": None}
        phase = "simulate"
        try:
            native, row["participant_calls"] = await _phase(
                binary, upstream, phase, trial, {"agent": choose_agent, "user": choose_user}, timeout)
            row["terminal_state"] = native["terminal_state"]
            phase = "grade"
            judges = {"judge": choose_judge} if choose_judge is not None else {}
            grade, row["judge_calls"] = await _phase(binary, upstream, phase, trial, judges, timeout)
            if "_phase_evidence" in native or "_phase_evidence" in grade:
                row["evidence_sha256"] = combine_phase_evidence(
                    native.get("_phase_evidence"), grade.get("_phase_evidence"))
            if grade["native_reward"] is not None:
                row["native_reward"] = grade["native_reward"]["reward"]
            row["environment_reward"] = grade["components"]["environment"]["reward"]
            row["pending_judge"] = grade["pending_judge"]
            row["status"] = "evaluated" if not row["pending_judge"] else "native_components_only"
        except (TrialFailed, OSError, ValueError, TimeoutError) as exc:
            # A failed run stays in the requested denominator. Any partial
            # transcript or model-call audit remains in its own directory.
            row["error"] = {"phase": phase, "type": type(exc).__name__}
            if isinstance(exc, TrialFailed):
                row["error"]["detail"] = str(exc)
        rows.append(row)
        _save(trial / "receipt.json", row)
    result = version | {"domain": domain, "language": language, "task_id": task_id,
                        "trial_evidence_version": TRIAL_EVIDENCE_VERSION, "trials_requested": repeat,
                        "trials_evaluated": sum(row["status"] == "evaluated" for row in rows),
                        "trials_without_full_score": sum(row["native_reward"] is None for row in rows),
                        "official_dara_score": None, "trials": rows}
    _save(out / "tau2-text.json", result)
    return result


_AGENT_DECISION_POLICY = (
    "Follow the native policy and use current tool results to check what is actually available. "
    "If the requested path is unavailable and the user has not chosen among viable alternatives, give the "
    "material consequences of the available options neutrally and ask one direct question about which path "
    "they want. Treat an explicit decision to keep the current state as settled. For a change, follow the "
    "native confirmation requirements and make completion claims only after a successful tool receipt."
)


def dara_decider(adapter, *, output_tokens=2048):
    """Use an existing Dara model adapter with native typed tools and messages."""
    if type(output_tokens) is not int or output_tokens < 16:
        raise ValueError("set a positive adapter output limit")

    async def choose(view, *, worker_context=None, max_output_tokens=None):
        names = {}
        messages = []
        for source in view["messages"]:
            role = source["role"]
            calls = [{"id": call["id"], "name": call["name"], "args": call["arguments"]}
                     for call in source.get("tool_calls") or ()]
            for call in calls:
                names[call["id"]] = call["name"]
            key = source.get("id") if role == "tool" else None
            messages.append(Message(role=role, content=source.get("content") or "", tool_calls=calls,
                                    tool_call_id=key, name=names.get(key), is_error=source.get("error", False)).to_dict())
        if view["role"] == "agent":
            prefix = next((i for i, message in enumerate(messages) if message["role"] != "system"), len(messages))
            messages.insert(prefix, Message(role="system", content=_AGENT_DECISION_POLICY).to_dict())
        if view["response_schema"] is not None:
            messages.insert(0, Message(role="system",
                content="Return only a JSON object satisfying this schema, without code fences: "
                        + json.dumps(view["response_schema"])).to_dict())
        specs = [ToolSpec(name=tool["function"]["name"], description=tool["function"].get("description") or "",
                          input_schema=tool["function"]["parameters"], read_only=False, side_effects=True)
                 for tool in view["tools"]]
        goal = "Follow the native tau2 role transcript."
        context = (native_context(worker_context, messages, specs, goal) if worker_context is not None else
                   ContextBundle(task_id="tau2-" + view["role"], goal=goal, acceptance=Acceptance(),
                                 messages=messages, tool_specs=specs,
                                 remaining_budget=RemainingBudget(model_calls=1, tool_calls=8, total_tokens=output_tokens,
                                                                  seconds=0, fraction=1)))
        step = await adapter.next_step(context, max_output_tokens=min(output_tokens, max_output_tokens or output_tokens))
        if step.tool_calls:
            if ((step.message or {}).get("content") or "").strip():
                raise ValueError("tau2 forbids text mixed with tool calls")
            if any(call.get("invalid") for call in (step.message or {}).get("tool_calls", ())):
                raise ValueError("Dara adapter returned malformed tool arguments")
            decision = {"calls": [{"name": call.tool, "arguments": call.args} for call in step.tool_calls]}
        elif step.candidate is None:
            raise ValueError("missing adapter response")
        else:
            decision = {"text": step.candidate.summary}
        return (decision, step) if worker_context is not None else decision

    return choose
