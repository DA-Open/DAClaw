"""Exercise MiuLife local recovery and simulator failures with no model provider."""

from contextlib import asynccontextmanager
import json
import subprocess
from types import SimpleNamespace

import pytest

from environments.benchmarks.harness_product import miulife
from harness.action_planner import Action, Observation, pursue
from harness.contracts import Actor
from harness.cross_app import Unconfirmed


def harness(monkeypatch, tmp_path, replies, execute):
    scripted = iter(replies)
    model = SimpleNamespace(calls=[], cap=10)

    @asynccontextmanager
    async def provider(*args):
        yield model

    @asynccontextmanager
    async def session(*args):
        yield None, None, ()

    async def conversation(api):
        return "controlled"

    async def turn(system, api, cid, prompt, key):
        assert len(model.calls) < model.cap
        model.calls.append(key)
        return {"verified": True, "receipt": {"task_id": key},
                "reply": {"text": next(scripted), "status": "succeeded"},
                "task": {"error": None}}

    def call(operation, *args):
        return "Plan a purchase\n# 可用的 app 工具\n  - shop.search（query）" if operation == "brief" else ""

    monkeypatch.setattr(miulife, "model_for", provider)
    monkeypatch.setattr(miulife, "product_session", session)
    monkeypatch.setattr(miulife, "new_conversation", conversation)
    monkeypatch.setattr(miulife, "product_turn", turn)
    return SimpleNamespace(formal=False, out=tmp_path, execute=execute, call=call), model


@pytest.mark.asyncio
async def test_previous_identical_local_feedback_hits_shared_repeat_guard():
    dispatched = []

    async def decide(history):
        return Action("work", {"index": len(history)}) if len(history) < 5 else Action("format_error", {})

    async def dispatch(actor, action, key):
        dispatched.append(action.name)
        return Observation("Acknowledge." if action.name == "work" else "Return a JSON action.")

    with pytest.raises(Unconfirmed, match="repeated action"):
        await pursue(Actor(scope_id="fixture", actor_id="owner"), "repeat-fixture",
                     {"work": "", "format_error": ""}, decide, dispatch, lambda *_: True,
                     max_steps=10, timeout=2)
    assert dispatched == ["work"] * 5 + ["format_error"] * 3


@pytest.mark.asyncio
@pytest.mark.parametrize("failures,expected", [
    (["evidence_refs"], ["wait"]),
    (["evidence_refs", "evidence_refs"], []),
    (["artifact_readable"], []),
])
async def test_only_one_repair_before_any_dispatch(monkeypatch, tmp_path, failures, expected):
    dispatched = []

    async def execute(actor, action, key):
        dispatched.append(action.name)
        return Observation("confirmed")

    sim, model = harness(monkeypatch, tmp_path, [], execute)
    model.workspace_actions = True
    prompts = []

    async def turn(system, api, cid, prompt, key):
        prompts.append(prompt)
        index = len(model.calls)
        model.calls.append(key)
        failed = index < len(failures)
        check = [{"id": failures[index], "status": "failed"}] if failed else []
        text = '{"name":"shop.search","arguments":{"query":"invalid"}}' if failed else (
            '{"name":"wait","arguments":{"minutes":1}}' if index == 1 else '{"name":"stop","arguments":{}}')
        return {"verified": not failed, "receipt": {"task_id": key},
                "reply": {"text": text, "status": "failed" if failed else "succeeded"},
                "task": {"verification": [{"checks": check}],
                         "error": {"code": "verification_failed"} if failed else None}}

    monkeypatch.setattr(miulife, "product_turn", turn)
    receipt = await miulife.solve(sim, tmp_path, 1, 10, agent_only=True)
    assert dispatched == expected and not receipt["completed"]
    assert receipt["actions"].count("format_error") == int(failures[0] == "evidence_refs")
    if len(prompts) > 1:
        assert "无效凭据" in prompts[1] and "invalid" not in prompts[1]


@pytest.mark.asyncio
async def test_first_delivery_can_use_full_native_vote_and_still_close(monkeypatch, tmp_path):
    budget = miulife.RoleBudget(45, 15)
    sent = []

    async def execute(actor, action, key):
        if action.name == "say":
            sent.append(action.arguments["text"])
            assert all(budget.take("user") for _ in range(3))
        return Observation("ok", terminal=action.name == "done")

    sim, model = harness(monkeypatch, tmp_path, [], execute)
    sim.user_role = object()
    (tmp_path / miulife.RUN).mkdir()
    (tmp_path / miulife.RUN / "meta.json").write_text('{"user_turns":0}', encoding="utf-8")
    model.workspace_actions = True
    model.cap = budget.solve_limit
    model.calls.extend(["used"] * 22)
    actions = iter([("wait", {"minutes": 1}), ("say", {"text": "结果"}), ("done", {"summary": "已告知"})])

    async def turn(system, api, cid, prompt, key):
        name, args = next(actions)
        if name == "say":
            assert "Closing turn" in prompt and "say" in prompt.split("Closing turn")[1].splitlines()[0]
        if name == "done":
            assert "Closing turn" in prompt and "say" not in prompt.split("Closing turn")[1].splitlines()[0]
        model.calls.extend([key] * (1 if name == "wait" else 2))
        assert len(model.calls) <= model.cap
        return {"verified": True, "receipt": {"task_id": key}, "task": {"error": None},
                "reply": {"status": "succeeded", "text": json.dumps({"name": name, "arguments": args})}}

    monkeypatch.setattr(miulife, "product_turn", turn)
    result = await miulife.solve(sim, tmp_path, 1, 45, agent_only=True, role_budget=budget)
    assert sent == ["结果"] and result["completed"]
    assert result["model_calls_by_role"] == {"agent": 27, "user": 3, "judge": 0}


@pytest.mark.asyncio
async def test_eighth_decision_repeated_format_error_can_reach_reserved_turn(monkeypatch, tmp_path):
    native_actions = []

    async def execute(actor, action, key):
        native_actions.append(action)
        return Observation("Time advanced.")

    choices = [json.dumps({"name": "wait", "arguments": {"minutes": i}}) for i in range(1, 6)]
    choices.extend(["I will help.", "I will help.", "I will help."])
    choices.append('{"name":"say","arguments":{"text":"What is your budget?"}}')
    sim, model = harness(monkeypatch, tmp_path, choices, execute)
    receipt = await miulife.solve(sim, tmp_path, 1, 10, agent_only=True)
    assert receipt["actions"][5:] == ["format_error", "format_error", "format_error", "say"]
    assert model.calls[8] == "decision-8" and len(native_actions) == 5
    assert receipt["status"] == "incomplete" and receipt["stop_reason"] == "awaiting_simulator"
    assert not receipt["completed"]


@pytest.mark.asyncio
async def test_local_format_recovery_exhaustion_leaves_final_receipt(monkeypatch, tmp_path):
    async def skip(*args):
        pytest.fail("an invalid reply reached the simulator")

    sim, _ = harness(monkeypatch, tmp_path, ["invalid"] * 4, skip)
    receipt = await miulife.solve(sim, tmp_path, 1, 10, agent_only=True)
    progress = json.loads((tmp_path / "progress.json").read_text(encoding="utf-8"))
    assert receipt["model_calls"] == 4 and receipt["stop_reason"] == "format_recovery_exhausted"
    assert progress["status"] == "incomplete" and not progress["completed"]
    assert progress["diagnostic"]["consecutive_rejections"] == 4 and progress["official_score"] is None


@pytest.mark.asyncio
async def test_subprocess_exit_records_uncertain_dispatch_without_replay(monkeypatch, tmp_path):
    native_actions = []
    upstream = object.__new__(miulife.Simulator)
    upstream.command, upstream.root, upstream.out, upstream.formal = ["node"], tmp_path, tmp_path, False

    def process(argv, **kwargs):
        native_actions.append(argv[1])
        return subprocess.CompletedProcess(argv, 2, stdout=b"private stdout", stderr=b"private stderr")

    monkeypatch.setattr(miulife.subprocess, "run", process)
    sim, _ = harness(monkeypatch, tmp_path, ['{"name":"mem_write","arguments":'
                                           '{"file":"notes.md","mode":"append","content":"fixture"}}'],
                     upstream.execute)
    receipt = await miulife.solve(sim, tmp_path, 1, 10, agent_only=True)
    assert native_actions == ["mem-write"]
    assert receipt["stop_reason"] == "simulator_dispatch_unconfirmed" and not receipt["completed"]
    text = (tmp_path / "progress.json").read_text(encoding="utf-8")
    diagnostic = json.loads(text)["diagnostic"]
    assert (diagnostic["operation"], diagnostic["category"], diagnostic["returncode"]) == (
        "mem-write", "nonzero_exit", 2)
    assert "private stdout" not in text and "private stderr" not in text


@pytest.mark.asyncio
async def test_invalid_arguments_stop_before_a_native_process():
    simulator = object.__new__(miulife.Simulator)
    with pytest.raises(miulife.InvalidSimulatorAction):
        await simulator.execute(None, Action("mem_write", {"file": "../../untrusted"}), "unused")
