"""One diagnostic MemPABench conversation. No official score or changes to the formal runner."""
import argparse
import asyncio
from contextlib import AsyncExitStack
import json
from pathlib import Path

from harness.evaluation_profile import solver_relay

from .batch_memory import discover
from .personal_common import formal_model
from .personal_m2_mempa import product_behavior, scripted_followup
from .personal_m2_mempa_roles import (
    MAX_PILOT_CALLS, CallBudget, LoopbackSimulator, grade_behavior, native_call, separate_models,
)
from .personal_probes_inputs import mempa_dialogue
from .product import FORMAL_MODEL, write_json


def pilot_budget(solver, simulator, *, judge=False):
    if (type(solver) is not int or not 2 <= solver <= 12 or type(simulator) is not int
            or not 2 <= simulator <= 6):
        raise ValueError("choose 2–12 solver and 2–6 simulator calls")
    reserved = 2 if judge else 0
    total = solver + simulator + reserved
    if total > MAX_PILOT_CALLS:
        raise ValueError(f"all roles together must fit {MAX_PILOT_CALLS} calls")
    return CallBudget(total, solver, simulator, reserved, diagnostic=True)


async def _conversation(args, probe, data, out, budget, role, native, simulator=None, *, audit_history=None):
    async with AsyncExitStack() as stack:
        solver = await stack.enter_async_context(formal_model(args.solver_calls))
        if native:
            from .mempa_actor_bridge import native_actor
            simulator = await stack.enter_async_context(native_actor(
                args.source, budget, probe["documents"], overlay=probe.get("document_overlay")))
            await simulator.send({"data": str(data), "model": role, "timestamp": probe["timestamp"].isoformat(),
                                  "documents": [name for name, _ in probe["documents"]],
                                  **{key: probe[key] for key in ("persona_id", "probe_id", "kind", "prior_events", "document_updates")
                                     if key in probe}})
        report = await product_behavior(probe, solver, simulator, args.source, out, budget=budget,
                                        solver_model=FORMAL_MODEL, simulator_model=role,
                                        allow_same_backbone=args.allow_same_backbone,
                                        require_followup=not native, native_user=native, audit_history=audit_history)
    return report


async def run(args):
    data = args.data.resolve(strict=True)
    out = args.out.resolve()
    if out.is_relative_to(data) or out.exists():
        raise ValueError("use a new output directory outside the dataset")
    if args.case not in discover("mempabench", data).ids:
        raise ValueError("no eligible public probe pair")
    probe = mempa_dialogue(data, args.case, args.phase)
    audit_history = None
    if getattr(args, "history", None):
        from .mempa_history import branch
        if not args.native_user:
            raise ValueError("history replay requires the native simulator")
        audit_history = []
        probe = branch(data, probe, args.history.resolve(strict=True), args.history_mode,
                       without_memory=args.without_memory, audit_history=audit_history)
    elif getattr(args, "without_memory", False) or getattr(args, "history_mode", "events") != "events":
        raise ValueError("choose a history journal")
    if getattr(args, "recall_guidance", False):
        if not args.history or not args.interaction_choice:
            raise ValueError("recall guidance requires a history journal and interaction choices")
        probe["recall_guidance"] = True
    if getattr(args, "interaction_choice", False):
        if not args.native_user:
            raise ValueError("interaction choices require a native user")
        probe["interaction_choice"] = True
    if not getattr(args, "native_user", False) and not 0 < len(probe["opening"].strip()) <= 8000:
        raise ValueError("opening exceeds the diagnostic dialogue limit")
    if args.allow_same_backbone and (args.scripted or args.judge_url):
        raise ValueError("same-backbone simulation is only available for unscored live diagnostics")
    native = getattr(args, "native_user", False)
    simulator = None
    if native:
        # The authored task and files are private inputs to the actor. Only
        # its projected user message and authorized document pages reach the solver.
        probe["opening"] = "Await the native simulated user."
        if not args.allow_same_backbone or args.simulator_model or args.judge_url:
            raise ValueError("native user requires an explicit same-backbone diagnostic")
        role = FORMAL_MODEL
    elif args.scripted:
        if args.simulator_calls != 2:
            raise ValueError("the scripted pilot has exactly two simulator checks")
        if args.simulator_model or args.judge_url:
            raise ValueError("scripted follow-ups cannot be scored")
        simulator, role = scripted_followup, "scripted-followup"
    else:
        if not args.simulator_model:
            raise ValueError("declare the independent simulator model")
        role = args.simulator_model
        simulator = LoopbackSimulator(args.simulator_url, role)
    if bool(args.judge_url) != bool(args.judge_model) or (args.judge_url and not args.criteria):
        raise ValueError("a live judge needs an endpoint, model and private criteria")
    if args.criteria and not (args.criteria.is_file() or args.criteria.resolve() == data):
        raise ValueError("missing private judge criteria")
    if args.judge_url:
        separate_models(FORMAL_MODEL, args.judge_model)
    separate_models(FORMAL_MODEL, role, allow_same_backbone=args.allow_same_backbone)
    budget = pilot_budget(args.solver_calls, args.simulator_calls, judge=bool(args.judge_url))
    check = native_call(args.source, "project", {"raw": "<message>Test</message>"})
    if check.get("message") != "Test":
        raise ValueError("pinned simulator output parser unavailable")
    if not solver_relay():
        raise ValueError("configure the explicit local solver relay")
    out.mkdir(parents=True, exist_ok=False)
    report = await _conversation(args, probe, data, out, budget, role, native, simulator,
                                 audit_history=audit_history)
    result = {"case": args.case, "phase": args.phase, "probe_id": probe["probe_id"],
              "mode": "scripted_followup" if args.scripted else "loopback_simulator",
              "simulator_model_relation": report["simulator_model_relation"],
              "limits": {"solver": budget.solver, "simulator": budget.simulator, "judge": budget.judge},
              "solver_model": FORMAL_MODEL, "solver_calls": budget.snapshot()["solver"],
              "status": report["status"], "reason": report["reason"], "official_score": None,
              "history_writes": report.get("history_writes", 0), "role_requests": budget.snapshot()}
    if native:
        result.update(mode="native_user", actor_error=report.get("actor_error"), turns=len(report["turns"]),
                      document_reads=report.get("document_reads", 0))
    write_json(out / "pilot.json", result)
    if args.criteria and report.get("submission"):
        verdict = grade_behavior(args.source, out / report["submission"], report["submission_sha256"],
                                 args.criteria, budget=budget, model=args.judge_model, endpoint=args.judge_url,
                                 dry_run=not args.judge_url)
        result.update(diagnostic_judge=verdict, role_requests=budget.snapshot())
        if args.judge_url:
            result.update(status=verdict["status"], reason=verdict["reason"])
        write_json(out / "pilot.json", result)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("data", "source", "out"):
        parser.add_argument("--" + name, type=Path, required=True)
    parser.add_argument("--interaction-choice", action="store_true", help="commit native pass-through settings")
    parser.add_argument("--recall-guidance", action="store_true",
                        help="ask the solver to consult saved facts before interaction selection")
    parser.add_argument("--history", type=Path, help="published persona journal directory")
    parser.add_argument("--history-mode", choices=("events", "sessions"), default="events")
    parser.add_argument("--without-memory", action="store_true", help="control with the same simulator state")
    parser.add_argument("--case", required=True, help="paired user_x/fin_NN")
    parser.add_argument("--phase", choices=("before", "after"), required=True)
    parser.add_argument("--solver-calls", type=int, choices=range(2, 13), required=True)
    parser.add_argument("--simulator-calls", type=int, choices=range(2, 7), default=2)
    parser.add_argument("--allow-same-backbone", action="store_true",
                        help="allow unscored diagnostics with the same model in separate roles")
    roles = parser.add_mutually_exclusive_group(required=True)
    roles.add_argument("--scripted", action="store_true", help="use one fixed follow-up, no simulator API")
    roles.add_argument("--native-user", action="store_true", help="run the pinned upstream user session")
    roles.add_argument("--simulator-url")
    parser.add_argument("--simulator-model")
    parser.add_argument("--criteria", type=Path, help="private criteria JSON or the data root for upstream ground truth")
    parser.add_argument("--judge-url")
    parser.add_argument("--judge-model")
    result = asyncio.run(run(parser.parse_args()))
    print(json.dumps(result, ensure_ascii=False))
    if result["status"] == "diagnostic_scored":
        return 0
    check = result.get("diagnostic_judge", {})
    return 0 if (result["status"] == "awaiting_behavior_judge"
                 and (not check or check.get("reason") == "upstream_prompt_validated")) else 2


if __name__ == "__main__":
    raise SystemExit(main())
