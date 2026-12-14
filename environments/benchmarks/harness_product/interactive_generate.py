"""Metered entry for isolated native simulators, not a daily-account integration."""
import argparse
import asyncio
from contextlib import AsyncExitStack
from pathlib import Path

from .personal_common import formal_model
from .product import formal_config, write_json


PARE_FORMAT = ('This is a simulator turn. Return one action in the specified format only. '
               'Use the exact available action name and its parameter schema. '
               'Do not answer in prose. Example format with placeholders:\n'
               'Action: {"action":"<name>","action_input":{}}')


async def execute(args):
    from . import extended_tau2_live as tau, personal_live as proactive

    if not 1 <= args.max_calls <= 500:
        raise ValueError("select 1 to 500 total model calls")
    if args.dataset == "tau2" and not args.domain:
        raise ValueError("select a tau2 domain")
    roles = {"tau2": ("agent", "user", "judge"), "pare": ("observe", "user", "execute"),
             "halo": ("agent",)}[args.dataset]
    config = formal_config()
    config.api_key()
    args.out.mkdir(parents=True, exist_ok=False)
    trial = args.out / "native"
    report = dict(dataset=args.dataset, case=args.case, model=config.model, effort=config.reasoning_effort,
                  credential_env=config.api_key_env, max_calls=args.max_calls, repeat=args.repeat,
                  status="failed", product_worker=False, leaderboard=False)
    models = {}
    if args.dataset == "pare":
        report["format_reminder"] = PARE_FORMAT
    try:
        async with AsyncExitStack() as stack:
            for role in roles:
                models[role] = await stack.enter_async_context(formal_model(args.max_calls))
            factory = tau.dara_decider if args.dataset == "tau2" else proactive.dara_text

            def callback(role):
                decide = factory(models[role])

                async def choose(view):
                    if view.get("role") != role or sum(len(m.calls) for m in models.values()) >= args.max_calls:
                        raise ValueError("role mismatch or combined model call budget exhausted")
                    if args.dataset == "pare":
                        view = dict(view, messages=[*view["messages"], {"role": "user", "content": PARE_FORMAT}])
                    return await decide(view)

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
                                                  max_calls=args.max_calls, max_turns=args.max_steps)
                complete = native["trials_failed"] == 0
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
    p.add_argument("--formal-gpt", action="store_true", required=True)
    raise SystemExit(0 if asyncio.run(execute(p.parse_args())) else 1)
