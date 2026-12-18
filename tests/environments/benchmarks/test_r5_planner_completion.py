"""Offline checks for R5 evidence completion and closing boundaries."""

from contextlib import asynccontextmanager
import json
from types import SimpleNamespace

import pytest

from environments.benchmarks.harness_product import appworld_actions, miulife
from environments.benchmarks.harness_product.probes import appworld_actions as native
from harness.action_planner import Action, ClosingBudget, GoalLedger, Observation, Page, Step, decision_prompt, decode_action


def test_goal_evidence_needs_its_own_proof_and_complete_contiguous_scan():
    ledger = GoalLedger()
    ledger.declare({"goals": [
        {"id": "sources", "label": "Read all sources", "proof": "scan"},
        {"id": "save", "label": "Save the result", "proof": "write"},
    ]})
    history = (
        Step(Action("list", {"page_index": 2}, "sources"), Observation("", page=Page(2, 5, None))),
        Step(Action("lookup", {}, "save"), Observation("", read_verified=True)),
        Step(Action("verified_elsewhere", {}), Observation("", verified_write=True)),
    )
    assert [goal["evidence"] for goal in ledger.snapshot(history)] == ["pending", "pending"]
    history += (
        Step(Action("list", {"page_index": 0, "page_count": 2}, "sources"),
             Observation("", page=Page(1, 5, 2, first_index=0))),
        Step(Action("verified", {}, "save"), Observation("", verified_write=True)),
    )
    assert not ledger.pending(history)
    continuation = (
        Step(Action("list", {"page_index": 0}, "sources"), Observation("", page=Page(0, 5, 1))),
        Step(Action("list", {"page_index": 1}), Observation("", page=Page(1, 5, None))),
    )
    assert ledger.snapshot(continuation)[0]["evidence"] == "observed"
    different_query = continuation[:1] + (
        Step(Action("list", {"page_index": 1, "query": "different"}), Observation("", page=Page(1, 5, None))),
    )
    assert ledger.snapshot(different_query)[0]["evidence"] == "pending"
    with pytest.raises(ValueError):
        ledger.declare({"goals": []})


def test_format_recovery_is_strict_and_long_tool_description_stays_bounded():
    result = decode_action('```json\n{"name":"read","arguments":{},"goal":"g"}\n```', planned=True)
    assert result == Action("read", {}, "g")
    for reply in ('prose {"name":"read","arguments":{}}', '{"name":"read","name":"write","arguments":{}}'):
        with pytest.raises(ValueError):
            decode_action(reply, planned=True)
    goal = "Goal " + "a" * 2600
    history = (Step(Action("describe", {}), Observation("z" * 9500)),)
    prompt = decision_prompt(goal, history, ledger=GoalLedger(), calls_left=7)
    assert prompt.startswith(goal)
    assert len(prompt) <= 8000 and "观察已缩略" in prompt and "Remaining model calls: 7" in prompt


def test_budget_reservation_is_enforced_at_adapter_and_restored():
    budget = ClosingBudget(8, 10)
    adapter = SimpleNamespace(cap=8)
    assert not budget.closing(5, 2) and budget.closing(6, 3)
    with budget.permit(adapter, False):
        assert adapter.cap == 6
    with budget.permit(adapter, True):
        assert adapter.cap == 8
    assert adapter.cap == 8


def test_batched_appworld_pages_only_credit_data_that_fit(monkeypatch):
    def fixture(world, name, params, args, sessions, contents):
        index = args.get("page_index", 0)
        return {"items": [str(index) * 1200 if index < 2 else "oversize" * 700], "page_index": index,
                "page_limit": 1, "next_page_to_check": index + 1}

    monkeypatch.setattr(native, "apply_action", fixture)
    parameters = [{"name": "page_index"}, {"name": "page_limit"}]
    result = native.dispatch(None, "spotify.show_song_library", parameters, {"page_count": 4}, {}, {}, {})
    assert result["first_page_index"] == 0 and result["page_index"] == 1 and result["next_page_to_check"] == 2
    wire = native.observation(result, read_verified=True)
    assert wire["page"] == {"index": 1, "size": 1, "next_index": 2, "first_index": 0}
    with pytest.raises(ValueError):
        native.dispatch(None, "file_system.create_file", parameters, {"page_count": 2}, {}, {}, {})


def _mock_product(monkeypatch, module, replies, model):
    replies = iter(replies)

    @asynccontextmanager
    async def session(*args):
        yield None, None, ()

    @asynccontextmanager
    async def provider(*args):
        yield model

    async def conversation(api):
        return "fixture"

    async def turn(system, api, cid, text, key):
        response = next(replies)
        model.calls.append(key)
        return {"verified": True, "receipt": {"task_id": key},
                "reply": {"text": response, "status": "succeeded"},
                "task": {"model_measurements": [], "error": None}}

    monkeypatch.setattr(module, "product_session", session)
    monkeypatch.setattr(module, "new_conversation", conversation)
    monkeypatch.setattr(module, "product_turn", turn)
    monkeypatch.setattr(module, "formal_model" if module is appworld_actions else "model_for", provider)


@pytest.mark.asyncio
async def test_appworld_finish_cannot_submit_an_open_write_goal(tmp_path, monkeypatch):
    calls = []

    @asynccontextmanager
    async def bridge(*args, **kwargs):
        async def exchange(action=None):
            if action is None:
                return {"goal": "Copy a file", "apps": ["file_system"], "version": "fixture"}
            calls.append(action)
            return {"stopped": True}
        yield exchange

    monkeypatch.setattr(appworld_actions, "check", lambda *args: None)
    monkeypatch.setattr(appworld_actions, "tools", lambda *args: {})
    monkeypatch.setattr(appworld_actions, "bridge", bridge)
    _mock_product(monkeypatch, appworld_actions, [
        '{"name":"plan","arguments":{"goals":[{"id":"copy","label":"Copy file","proof":"write"}]}}',
        '{"name":"finish","arguments":{"answer":""}}',
    ], SimpleNamespace(cap=6, calls=[]))
    output = tmp_path / "run"
    await appworld_actions.solve(tmp_path, output, "dev", "synthetic", 6)
    run = json.loads((output / "run.json").read_bytes())
    assert run["status"] == "incomplete" and run["stop_reason"] == "goals_pending"
    assert calls == [{"name": "stop", "arguments": {}}]


@pytest.mark.asyncio
async def test_miu_waiting_for_a_simulated_user_is_incomplete_without_a_commit(tmp_path, monkeypatch):
    sim = SimpleNamespace(formal=False, out=tmp_path, call=lambda op, *args: (
        "Plan a purchase\n# 可用的 app 工具\n  - shop.search（query）" if op == "brief" else ""))
    _mock_product(monkeypatch, miulife, [
        "invalid model preface",
        '{"name":"say","arguments":{"text":"Please confirm the budget."}}',
    ], SimpleNamespace(cap=6, calls=[]))
    result = await miulife.solve(sim, tmp_path, 1, 6, agent_only=True)
    assert result["status"] == "incomplete" and result["stop_reason"] == "awaiting_simulator"
    assert not result["completed"] and result["official_score"] is None
    assert result["actions"] == ["format_error", "say"]
    assert json.loads((tmp_path / "question.json").read_bytes())["text"] == "Please confirm the budget."
    assert json.loads((tmp_path / "progress.json").read_bytes())["completed"] is False


@pytest.mark.asyncio
async def test_miu_long_live_observation_still_allows_next_decision(tmp_path, monkeypatch):
    async def execute(actor, action, key):
        assert action.name == "shop.search"
        return Observation("large catalog " * 1000, read_verified=True)

    sim = SimpleNamespace(formal=False, out=tmp_path, execute=execute, call=lambda op, *args: (
        "Plan a purchase\n# 可用的 app 工具\n  - shop.search（query）" if op == "brief" else ""))
    model = SimpleNamespace(cap=8, calls=[])
    _mock_product(monkeypatch, miulife, [
        '{"name":"shop.search","arguments":{"query":"catalog"}}',
        '{"name":"say","arguments":{"text":"Please confirm the budget."}}',
    ], model)
    product_turn = miulife.product_turn

    async def bounded(system, api, cid, prompt, key):
        assert len(prompt) <= 8000
        if model.calls:
            assert "观察已缩略" in prompt
        return await product_turn(system, api, cid, prompt, key)

    monkeypatch.setattr(miulife, "product_turn", bounded)
    result = await miulife.solve(sim, tmp_path, 1, 8, agent_only=True)
    assert result["status"] == "incomplete" and result["stop_reason"] == "awaiting_simulator"
    assert result["actions"] == ["shop.search", "say"]
