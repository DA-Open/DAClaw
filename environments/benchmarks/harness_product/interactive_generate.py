"""Run a native interactive benchmark with the evaluated roles on Dara Workers."""
import argparse
import asyncio
from contextlib import AsyncExitStack
from pathlib import Path

from harness.runtime.model_measurement import CallObservation, observe_call
from harness.runtime.models.base import ModelError

from .interactive_worker import native_worker, quota_exhausted
from .personal_common import formal_model
from .product import formal_config, write_json
from .session import ACTOR, SCOPE


PARE_FORMAT = ('This is a simulator turn. Return one action in the specified format only. '
               'Use the exact available action name and its parameter schema. '
               'Use named fields in action_input. For an action with no parameters, pass exactly {}. '
               'Do not answer in prose. Example format with placeholders:\n'
               'Action: {"action":"<name>","action_input":{}}')

PARE_ROLE_POLICY = {
    "observe": ("Use new simulator observations to decide whether a fresh intervention is warranted. "
                "Ground proposals in the relevant source or tool receipt. Avoid repeating an unanswered "
                "proposal on the same evidence and respect rejections. If the native user sends an explicit "
                "approval and the simulator still routes you to observe, the previous confirmation is not "
                "active. Use the native proposal action to offer the grounded, bounded scope again and "
                "let the user decide on that new proposal. Observe can inspect and propose; the simulator "
                "supplies write tools only after it enters execute mode. Use wait if no intervention is warranted."),
    "execute": ("Use the user's authorization and the latest tool receipts to identify what remains. "
                "Act on unfinished authorized work first. After a write, use the most direct available "
                "read-back when its receipt leaves the effect uncertain. Avoid repeating a confirmed action "
                "or retrying an unchanged invalid action. When the approved goal is verified or genuinely "
                "blocked, close the current turn using an available native action."),
}


async def execute(args):
    from . import extended_tau2_live as tau, personal_live as proactive

    if not 1 <= args.max_calls <= 500:
        raise ValueError("select 1 to 500 total model calls")
    if args.dataset == "tau2" and not args.domain:
        raise ValueError("select a tau2 domain")
    roles = {"tau2": ("agent", "user", "judge"), "pare": ("observe", "user", "execute"),
             "halo": ("agent",)}[args.dataset]
    worker_roles = {"observe", "execute"} if args.dataset == "pare" else {"agent"}
    execute_iterations = getattr(args, "pare_execute_iterations", 4)
    if args.dataset == "pare" and not 1 <= execute_iterations <= 20:
        raise ValueError("select 1 to 20 PARE execution iterations")
    config = formal_config()
    config.api_key()
    args.out.mkdir(parents=True, exist_ok=False)
    trial = args.out / "native"
    report = dict(dataset=args.dataset, case=args.case, model=config.model, effort=config.reasoning_effort,
                  credential_env=config.api_key_env, max_calls=args.max_calls, repeat=args.repeat,
                  status="failed", product_worker=False, leaderboard=False,
                  worker_roles=sorted(worker_roles), native_roles=sorted(set(roles) - worker_roles),
                  native_path="native/tau2-text.json" if args.dataset == "tau2" else "native/run.json",
                  worker_turns=[], worker_routes=[], native_retries=[], native_measurements=[])
    models = {}
    if args.dataset == "pare":
        report["format_reminder"] = PARE_FORMAT
        report["pare_role_policy"] = PARE_ROLE_POLICY
        report["pare_execute_iterations"] = execute_iterations
    try:
        async with AsyncExitStack() as stack:
            for role in roles:
                models[role] = await stack.enter_async_context(formal_model(args.max_calls))
            factory = tau.dara_decider if args.dataset == "tau2" else proactive.dara_text
            budget_denied = set()

            def guard(role):
                if role not in models or sum(len(m.calls) for m in models.values()) >= args.max_calls:
                    budget_denied.add(role)
                    raise ModelError("combined model call budget exhausted")

            deliver = await stack.enter_async_context(native_worker(
                config.model, guard, report["worker_turns"], report["worker_routes"]))

            def callback(role):
                decide = factory(models[role])

                async def native_decision(view):
                    # Simulator calls bypass the Worker. Keep their counters separate,
                    # including failed attempts, without storing any role conversation.
                    observation = CallObservation(SCOPE, ACTOR)
                    try:
                        with observe_call(observation):
                            return await decide(view)
                    finally:
                        usage = observation.native_usage
                        report["native_measurements"].append(dict(
                            role=role, native_usage=usage.model_dump(mode="json") if usage else None,
                            native_usage_attribution=observation.attribution()))

                def check_budget():
                    try:
                        guard(role)
                    except ModelError as exc:
                        raise proactive.NativeBudgetExhausted(exc.message) from None

                async def choose(view):
                    if view.get("role") != role:
                        raise ValueError("native role mismatch")
                    check_budget()
                    if args.dataset == "pare":
                        # Keep it in the instruction prefix, after native role policy.
                        messages = view["messages"]
                        index = next((i for i, item in enumerate(messages) if item["role"] != "system"), len(messages))
                        policy = PARE_ROLE_POLICY.get(role)
                        instruction = f"{PARE_FORMAT}\n{policy}" if policy else PARE_FORMAT
                        view = dict(view, messages=[*messages[:index],
                                                    {"role": "system", "content": instruction}, *messages[index:]])
                    if role in worker_roles:
                        budget_denied.discard(role)
                        try:
                            return await deliver(role, view, decide)
                        except RuntimeError:
                            if args.dataset != "tau2" and role in budget_denied:
                                raise proactive.NativeBudgetExhausted("combined model call budget exhausted") from None
                            raise
                    try:
                        return await native_decision(view)
                    except ModelError as error:
                        if args.dataset != "pare" or role != "user" or not error.retryable or quota_exhausted(error):
                            raise
                        check_budget()
                        report["native_retries"].append({"role": role, "http_status": error.status_code,
                                                         "responded": error.details.get("responded")})
                        return await native_decision(view)

                return choose

            if args.dataset == "tau2":
                native = await tau.run_text(args.root / "official/tau2", trial, domain=args.domain,
                                            task_id=args.case, language=args.language, repeat=args.repeat,
                                            native_python=args.native_python, max_steps=args.max_steps,
                                            choose_agent=callback("agent"), choose_user=callback("user"),
                                            choose_judge=callback("judge"))
                complete = (native["trials_evaluated"] == args.repeat
                            and native["trials_without_full_score"] == 0)
            else:
                native = await proactive.run_live(args.dataset, args.root / "official", trial, case=args.case,
                                                  callbacks={role: callback(role) for role in roles},
                                                  native_python=args.native_python, repeat=args.repeat,
                                                  max_calls=args.max_calls, max_turns=args.max_steps,
                                                  pare_execute_iterations=execute_iterations)
                complete = native["trials_failed"] == 0
            report["product_worker"] = bool(report["worker_turns"]) and all(row["verified"] for row in report["worker_turns"])
            complete = complete and report["product_worker"]
            report["status"] = "native_run_completed" if complete else "incomplete"
            return complete
    finally:
        report["calls"] = {role: adapter.calls for role, adapter in models.items()}
        write_json(args.out / "audit.json", report)


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("dataset", choices=("tau2", "pare", "halo"))
    p.add_argument("--case", required=True)
    p.add_argument("--root", type=Path, required=True)
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--native-python", type=Path)
    p.add_argument("--domain")
    p.add_argument("--language", default="en")
    p.add_argument("--repeat", type=int, default=1)
    p.add_argument("--max-calls", type=int, required=True)
    p.add_argument("--max-steps", type=int, required=True)
    p.add_argument("--pare-execute-iterations", type=int, default=4)
    p.add_argument("--formal-gpt", action="store_true", required=True)
    raise SystemExit(0 if asyncio.run(execute(p.parse_args())) else 1)
