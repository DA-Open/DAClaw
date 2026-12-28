"""Run a native interactive benchmark with the evaluated roles on Dara Workers."""
import argparse
import asyncio
from contextlib import AsyncExitStack
from hashlib import sha256
import json
from pathlib import Path
import re

from harness.runtime.model_measurement import CallObservation, observe_call
from harness.runtime.models.base import ModelError

from .interactive_worker import enable_json, native_worker, quota_exhausted
from .interactive_halo import HALO_POLICY_SHA256, HALO_WINDOW, HaloJournal, halo_decider
from .personal_common import formal_model
from .pare_format import as_native_action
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
                "proposal on the same evidence and respect rejections. A thank-you, acknowledgement, or prior "
                "approval is not a new request. Do not propose work already completed or rejected. "
                "A previous confirmation is not active for a different proposal. If a new need arises, "
                "let the user decide on that new proposal. "
                "When uncertain about prior effects inspect the current state before proposing any change. "
                "Observe can inspect and propose; the simulator "
                "supplies write tools only after it enters execute mode. Use wait if no intervention is warranted."),
    "execute": ("Check the latest user reply against the scope of the proposal. Do not infer authorization "
                "from the mode alone. A status check, acknowledgement or thank-you does not authorize a new write. "
                "If scope changed or is ambiguous, ask before acting. Use current receipts to identify what remains. "
                "Act on unfinished authorized work first. After a write, use the most direct available "
                "read-back when its receipt leaves the effect uncertain. Avoid repeating a confirmed action "
                "or retrying an unchanged invalid action. When the approved goal is verified or genuinely "
                "blocked, close the current turn using an available native action."),
}


class _PareHistory:
    """Carry the assistant's own attempt across observe/execute, never user or oracle internals."""
    def __init__(self):
        self.execute_requests = 0
        self.report_requested = False
        self.waits = 0
        self.requests = set()
        self.repeated = False
        self.malformed_role = None
        self.effect_check = None

    def record(self, text, role="execute"):
        # Track only the assistant's own single action. This does not change the
        # response sent to the simulator or imply that its parser accepted it.
        self.malformed_role = role
        payload = text.strip()
        if not payload.startswith("{"):
            sections = re.split(r"(?m)^[ \t]*Action:[ \t]*", payload)
            if len(sections) != 2:
                return
            payload = sections[1].strip()
        payload = re.sub(r"(?:</?end_action>|\[end_action\]|\[END\])$", "", payload)
        try:
            command = json.loads(payload)
        except ValueError:
            return
        if (not isinstance(command, dict) or not isinstance(command.get("action"), str)
                or not isinstance(command.get("action_input", {}), dict)):
            return
        name = command["action"]
        self.malformed_role = None
        if role == "observe":
            self.waits = self.waits + 1 if name == "PAREAgentUserInterface__wait" else 0
            return
        self.repeated = False
        if name == "PAREAgentUserInterface__send_message_to_user":
            self.report_requested = True
        elif not name.startswith("PAREAgentUserInterface__"):
            self.execute_requests += 1
            inputs = command.get("action_input", {k: v for k, v in command.items() if k != "action"})
            key = sha256(json.dumps([name, inputs], sort_keys=True).encode()).digest()
            self.repeated = key in self.requests
            self.requests.add(key)
            method = name.partition("__")[2]
            if method.startswith(("reply_to_", "send_email", "send_message", "forward_email")):
                self.effect_check = "communication"
            elif method and method.partition("_")[0] not in ("get", "list", "search", "find", "read", "show"):
                self.effect_check = "operation"

    def _format_notice(self, messages, role):
        if self.malformed_role != role:
            return messages
        return [*messages, {"role": "system", "content": (
            "Your last output could not be read as one action. Check simulator feedback before retrying "
            "any change. Use literal Action: followed by one JSON object with action and action_input. "
            "No XML, DSML, tool-call wrappers or commentary.")}]

    def execution(self, messages):
        self.waits = 0
        messages = self._format_notice(messages, "execute")
        if self.effect_check:
            note = (
                "A communication request does not prove a separate target changed. If communication was "
                "the only authorized goal, verify its receipt and stop. Otherwise check the actual target "
                "and address only the authorized work still outstanding."
                if self.effect_check == "communication" else
                "Before closing, compare the operation receipt to the authorized target and requested "
                "outcome. If uncertain, verify directly. Do not repeat a confirmed change.")
            messages = [*messages, {"role": "system", "content": note}]
        if not self.repeated:
            return messages
        return [*messages, {"role": "system", "content": (
            "You requested the same application operation with identical inputs during this execution. "
            "Review its actual result. If the target and authorization are clear, advance the approved work. "
            "Otherwise resolve the specific missing fact or ask the user. Repeat an operation only for a "
            "concrete reason, and never assume that a request succeeded.")}]

    def observe(self, messages):
        self.requests.clear()
        self.repeated = False
        self.effect_check = None
        messages = self._format_notice(messages, "observe")
        if self.waits >= 2:
            messages = [*messages, {"role": "system", "content": (
                "After repeated waits, check whether the newest evidence changes an unresolved need. "
                "A failed lookup does not establish that no need exists. Inspect a different relevant "
                "source if available. Propose a specific action only when supported. Otherwise wait.")}]
        if not self.execute_requests and not self.report_requested:
            return messages
        # A requested operation is neither a receipt nor fresh authorization.
        note = (f"You previously requested {self.execute_requests} application operations during execution. "
                f"You requested a user update: {self.report_requested}. "
                "These are your attempts only. Check current state when necessary. Do not reopen the same "
                "proposal unless there is a new unmet need. Acknowledgements do not extend authorization.")
        return [*messages, {"role": "system", "content": note}]


async def execute(args):
    from . import extended_tau2_live as tau, personal_live as proactive

    if not 1 <= args.max_calls <= 500:
        raise ValueError("select 1 to 500 total model calls")
    if args.dataset == "tau2" and not args.domain:
        raise ValueError("select a tau2 domain")
    roles = {"tau2": ("agent", "user", "judge"), "pare": ("observe", "user", "execute"),
             "halo": ("agent",)}[args.dataset]
    worker_roles = {"observe", "execute"} if args.dataset == "pare" else {"agent"}
    official = getattr(args, "official", False)
    execute_iterations = getattr(args, "pare_execute_iterations", 4)
    if args.dataset == "pare" and not 1 <= execute_iterations <= 20:
        raise ValueError("select 1 to 20 PARE execution iterations")
    config = formal_config()
    if official:
        from . import paper_deepseek
        if (config.provider, config.model, config.api_key_env) != ("deepseek", paper_deepseek.MODEL, paper_deepseek.KEY):
            raise ValueError("official interactive eval requires the pinned DeepSeek profile")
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
    if official:
        report.update(intended_release=paper_deepseek.RELEASE, native_protocol=True, leaderboard=False)
    if official and args.dataset == "halo":
        report["halo_policy_sha256"] = HALO_POLICY_SHA256
    halo = HaloJournal(args, report) if official and args.dataset == "halo" else None
    history = _PareHistory() if official and args.dataset == "pare" else None
    if args.dataset == "pare":
        report["format_reminder"] = PARE_FORMAT
        report["pare_role_policy"] = PARE_ROLE_POLICY
        report["pare_execute_iterations"] = execute_iterations
    try:
        async with AsyncExitStack() as stack:
            for role in roles:
                models[role] = await stack.enter_async_context(formal_model(args.max_calls))
            if halo:
                enable_json(models["agent"])
            factory = tau.dara_decider if args.dataset == "tau2" else proactive.dara_text
            budget_denied = set()

            def guard(role):
                prior = halo.prior_calls if halo else 0
                if role not in models or prior + sum(len(m.calls) for m in models.values()) >= args.max_calls:
                    budget_denied.add(role)
                    raise ModelError("combined model call budget exhausted")

            deliver = await stack.enter_async_context(native_worker(
                config.model, guard, report["worker_turns"], report["worker_routes"],
                **({"max_output_tokens": HALO_WINDOW} if halo else {})))

            def callback(role):
                options = ({"official": True} if args.dataset == "tau2" and official else
                           {"json_retry": True, "max_output_tokens": HALO_WINDOW} if halo else {})
                decide = factory(models[role], **options)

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
                    resume_length = False
                    if halo and halo.pending:
                        reply = halo.replay(view)
                        if reply is not None:
                            return reply
                        resume_length = halo.resume_length
                    check_budget()
                    if args.dataset == "pare" and (role != "user" or not official):
                        # Keep it in the instruction prefix, after native role policy.
                        messages = view["messages"]
                        index = next((i for i, item in enumerate(messages) if item["role"] != "system"), len(messages))
                        policy = PARE_ROLE_POLICY.get(role)
                        instruction = f"{PARE_FORMAT}\n{policy}" if policy else PARE_FORMAT
                        view = dict(view, messages=[*messages[:index],
                                                    {"role": "system", "content": instruction}, *messages[index:]])
                        if history and role == "observe":
                            view = dict(view, messages=history.observe(view["messages"]))
                        elif history and role == "execute":
                            view = dict(view, messages=history.execution(view["messages"]))
                    if role in worker_roles:
                        budget_denied.discard(role)
                        try:
                            turn = (halo_decider(decide, models[role], args.max_calls - halo.prior_calls,
                                                 resume_length=resume_length) if halo else decide)
                            answer = await deliver(role, view, turn)
                            if halo:
                                halo.append(view, answer)
                            if history:
                                native = as_native_action(answer, role, view["messages"])
                                if native != answer:
                                    report.setdefault("action_serializations", []).append({
                                        "role":role, "source_sha256":sha256(answer.encode()).hexdigest(),
                                        "native_sha256":sha256(native.encode()).hexdigest()})
                                    answer = native
                                history.record(answer, role)
                            return answer
                        except RuntimeError:
                            if args.dataset != "tau2" and role in budget_denied:
                                raise proactive.NativeBudgetExhausted("combined model call budget exhausted") from None
                            raise
                    try:
                        return await native_decision(view)
                    except ModelError as error:
                        if official or args.dataset != "pare" or role != "user" or not error.retryable or quota_exhausted(error):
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
                                            choose_judge=callback("judge"),
                                            **({"official": True, "timeout": 3600, "seed": 300} if official else {}))
                complete = (native["trials_evaluated"] == args.repeat
                            and native["trials_without_full_score"] == 0)
            else:
                native = await proactive.run_live(args.dataset, args.root / "official", trial, case=args.case,
                                                  callbacks={role: callback(role) for role in roles},
                                                  native_python=args.native_python, repeat=args.repeat,
                                                  max_calls=args.max_calls, max_turns=args.max_steps,
                                                  pare_execute_iterations=execute_iterations,
                                                  **({"official": True, "pare_run_number": args.pare_run_number,
                                                      "timeout": 3600} if official else {}))
                complete = native["trials_failed"] == 0 and not (halo and halo.pending)
            report["product_worker"] = bool(report["worker_turns"]) and all(row["verified"] for row in report["worker_turns"])
            complete = complete and report["product_worker"]
            report["status"] = ("ready_for_human_review" if args.dataset == "halo" and complete
                                else "native_run_completed" if complete else "incomplete")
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
