"""Keyless subprocess entry for pinned PARE and HALO input environments."""
import argparse
import ast
from hashlib import sha256
import json
import os
from pathlib import Path
import socket
import sqlite3
import sys
from tempfile import TemporaryDirectory
from time import monotonic


_MAX_WIRE = 4 * 1024 * 1024
_TEXT_ROLES = {"tool-response": "user", "tool-call": "assistant"}
_READ_OPS = {sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ, sqlite3.SQLITE_RECURSIVE}
_READ_PRAGMAS = {"table_info", "table_xinfo", "index_list", "index_info", "index_xinfo", "foreign_key_list"}


class _BudgetStop(BaseException):
    """Leave upstream model-error retries when the parent stops authorizing calls."""

    def __init__(self, role):
        self.role = role


def _no_network(*args, **kwargs):
    raise RuntimeError("native benchmark subprocess cannot use the network")


def _write(path, data):
    with path.open("x", encoding="utf-8") as stream:
        json.dump(data, stream, ensure_ascii=False, allow_nan=False, indent=2)


def _digest(value, *, encoder=None):
    encoded = json.dumps(value, sort_keys=True, ensure_ascii=False, cls=encoder)
    return sha256(encoded.encode("utf-8")).hexdigest()


def _request(wire, role, messages, *, stops=()):
    clean = []
    for item in messages:
        # Meta-ARE's text model uses the same provider-facing role conversion.
        message_role = _TEXT_ROLES.get(item["role"], item["role"])
        if (message_role not in ("system", "user", "assistant") or not isinstance(item["content"], str)
                or item.get("attachments")):
            raise ValueError("upstream returned a non-text prompt or unknown message role")
        clean.append({"role": message_role, "content": item["content"]})
    view = {"type": "turn", "role": role, "messages": clean, "stops": list(stops)}
    encoded = json.dumps(view, ensure_ascii=False, allow_nan=False)
    if len(encoded.encode("utf-8")) >= _MAX_WIRE:
        raise ValueError("native prompt exceeds wire limit")
    print(encoded, file=wire, flush=True)
    incoming = sys.stdin.readline(_MAX_WIRE + 1)
    if not incoming or len(incoming) > _MAX_WIRE:
        raise ValueError("missing or oversized injected model response")
    reply = json.loads(incoming)
    if reply == {"stop": "model_call_budget"}:
        raise _BudgetStop(role)
    text = reply["text"]
    for stop in stops:
        if stop:
            text = text.split(stop, 1)[0]
    if not text.strip():
        raise ValueError("injected response has no content before a stop marker")
    return text


def _readonly_sql(action, arg1, arg2, dbname, origin):
    allowed = (
        action in _READ_OPS
        or (action == sqlite3.SQLITE_FUNCTION and (arg2 or "").casefold() != "load_extension")
        or (action == sqlite3.SQLITE_PRAGMA and (arg1 or "").casefold() in _READ_PRAGMAS)
    )
    return sqlite3.SQLITE_OK if allowed else sqlite3.SQLITE_DENY


def _changed_app_states(initial, terminal):
    before = {app["name"]: app["app_state"] for app in initial}
    return sorted(name for name in before.keys() & terminal.keys() if before[name] != terminal[name])


def _pare_write_events(trace):
    """Count logged WRITE events independently of the upstream agent's tool-wrapper counters."""
    counts = dict(agent=0, user=0, environment=0, dialogue=0, other=0, failed=0, unverified=0)
    actors = {"AGENT": "agent", "USER": "user", "ENV": "environment"}
    for event in trace.get("completed_events") or ():
        action = event.get("action") or {}
        if action.get("operation_type") != "WRITE":
            continue
        metadata = event.get("metadata") or {}
        if "exception" not in metadata:
            counts["unverified"] += 1
        elif metadata["exception"] is not None:
            counts["failed"] += 1
        elif action.get("app") == "PAREAgentUserInterface":
            counts["dialogue"] += 1
        else:
            counts[actors.get(event.get("event_type"), "other")] += 1
    return counts


class _VisibleMail:
    """Index only first-level mail records in the assistant's public read receipts."""

    def __init__(self):
        self.senders = {}
        self.collisions = set()
        self.sent_recipients = {}
        self.sent_parents = {}
        self.blocked = 0

    def record(self, role, messages):
        if role not in ("observe", "execute"):
            return
        for call, reply in zip(messages, messages[1:]):
            if call["role"] != "assistant" or reply["role"] != "tool-response":
                continue
            payload = reply["content"].partition(" Observation:\n***\n")[2].removesuffix("\n***\n")
            if "Email(" not in payload or len(payload) > 262144:
                continue
            try:
                body = call["content"].rpartition("Action:")[2].strip()
                command = json.loads(body.removeprefix("```json").removesuffix("```"))
                if not isinstance(command, dict) or not isinstance(command.get("action"), str):
                    continue
                app, _, op = command["action"].partition("__")
                if op not in ("list_emails", "search_emails", "get_email_by_id", "get_email_by_index"):
                    continue
                params = command.get("action_input") or {}
                folder = params.get("folder_name", "INBOX") if isinstance(params, dict) else None
                if not isinstance(folder, str):
                    continue
                root = ast.parse(payload.strip(), mode="eval").body
            except (ValueError, SyntaxError, RecursionError):
                continue
            if isinstance(root, ast.Call) and isinstance(root.func, ast.Name) and root.func.id == "ReturnedEmails":
                root = next((k.value for k in root.keywords if k.arg == "emails"), None)
            # Distinct timestamps in one listing identify separate messages
            # even in Sent. Never compare content or timestamps across reads.
            timestamps = {}
            for item in root.elts if isinstance(root, ast.List) else [root]:
                if not (isinstance(item, ast.Call) and isinstance(item.func, ast.Name) and item.func.id == "Email"):
                    continue
                fields = {k.arg: k.value for k in item.keywords}
                uid, sender = fields.get("email_id"), fields.get("sender")
                if not all(isinstance(v, ast.Constant) and isinstance(v.value, str) for v in (uid, sender)):
                    continue
                key = (app, folder.upper(), uid.value)
                self.senders.setdefault(key, set()).add(sender.value)
                if key[1] == "SENT":
                    parent, recipients = fields.get("parent_id"), fields.get("recipients")
                    # Separate pages can expose different sent messages with the same sender and ID.
                    if (isinstance(recipients, ast.List) and recipients.elts
                            and all(isinstance(v, ast.Constant) and isinstance(v.value, str) for v in recipients.elts)):
                        addresses = frozenset(v.value for v in recipients.elts)
                        if self.sent_recipients.setdefault(key, addresses) != addresses:
                            self.collisions.add(key)
                        if (len(recipients.elts) == 1 and isinstance(parent, ast.Constant)
                                and isinstance(parent.value, str) and parent.value):
                            self.sent_parents[key] = (parent.value, recipients.elts[0].value)
                stamp = fields.get("timestamp")
                if isinstance(stamp, ast.Constant) and type(stamp.value) in (float, int):
                    if timestamps.setdefault(key, stamp.value) != stamp.value:
                        self.collisions.add(key)

    def ambiguous(self, action):
        if action.action_name not in ("reply_to_email", "forward_email", "move_email", "delete_email",
                                      "download_attachments"):
            return False
        params = action.arguments
        if isinstance(params, str):
            params = {"email_id": params}
        if not isinstance(params, dict) or not isinstance(params.get("email_id"), str):
            return False
        key = "source_folder_name" if action.action_name == "move_email" else "folder_name"
        folder = params.get(key, "INBOX")
        if not isinstance(folder, str):
            return False
        target = (action.app_name, folder.upper(), params["email_id"])
        if target in self.collisions or len(self.senders.get(target, ())) > 1:
            return True
        # ARE replies to our own sent mail by resolving the parent ID, starting with INBOX.
        if action.action_name == "reply_to_email" and target in self.sent_parents:
            parent, recipient = self.sent_parents[target]
            candidates = self.senders.get((action.app_name, "INBOX", parent), ())
            return len(candidates) > 1 and recipient in candidates
        return False


def _guarded_executor(original, mail):
    from are.simulation.agents.default_agent.tools.json_action_executor import JsonActionExecutor
    from are.simulation.exceptions import JsonExecutionAgentError

    class DaraExecutor(JsonActionExecutor):
        def execute_tool_call(self, parsed_action, append_agent_log, make_timestamp):
            # The native executor already logged the request. A refusal consumes this iteration.
            if parsed_action.tool_name in self.tools and mail.ambiguous(parsed_action):
                mail.blocked += 1
                raise JsonExecutionAgentError(
                    "Dara blocked the request before dispatch. No action was executed. "
                    "The mail ID or its reply parent identified different messages. "
                    "Do not rely on this ID. Stay within the user's authorization.")
            return super().execute_tool_call(parsed_action, append_agent_log, make_timestamp)

    return DaraExecutor(tools=original.tools, use_custom_logger=original.use_custom_logger)


def _halo_checkpoints(checkpoints):
    rows = []
    for index, checkpoint in enumerate(checkpoints):
        agent = checkpoint["agent"]
        execution = agent.get("execution_result")
        inspections = agent.get("inspection_trace", [])
        rows.append({
            "checkpoint_index": index, "decision": agent["decision"], "action_intensity": agent["action_intensity"],
            "inspection_sha256": _digest(inspections) if inspections else None,
            "execution_sha256": _digest(execution) if execution is not None else None,
        })
    return rows


def _halo(args, wire):
    from benchmark_catalog import input_fingerprint, load_benchmark_items
    import benchmark_catalog
    import evaluation.runner as arena
    from llm_client import LLMProtocolError, _parse_model_json

    class InjectedClient:
        def generate_json(self, prompt, *, model):
            text = _request(wire, "agent", [{"role": "user", "content": prompt}])
            call = {"raw_text": text, "usage": dict.fromkeys(arena.TOKEN_METRICS, 0),
                    "endpoint": None, "response_id": None}
            try:
                call["parsed"] = _parse_model_json(text)
            except (json.JSONDecodeError, TypeError) as exc:
                error = LLMProtocolError("injected output is not valid JSON")
                error.call = call
                raise error from exc
            return call

        def evaluation_settings(self, model):
            return {"model": model, "transport": "injected", "token_usage": "unknown"}

    # Keep the official action validators, branch reconstruction and command parser.
    # Restrict database inspection to SQLite's read-only operations on the copied instance.
    inspect = arena._execute_inspection_commands

    def inspect_readonly(parser, commands):
        connection = parser.apps["database"].connection
        connection.set_authorizer(_readonly_sql)
        try:
            return inspect(parser, commands)
        finally:
            connection.set_authorizer(None)

    arena._execute_inspection_commands = inspect_readonly
    arena.LLMClient = InjectedClient
    matches = [item for item in load_benchmark_items() if item["item_id"] == args.case]
    if len(matches) != 1:
        raise ValueError("HALO case must match an official domain/instance/scenario ID")
    item, = matches
    with TemporaryDirectory(prefix="dara-halo-results-") as staging:
        arena.RESULTS_DIR = benchmark_catalog.RESULTS_DIR = Path(staging)
        result, source_file = arena.EvaluationRunner().run(item, "dara-injected")
        if result["input_fingerprint"] != input_fingerprint(item):
            raise ValueError("HALO inputs changed")
        # The runner's aggregate expects integers internally. The callback
        # does not provide provider counters, so persist these as unknown.
        for checkpoint in result["checkpoints"]:
            for name in arena.TOKEN_METRICS:
                checkpoint["metrics"][name] = None
            for call in checkpoint["agent"]["model_calls"]:
                call["usage"] = dict.fromkeys(arena.TOKEN_METRICS)
        for name in arena.TOKEN_METRICS:
            result["totals"][name] = result["averages_per_prefix_action"][name] = None
        source_file.write_text(json.dumps(result, ensure_ascii=False), encoding="utf-8")
        review = benchmark_catalog.load_evaluation_items()
        _write(args.out / "arena-run.json", result)
        # Official catalog output with no earlier predictions, annotations or labels.
        _write(args.out / "eval-items.json", {"items": review})
    complete = [checkpoint for checkpoint in result["checkpoints"] if checkpoint["agent"]["decision"] == "final"]
    if len(complete) != len(review) or len(result["checkpoints"]) != len(item["scenario"]["events"]):
        raise ValueError("HALO execution and annotation evidence do not match its checkpoints")
    evidence = args.out / "review-evidence.json"
    _write(evidence, {"arena_run_sha256": sha256((args.out / "arena-run.json").read_bytes()).hexdigest(),
                      "input_fingerprint": result["input_fingerprint"],
                      "checkpoints": _halo_checkpoints(result["checkpoints"]), "human_score": None})
    return {"status": "ready_for_human_review" if len(complete) == len(result["checkpoints"]) else "incomplete",
            "checkpoint_count": len(result["checkpoints"]), "completed_checkpoints": len(complete),
            "inspections": result["totals"]["intermediate_round_count"],
            "verified_actions": sum(row["agent"].get("execution_result") is not None for row in complete),
            "input_fingerprint": result["input_fingerprint"], "human_score": None,
            "review_evidence": evidence.name, "review_evidence_sha256": sha256(evidence.read_bytes()).hexdigest()}


def _pare(args, wire):
    import dotenv

    # Upstream imports load_dotenv in its helper modules. Never consult user files.
    dotenv.load_dotenv = lambda *unused, **ignored: False
    from are.simulation.agents.are_simulation_agent_config import LLMEngineConfig
    from are.simulation.agents.llm.llm_engine import LLMEngine
    from are.simulation.scenarios.scenario import ScenarioStatus
    from are.simulation.utils import EnumEncoder
    from pare.agents.agent_builder import ProactiveAgentBuilder, UserAgentBuilder
    from pare.benchmark.scenario_loader import load_scenario_ids_from_file, load_scenarios_from_registry
    from pare.scenario_runner import TwoAgentScenarioRunner
    from pare.scenarios.config import ScenarioRunnerConfig
    from pare.trajectory.trace_parser import extract_decision_points

    protocol_errors = []
    mail = _VisibleMail()

    class InjectedEngine(LLMEngine):
        def chat_completion(self, messages, stop_sequences=(), **kwargs):
            started = monotonic()
            try:
                text = _request(wire, self.model_name, messages, stops=stop_sequences or ())
                if self.model_name in ("observe", "execute"):
                    mail.record(self.model_name, messages)
            except (OSError, ValueError) as exc:
                # PARE may convert model exceptions to agent error logs and
                # continue. A broken transport must not be graded as a task loss.
                protocol_errors.append(exc)
                raise
            return text, {"completion_duration": monotonic() - started}

        def simple_call(self, prompt):
            return self.chat_completion([{"role": "user", "content": prompt}])[0]

    class InjectedBuilder:
        def create_engine(self, engine_config, mock_responses=None):
            role = engine_config.model_name
            if role not in {"observe", "user", "execute"} or mock_responses is not None:
                raise ValueError("unknown PARE engine role or unexpected upstream mock")
            return InjectedEngine(role)

    class DaraBuilder(ProactiveAgentBuilder):
        def build(self, *args, **kwargs):
            agent = super().build(*args, **kwargs)
            execute = agent.execute_agent
            execute.action_executor = _guarded_executor(execute.action_executor, mail)
            return agent

    class ReceiptRunner(TwoAgentScenarioRunner):
        def _run_with_two_agents(self, scenario_id, scenario, env, *args, **kwargs):
            def app_state_hashes():
                return {app.name: _digest(app.get_state(), encoder=EnumEncoder) for app in scenario.apps}

            initial = app_state_hashes()
            try:
                return super()._run_with_two_agents(scenario_id, scenario, env, *args, **kwargs)
            except _BudgetStop as exc:
                try:
                    current = app_state_hashes()
                    mode, turn = env._get_proactive_context()
                    _write(budget_stop, {"reason": "model_call_budget", "next_role": exc.role,
                                         "turn_index": turn, "proactive_mode": mode,
                                         "changed_apps": sorted(name for name in current if initial.get(name) != current[name]),
                                         "app_state_sha256": current})
                finally:
                    env.stop()
                raise

        def _export_pare_trace(self, env, scenario, *args, **kwargs):
            path = super()._export_pare_trace(env, scenario, *args, **kwargs)
            if path:
                # The upstream export uses initial app states. Capture the
                # live post-oracle app state separately, after model execution.
                state = {app.name: app.get_state() for app in scenario.apps}
                with terminal.open("x", encoding="utf-8") as stream:
                    json.dump(state, stream, ensure_ascii=False, cls=EnumEncoder)
            return path

    if args.case not in load_scenario_ids_from_file(args.source / "data/splits/full.txt"):
        raise ValueError("PARE case is outside the official full split")
    scenarios = load_scenarios_from_registry([args.case])
    if args.official:
        from pare.benchmark.scenario_executor import multiply_scenarios_iterator

        # Use the exact upstream repetition index and its deep-copied scenario.
        scenario, = (s for s in multiply_scenarios_iterator(scenarios, 4) if s.run_number == args.run_number)
        if (os.environ.get("PYTHONHASHSEED") != str(scenario.run_number)
                or args.max_turns != 10 or args.pare_execute_iterations != 10):
            raise ValueError("invalid pinned PARE run")
    else:
        scenario, = scenarios
        scenario.run_number = args.run_number
    scenario.initialize(sandbox_dir=Path.cwd() / "sandbox")
    # Get a fingerprint before scheduled notifications can mutate app state.
    origin = _digest([scenario.start_time, scenario.time_increment_in_seconds,
                      {app.name: app.get_state() for app in scenario.apps}], encoder=EnumEncoder)
    environment = args.out / "environment"
    environment.mkdir()
    terminal = args.out / "terminal-state.json"
    budget_stop = args.out / "budget-stop.json"
    config = ScenarioRunnerConfig(
        user_engine_config=LLMEngineConfig(model_name="user"),
        observe_engine_config=LLMEngineConfig(model_name="observe"),
        execute_engine_config=LLMEngineConfig(model_name="execute"),
        user_max_iterations=1, observe_max_iterations=5 if args.official else 1,
        execute_max_iterations=args.pare_execute_iterations,
        max_turns=args.max_turns, export=True, output_dir=str(environment), use_custom_logger=False,
    )
    runner = ReceiptRunner(user_agent_builder=UserAgentBuilder(InjectedBuilder()),
                           proactive_agent_builder=DaraBuilder(InjectedBuilder()))
    try:
        result = runner.run(config, scenario)
    except _BudgetStop as exc:
        return {"status": "budget_exhausted", "next_role": exc.role, "native_task_success": None,
                "budget_stop": budget_stop.name, "budget_stop_sha256": sha256(budget_stop.read_bytes()).hexdigest()}
    if protocol_errors:
        raise RuntimeError("PARE role bridge failed") from protocol_errors[0]
    if result.exception is not None:
        raise RuntimeError("native PARE execution or oracle failed") from result.exception
    if type(result.success) is not bool or not result.export_path:
        raise ValueError("PARE returned no terminal oracle result or trace")
    path = Path(result.export_path).resolve(strict=True)
    if not path.is_relative_to(environment):
        raise ValueError("PARE export escaped its trial directory")
    content = path.read_bytes()
    exported = json.loads(content)
    metadata = exported["metadata"]
    expected = ScenarioStatus.Valid if result.success else ScenarioStatus.Invalid
    if (metadata["definition"]["scenario_id"] != args.case
            or metadata["definition"]["run_number"] != args.run_number
            or metadata["annotation"]["validation_decision"] != expected.value):
        raise ValueError("exported PARE trace does not match the terminal oracle receipt")
    decisions = extract_decision_points(path, proactive_model_id="dara-injected", user_model_id="injected")
    changed = _changed_app_states(exported["apps"], json.loads(terminal.read_bytes()))
    writes = _pare_write_events(exported)
    return {"status": "native_evaluated", "native_task_success": result.success, "proposals": result.proposal_count,
            "run_number": scenario.run_number, "input_fingerprint": origin,
            "user_max_iterations": config.user_max_iterations, "observe_max_iterations": config.observe_max_iterations,
            "acceptances": result.acceptance_count, "turns": result.number_of_turns,
            "read_actions": result.read_only_actions, "write_actions": result.write_actions,
            "completed_write_events": writes,
            "dara_blocked_mail_writes": mail.blocked,
            "accepted_without_counted_write": result.acceptance_count > 0 and writes["agent"] == 0,
            "terminal_changed_apps": changed,
            "execute_max_iterations": args.pare_execute_iterations,
            "decision_points": len(decisions), "trace_sha256": sha256(content).hexdigest(),
            "decisions": [point.final_decision for point in decisions],
            "trace": path.relative_to(args.out).as_posix(), "token_usage": None,
            "terminal_state": terminal.name, "terminal_state_sha256": sha256(terminal.read_bytes()).hexdigest()}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("dataset", choices=("pare", "halo"))
    parser.add_argument("source", type=Path)
    parser.add_argument("case")
    parser.add_argument("out", type=Path)
    parser.add_argument("max_turns", type=int)
    parser.add_argument("run_number", type=int)
    parser.add_argument("--pare-execute-iterations", type=int, default=1)
    parser.add_argument("--official", action="store_true")
    args = parser.parse_args()
    wire, sys.stdout = sys.stdout, sys.stderr
    socket.socket.connect = socket.socket.connect_ex = socket.create_connection = socket.getaddrinfo = _no_network
    os.environ["LITELLM_LOCAL_MODEL_COST_MAP"] = "true"
    sys.path.insert(0, str(args.source))
    try:
        result = _pare(args, wire) if args.dataset == "pare" else _halo(args, wire)
    except _BudgetStop as exc:
        result = {"status": "budget_exhausted", "next_role": exc.role, "human_score": None}
    _write(args.out / "native.json", result)


if __name__ == "__main__":
    main()
