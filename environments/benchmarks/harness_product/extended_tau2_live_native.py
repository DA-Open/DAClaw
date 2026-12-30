"""Keyless child for the pinned tau2 text simulation and independent evaluation."""
import argparse
from collections import Counter
from hashlib import sha256
import json
import os
from pathlib import Path
import random
import socket
import sys


def _deny(*args, **kwargs):
    raise RuntimeError("tau2 child has no network access")


def _write(path, value):
    with path.open("x", encoding="utf-8") as stream:
        json.dump(value, stream, ensure_ascii=False, allow_nan=False, indent=2)


def _messages(messages):
    # Upstream messages may carry raw provider data and runtime diagnostics.
    # Forward only the role's own conversation, call IDs, arguments and results.
    return [message.model_dump(mode="json", include={"role", "content", "tool_calls", "id", "error"},
                               exclude_none=True) for message in messages]


def _validate_assertions(text, assertions):
    # Upstream aggregates with all(), so an omitted assertion would otherwise
    # pass silently, and a string "false" could be interpreted as true.
    payload = json.loads(text)
    results = payload.get("results") if isinstance(payload, dict) else None
    if not isinstance(results, list) or any(
        not isinstance(item, dict) or not isinstance(item.get("expectedOutcome"), str)
        or not isinstance(item.get("reasoning"), str) or type(item.get("metExpectation")) is not bool
        for item in results
    ):
        raise ValueError("invalid tau2 natural-language judge response")
    if Counter(item["expectedOutcome"] for item in results) != Counter(assertions):
        raise ValueError("tau2 judge must return exactly one verdict per assertion")


def _generation(role, wire, tag, *, assertions=(), official=False):
    from tau2.data_model.message import AssistantMessage, ToolCall

    serial = 0

    def generate(*, messages, tools=None, response_model=None, **kwargs):
        nonlocal serial
        serial += 1
        catalog = {tool.name: tool for tool in tools or ()}
        request = {"type": "turn", "role": role, "number": serial, "messages": _messages(messages),
                   "tools": [tool.openai_schema for tool in catalog.values()],
                   "response_schema": response_model.model_json_schema() if response_model else None,
                   "call_name": kwargs.get("call_name"), "seed": kwargs.get("seed")}
        print(json.dumps(request, ensure_ascii=False, allow_nan=False), file=wire, flush=True)
        incoming = sys.stdin.readline(2_097_153)
        if not incoming or len(incoming) > 2_097_152:
            raise RuntimeError("missing or oversized model reply")
        reply = json.loads(incoming)
        if official and isinstance(reply, dict) and "calls" in reply:
            # Let the native orchestrator handle mixed messages and tool errors.
            calls = reply["calls"]
            if not isinstance(calls, list) or not calls or set(reply) - {"text", "calls"}:
                raise ValueError("invalid native tool response")
            requested = [ToolCall(id=f"tau-{tag}-{role}-{serial}-{i}", name=c["name"], arguments=c["arguments"])
                         for i, c in enumerate(calls, 1)]
            return AssistantMessage(role="assistant", content=reply.get("text"), tool_calls=requested)
        if not isinstance(reply, dict) or set(reply) not in ({"text"}, {"calls"}):
            raise ValueError("expected exactly one text reply or a nonempty tool-call list")
        if "text" in reply:
            text = reply["text"]
            if not isinstance(text, str) or not text.strip() or len(text) > 16_000:
                raise ValueError("invalid tau2 reply text")
            if response_model is not None:
                response_model.model_validate_json(text)
            if kwargs.get("call_name") == "nl_assertions_eval" and role == "judge":
                _validate_assertions(text, assertions)
            return AssistantMessage.text(text)
        calls = reply["calls"]
        if not isinstance(calls, list) or not 1 <= len(calls) <= 8:
            raise ValueError("invalid tau2 tool call count")
        requested = []
        for index, call in enumerate(calls, 1):
            if not isinstance(call, dict) or set(call) != {"name", "arguments"}:
                raise ValueError("invalid tau2 tool call")
            name, arguments = call["name"], call["arguments"]
            if not isinstance(name, str) or name not in catalog or not isinstance(arguments, dict):
                raise ValueError("model requested a tool outside its role catalog")
            params = catalog[name].params
            if not set(arguments) <= set(params.model_fields):
                raise ValueError("model supplied arguments outside the native schema")
            params.model_validate(arguments)
            requested.append(ToolCall(id=f"tau-{tag}-{role}-{serial}-{index}", name=name, arguments=arguments))
        return AssistantMessage.text("", tool_calls=requested)

    return generate


def _official_config(options):
    """Use the actual released CLI through config creation, before any provider calls or dispatch."""
    from unittest.mock import patch
    from tau2 import cli
    from tau2.runner import cli as runner

    command = ["tau2", "run", "--benchmark", "text", "--domain", options["domain"],
               "--language", options["language"], "--task-ids", options["task_id"]]
    configs = []
    with patch.object(sys, "argv", command), patch.object(
            runner, "run_benchmark", lambda args, config: configs.append(config)):
        cli.main()
    config, = configs
    expected = {"seed": options["seed"], "num_trials": options["repeat"], "max_steps": options["max_steps"],
                "timeout": options["timeout"], "enforce_communication_protocol": options["enforce_communication_protocol"]}
    if any(getattr(config, key) != value for key, value in expected.items()):
        raise ValueError("tau2 CLI defaults differ from selected profile")
    return config


def _call(options):
    from tau2.data_model.simulation import TextRunConfig
    from tau2.multilingual.runtime import language_environment_kwargs, pin_language_artifacts, resolve_task
    from tau2.runner.helpers import select_run_tasks
    from tau2.runner.presets import BenchmarkRequest, resolve_benchmark

    config = _official_config(options) if options.get("official") else TextRunConfig(
                           task_ids=[options["task_id"]], seed=options["seed"], num_trials=options["repeat"],
                           timeout=options["timeout"], max_steps=options["max_steps"],
                           enforce_communication_protocol=True,
                           llm_agent="injected-agent", llm_user="injected-user")
    plan = resolve_benchmark(BenchmarkRequest(preset="text", template=config, output=Path("plan"),
                                              languages=[options["language"]], domains=[options["domain"]]))
    cell, = plan.configs
    loaded = pin_language_artifacts(cell, update=False)
    task, = select_run_tasks(cell, loaded)
    trial_seed = _seed(options)
    # The batch runner resolves the persona from the base seed and the trial
    # ID changes only the per-trial environment / participant seed.
    language_context = resolve_task(loaded, task, options["seed"])
    return cell, task, trial_seed, language_context, language_environment_kwargs(loaded)


def _seed(options):
    generator = random.Random(options["seed"])
    return [generator.randint(0, 1_000_000) for _ in range(options["repeat"])][options["trial"]]


def _simulate(options, wire):
    import tau2.agent.llm_agent as agent
    import tau2.user.user_simulator as user
    from tau2.runner.build import build_text_orchestrator

    cell, task, seed, context, _ = _call(options)
    agent.generate = _generation("agent", wire, options["trial"], official=options.get("official", False))
    user.generate = _generation("user", wire, options["trial"], official=options.get("official", False))
    runner = build_text_orchestrator(cell, task, seed=seed, language_context=context)
    simulation = runner.run()
    simulation.trial = options["trial"]
    simulation.policy = runner.environment.get_policy()
    simulation.language_context = runner.call_context.language
    return {"canonical_task_id": options["task_id"], "simulation": simulation.model_dump(mode="json"),
            "terminal_state": {"agent_db_sha": runner.environment.get_db_hash(),
                               "user_db_sha": runner.environment.get_user_db_hash(),
                               "termination": simulation.termination_reason.value},
            "benchmark": cell.benchmark.model_dump(mode="json")}


def _grade(options, wire, trajectory):
    import tau2.evaluator.evaluator_communicate as comm
    import tau2.evaluator.evaluator_nl_assertions as nl
    from tau2.data_model.semantic_communication import CommunicateScorer, CommunicateScoring
    from tau2.data_model.simulation import SimulationRun
    from tau2.data_model.tasks import RewardType
    from tau2.evaluator.evaluator import EvaluationType, evaluate_simulation

    cell, task, seed, context, env_kwargs = _call(options)
    trajectory_bytes = trajectory.read_bytes()
    saved = json.loads(trajectory_bytes)
    simulation = SimulationRun.model_validate(saved["simulation"])
    if ((simulation.task_id, simulation.trial, simulation.seed) != (task.id, options["trial"], seed)
            or saved["canonical_task_id"] != options["task_id"]
            or saved["benchmark"] != cell.benchmark.model_dump(mode="json")):
        raise ValueError("simulation identity differs from selected task or trial")
    criteria = task.evaluation_criteria
    basis = criteria.reward_basis if criteria else []
    kwargs = dict(simulation=simulation, task=task, solo_mode=False, domain=options["domain"],
                  env_kwargs=env_kwargs, strict_replay=True, customer_language=context.provider_language)

    def evaluate(kind, scoring):
        return evaluate_simulation(evaluation_type=kind, communicate_scoring=scoring, **kwargs).model_dump(mode="json")

    substring = CommunicateScoring(scorer="substring")
    components = {"environment": evaluate(EvaluationType.ENV, substring),
                  "action": evaluate(EvaluationType.ACTION, substring)}
    pending = []
    if (RewardType.COMMUNICATE in basis and criteria.communicate_info
            and cell.communicate_scoring.scorer == CommunicateScorer.SEMANTIC):
        pending.append(RewardType.COMMUNICATE.value)
    if RewardType.NL_ASSERTION in basis and criteria.nl_assertions:
        pending.append(RewardType.NL_ASSERTION.value)
    outcome = None
    if options["judge"] or not pending:
        if options["judge"]:
            comm.generate = _generation("judge", wire, options["trial"])
            nl.generate = _generation("judge", wire, options["trial"],
                                      assertions=criteria.nl_assertions if criteria else ())
        outcome = evaluate(EvaluationType.ALL, cell.communicate_scoring)
    elif RewardType.COMMUNICATE in basis:
        components["communication_substring_diagnostic"] = evaluate(EvaluationType.COMMUNICATE, substring)
    return {"reward_basis": [item.value for item in basis], "components": components,
            "native_reward": outcome, "pending_judge": pending if outcome is None else [],
            "official_dara_score": None, "input_sha256": {"simulate.json": sha256(trajectory_bytes).hexdigest()}}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("phase", choices=("simulate", "grade"))
    parser.add_argument("upstream", type=Path)
    parser.add_argument("settings", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--trajectory", type=Path)
    args = parser.parse_args()
    # Reserve stdout for IPC. Use the parent's sanitized environment and deny
    # native networking even if upstream adds an unexpected provider call.
    wire = sys.stdout
    sys.stdout = sys.stderr
    socket.socket.connect = _deny
    socket.socket.connect_ex = _deny
    socket.create_connection = _deny
    socket.getaddrinfo = _deny
    os.environ["TAU2_DATA_DIR"] = str(args.upstream / "data")
    os.environ["LITELLM_LOCAL_MODEL_COST_MAP"] = "true"
    sys.path.insert(0, str(args.upstream / "src"))
    settings_bytes = args.settings.read_bytes()
    options = json.loads(settings_bytes)
    if args.phase == "simulate":
        result = _simulate(options, wire)
    else:
        result = _grade(options, wire, args.trajectory)
    result.setdefault("input_sha256", {})["settings.json"] = sha256(settings_bytes).hexdigest()
    _write(args.output, result)


if __name__ == "__main__":
    main()
