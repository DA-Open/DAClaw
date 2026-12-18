"""Keyless subprocess entry for pinned PARE and HALO input environments."""
import argparse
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
    from llm_client import LLMProtocolError

    class InjectedClient:
        def generate_json(self, prompt, *, model):
            text = _request(wire, "agent", [{"role": "user", "content": prompt}])
            try:
                payload = json.loads(text)
            except json.JSONDecodeError as exc:
                raise LLMProtocolError("injected output is not valid JSON") from exc
            return {"parsed": payload, "raw_text": text, "usage": dict.fromkeys(arena.TOKEN_METRICS, 0),
                    "endpoint": None, "response_id": None}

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

    class InjectedEngine(LLMEngine):
        def chat_completion(self, messages, stop_sequences=(), **kwargs):
            started = monotonic()
            try:
                text = _request(wire, self.model_name, messages, stops=stop_sequences or ())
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
    scenario, = load_scenarios_from_registry([args.case])
    scenario.run_number = args.run_number
    scenario.initialize(sandbox_dir=Path.cwd() / "sandbox")
    environment = args.out / "environment"
    environment.mkdir()
    terminal = args.out / "terminal-state.json"
    budget_stop = args.out / "budget-stop.json"
    config = ScenarioRunnerConfig(
        user_engine_config=LLMEngineConfig(model_name="user"),
        observe_engine_config=LLMEngineConfig(model_name="observe"),
        execute_engine_config=LLMEngineConfig(model_name="execute"),
        user_max_iterations=1, observe_max_iterations=1, execute_max_iterations=args.pare_execute_iterations,
        max_turns=args.max_turns, export=True, output_dir=str(environment), use_custom_logger=False,
    )
    runner = ReceiptRunner(user_agent_builder=UserAgentBuilder(InjectedBuilder()),
                           proactive_agent_builder=ProactiveAgentBuilder(InjectedBuilder()))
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
    return {"status": "native_evaluated", "native_task_success": result.success, "proposals": result.proposal_count,
            "acceptances": result.acceptance_count, "turns": result.number_of_turns,
            "read_actions": result.read_only_actions, "write_actions": result.write_actions,
            "accepted_without_counted_write": result.acceptance_count > 0 and result.write_actions == 0,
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
