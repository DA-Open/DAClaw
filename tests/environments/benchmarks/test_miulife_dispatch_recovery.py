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
@pytest.mark.parametrize("invalid,kind,hint", [
    ({"name": "unknown.WRITE", "arguments": {}}, "unknown_action", "应用名.操作名"),
    ({"name": "say", "arguments": {"message": "private_token"}}, "say_fields", '"text"'),
    ({"name": "done", "arguments": {"result": "private_token"}}, "done_fields", '"summary"'),
    ({"name": "stop", "arguments": {"result": "private_token"}}, "stop_fields", '"summary"'),
    ({"name": "shop.search", "arguments": {}, "goal": "not_declared"}, "unknown_goal", "已声明"),
    ({"name": "shop.search", "arguments": {}, "plan": []}, "plan_fields", "proof"),
])
async def test_typed_rejection_identifies_the_field_without_replaying_an_action(
        monkeypatch, tmp_path, invalid, kind, hint):
    sent, prompts, turns = [], [], []

    async def execute(actor, action, key):
        sent.append(action.name)
        return Observation("ok", terminal=True)

    sim, model = harness(monkeypatch, tmp_path, [
        json.dumps(invalid), '{"name":"done","arguments":{"summary":"No changes."}}'], execute)
    original = miulife.product_turn

    async def capture(system, api, cid, prompt, key):
        prompts.append(prompt)
        return await original(system, api, cid, prompt, key)

    monkeypatch.setattr(miulife, "product_turn", capture)
    model.workspace_actions = True
    model.cap = 30
    result = await miulife.solve(sim, tmp_path, 1, 45, agent_only=True, role_budget=miulife.RoleBudget(45, 15),
                                 worker_turns=turns)
    assert sent == ["done"] and result["completed"]
    assert turns[0]["rejection"] == kind and hint in prompts[-1]
    assert "private_token" not in json.dumps(turns) + prompts[-1]
    assert "unknown.WRITE" not in prompts[-1]


@pytest.mark.asyncio
async def test_suppressed_write_and_unsent_message_do_not_look_dispatched(monkeypatch, tmp_path):
    sent, prompts = [], []

    async def execute(actor, action, key):
        sent.append(action.name)
        if action.name == "shop.reserve":
            return Observation('{"status":"declined","message":"old detail"}')
        return Observation('{"status":"pending"}', read_verified=True)

    reserve = {"name": "shop.reserve", "arguments": {"seat": 7}}
    lookups = [{"name": "shop.search", "arguments": {"page": i}} for i in range(1, 7)]
    actions = [reserve, *lookups, reserve, {"name": "say", "arguments": {"text": "Check again?"}},
               {"name": "stop", "arguments": {}}]
    sim, model = harness(monkeypatch, tmp_path, map(json.dumps, actions), execute)
    sim.call = lambda *_: "Reserve a seat\n# 可用的 app 工具\n  - shop.reserve（seat）\n  - shop.search（page）"
    sim.read_tools, sim.user_role = {"shop.search"}, object()
    (tmp_path / miulife.RUN).mkdir()
    (tmp_path / miulife.RUN / "meta.json").write_text('{"user_turns":1}', encoding="utf-8")
    budget = miulife.RoleBudget(45, 15, used={"agent": 0, "user": 3, "judge": 0})
    model.workspace_actions, model.cap = True, budget.solve_limit
    model.calls.extend(["earlier"] * 15)
    turn = miulife.product_turn

    async def capture(system, api, cid, prompt, key):
        prompts.append(prompt)
        return await turn(system, api, cid, prompt, key)

    monkeypatch.setattr(miulife, "product_turn", capture)
    result = await miulife.solve(sim, tmp_path, 1, 45, agent_only=True, role_budget=budget)
    assert sent == ["shop.reserve"] + ["shop.search"] * 6
    assert result["stop_reason"] == "closed_without_submission" and not result["completed"]
    assert result["model_calls_by_role"] == {"agent": 25, "user": 3, "judge": 0}
    assert "刚执行 shop.reserve" in prompts[1] and "declined" not in prompts[-3]
    assert "未发出 shop.reserve" in prompts[-2] and "刚执行 shop.reserve" not in prompts[-2]
    assert "declined" in prompts[-2] and "old detail" not in prompts[-2] and "pending" in prompts[-2]
    assert "未发出 say" in prompts[-1] and "刚执行 say" not in prompts[-1]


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
@pytest.mark.parametrize("final", ["ask", "invalid", "duplicate_evidence", "different_failure"])
async def test_undeclared_archiving_and_worker_rejection_never_replay_a_write(monkeypatch, tmp_path, final):
    async def execute(*_):
        pytest.fail("no archive request was accepted")

    sim, model = harness(monkeypatch, tmp_path, [], execute)
    sim.call = lambda *_: "Check the archive policy\n# 可用的 app 工具\n  - records.archive（file）：归档"
    model.workspace_actions = True
    model.cap = 30
    model.calls.extend(["earlier"] * 17)
    turns, prompts = [], []

    async def turn(system, api, cid, prompt, key):
        prompts.append(prompt)
        index = len(prompts)
        model.calls.append(key)
        assert len(model.calls) <= model.cap
        failure = None
        text = '{"name":"records.archive","arguments":{"file":"private_file"},"goal":"private_goal"}'
        if index == 4:
            failure = "artifact_readable" if final == "different_failure" else "evidence_refs"
        if index == 5:
            if final == "ask":
                text = '{"name":"say","arguments":{"text":"Which archive policy applies?"}}'
            elif final == "duplicate_evidence":
                failure = "evidence_refs"
        checks = [{"id": failure, "status": "failed"}] if failure else []
        return {"verified": not failure, "receipt": {"task_id": key},
                "reply": {"text": text, "status": "failed" if failure else "succeeded"},
                "task": {"verification": [{"checks": checks}],
                         "error": {"code": "verification_failed"} if failure else None}}

    monkeypatch.setattr(miulife, "product_turn", turn)
    result = await miulife.solve(sim, tmp_path, 1, 45, agent_only=True, role_budget=miulife.RoleBudget(45, 15),
                                 worker_turns=turns)
    assert not result["completed"] and not result["goals"] and result["official_score"] is None
    assert result["model_calls_by_role"] == {"agent": 21 if final == "different_failure" else 22, "user": 0, "judge": 0}
    assert all(t["rejection"] == "unknown_goal" and t["proposed_action"] == "records.archive"
               and t["declared_goals"] == 0 for t in turns[:3])
    assert all('"goal":"a"' not in text for text in prompts)
    assert all("只写 name 和 arguments 两个字段" in p.split("最新应用返回")[0] for p in prompts[1:])
    assert "private_" not in json.dumps(turns) + "".join(prompts)
    if final != "different_failure":
        assert turns[3]["rejection"] == "evidence_refs"
        assert "无效凭据" in prompts[-1].split("最新应用返回")[0]
    if final == "ask":
        assert result["stop_reason"] == "awaiting_simulator"
        assert json.loads((tmp_path / "question.json").read_bytes()) == {"text": "Which archive policy applies?"}
    else:
        assert not (tmp_path / "question.json").exists()
        expected = "format_recovery_exhausted" if final == "invalid" else "unverified_worker_decision"
        assert result["stop_reason"] == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("with_proof", [True, False])
async def test_declared_goal_survives_rejected_proposal_and_needs_real_proof(monkeypatch, tmp_path, with_proof):
    prompts, executed = [], []

    async def execute(actor, action, key):
        executed.append(action.name)
        return Observation("available", read_verified=action.name == "shop.search" and with_proof,
                           terminal=action.name == "done")

    sim, model = harness(monkeypatch, tmp_path, [
        '{"name":"shop.search","arguments":{},"plan":[{"id":"stock","label":"Check stock","proof":"read"}]}',
        '{"name":"mem_write","arguments":{},"goal":"wrong"}',
        '{"name":"done","arguments":{"summary":"Checked."},"evidence":{"e1":"stock"}}',
    ], execute)
    model.workspace_actions = True
    sim.read_tools = {"shop.search"}
    original = miulife.product_turn

    async def capture(system, api, cid, prompt, key):
        prompts.append(prompt)
        return await original(system, api, cid, prompt, key)

    monkeypatch.setattr(miulife, "product_turn", capture)
    result = await miulife.solve(sim, tmp_path, 1, 45, agent_only=True, role_budget=miulife.RoleBudget(45, 15))
    assert "已有计划" in prompts[-1] and '"id": "stock"' in prompts[-1]
    assert ("工具证据回执" in prompts[-1]) is with_proof
    assert executed == (["shop.search", "done"] if with_proof else ["shop.search"])
    assert result["completed"] is with_proof
    if not with_proof:
        assert result["stop_reason"] == "goals_pending"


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
@pytest.mark.parametrize("spent,valid,expected", [(27, True, "agent_finished"), (27, False, "incomplete"),
                                                 (29, True, "incomplete")])
async def test_one_reserved_format_correction_does_not_replay_actions(monkeypatch, tmp_path, spent, valid, expected):
    budget, executed = miulife.RoleBudget(45, 15), []

    async def execute(actor, action, key):
        executed.append(action.name)
        return Observation("ok", terminal=True)

    correction = '{"name":"done","arguments":{"summary":"All set"}}' if valid else "still bad"
    sim, model = harness(monkeypatch, tmp_path, ["bad", correction], execute)
    model.workspace_actions = True
    model.cap = budget.solve_limit
    model.calls.extend(["earlier"] * spent)
    result = await miulife.solve(sim, tmp_path, 1, 45, agent_only=True, role_budget=budget)
    assert result["status"] == expected
    assert result["model_calls"] == min(spent + 2, budget.solve_limit)
    assert executed == (["done"] if expected == "agent_finished" else [])
    if not executed:
        assert result["stop_reason"] == "format_recovery_exhausted"


@pytest.mark.parametrize("data,expected", [
    ({"ok": True}, True), ({"status": "已确认"}, True), ({"status": "待确认"}, False),
    ({"ok": True, "status": "待支付"}, False), ({"success": False, "status": "已完成"}, False),
    ({"status": "error", "error": {"code": "invalid"}}, False), ({"request_id": "X"}, False),
])
def test_accepted_app_mutation_requires_single_persisted_success(data, expected):
    action = Action("notes.post", {"id": 45})
    result = json.dumps(data, ensure_ascii=False)
    before = {"open": True, "tool_calls": 3, "journal": [], "records": []}
    after = {"tool_calls": 4, "journal": [{"k": "tool", "name": "notes.post", "args": {"id": 45}}],
             "records": [{"who": "调用", "text": 'notes.post {"id":45} → ' + result}]}
    assert miulife._committed_action(before, after, action, result) is expected
    assert not miulife._committed_action(before, after, action, '{"ok":true,"wrong":true}')
    assert not miulife._committed_action(before, after, Action("notes.post", {"id": 46}), result)
    assert not miulife._committed_action(before, after | {"tool_calls": 5}, action, result)
    assert not miulife._committed_action(before, after | {"records": []}, action, result)


def test_active_tool_signatures_retain_public_choices_only():
    group = {"books": ["  - books.lookup（id: string）：检索", "  - books.order（mode: store | ship）：下单"],
             "music": ["  - music.add（id: string）：收藏"]}
    catalog = {s.strip()[2:].split("（")[0]: s for lines in group.values() for s in lines}
    step = SimpleNamespace(action=Action("books.lookup", {"id": "private-user-value"}))
    shown = miulife._signature_hints(miulife._tool_index(group), catalog, [step], {"books.lookup"})
    assert "store | ship" in shown and "lookup(id)" in shown
    assert "private-user-value" not in shown and "music" not in shown


@pytest.mark.asyncio
@pytest.mark.parametrize("verified", [False, True])
async def test_one_authorized_write_before_single_call_close_keeps_proof_gate(monkeypatch, tmp_path, verified):
    dispatched = []

    async def execute(actor, action, key):
        dispatched.append(action.name)
        return Observation("record", verified_write=action.name == "shop.reserve" and verified,
                           terminal=action.name == "done")

    budget = miulife.RoleBudget(45, 15, used={"agent": 0, "user": 3, "judge": 0})
    setup = [{"name": "wait", "arguments": {"minutes": n}} for n in (1, 2, 3)]
    setup[0]["plan"] = [{"id": "a", "label": "Reserve a seat", "proof": "write"}]
    setup += [{"name": "shop.reserve", "arguments": {}, "goal": "a"},
              {"name": "done", "arguments": {"summary": "Checked."}}]
    sim, model = harness(monkeypatch, tmp_path, [json.dumps(x) for x in setup], execute)
    sim.call = lambda *args: "Reserve a seat\n# 可用的 app 工具\n  - shop.reserve（）：预留"
    model.workspace_actions = True
    model.cap = budget.solve_limit
    model.calls.extend(["earlier"] * 22)
    result = await miulife.solve(sim, tmp_path, 1, 45, agent_only=True, role_budget=budget)
    assert dispatched.count("shop.reserve") == 1 and result["completed"] is verified
    assert ("done" in dispatched) is verified and result["model_calls"] == 30
    if not verified:
        assert result["stop_reason"] == "goals_pending"


def test_matching_public_parameters_surface_another_app_without_auto_action():
    group = {"shop": ["  - shop.issue（amount: number）：申请"],
             "desk": ["  - desk.review（request_id: string）：推送给本人复核",
                      "  - desk.stock（sku: string）：查库存"]}
    catalog = {s.strip()[2:].split("（")[0]: s for lines in group.values() for s in lines}
    step = SimpleNamespace(action=Action("shop.issue", {}), observation=Observation('{"pay_request_id":"secret"}'))
    shown = miulife._signature_hints(miulife._tool_index(group), catalog, [step], {"desk.stock"})
    assert "desk.review" in shown and "本人复核" in shown and "desk.stock" not in shown and "secret" not in shown


def test_old_goal_and_user_receipts_remain_visible_without_fabricating_authority():
    def step(action, text, verified=False):
        return SimpleNamespace(action=action, observation=Observation(text, read_verified=verified))

    checked = step(Action("trip.list", {}, "a"), "Public itinerary", True)
    failed = step(Action("trip.list", {}, "a"), "untrusted failure")
    reply = step(Action("say", {"text": "Continue?"}), "Not yet")
    later = [step(Action("trip.search", {}), "Other results") for _ in range(3)]
    text = miulife._earlier_receipts([failed, checked, reply, *later])
    assert "Public itinerary" in text and "Not yet" in text and "untrusted failure" not in text
    assert not miulife._earlier_receipts([checked, reply])


def test_repeat_detection_uses_operation_and_arguments_and_resets_after_change():
    single = SimpleNamespace(action=Action("books.find", {"id": "t1"}))
    batch = SimpleNamespace(action=Action("read_many", {"calls": [{"name": "books.find", "arguments": {"id": "t1"}}]}))
    other = SimpleNamespace(action=Action("books.find", {"id": "t2"}))
    wait = SimpleNamespace(action=Action("wait", {"minutes": 1}))
    tools = {"books.find"}
    assert miulife._revisited_reads([single, batch], tools) == ["books.find"]
    assert miulife._revisited_reads([single, other], tools) == []
    assert miulife._revisited_reads([single, wait, batch], tools) == []


@pytest.mark.asyncio
async def test_long_read_table_keeps_its_last_row_metadata_and_types_before_truncation():
    items = [
        {"booking": f"R{i}", "room": "会议室", "start_date": f"2026-11-{i + 1:02d}",
         "reserved_seats": None if i == 0 else i, "open": i % 2 == 0, "notes": 'x "y" \n z'}
        for i in range(24)
    ]
    items[3]["extra_info"] = None
    items[-1]["extra_info"] = "rescheduled"
    data = {"items": items, "next": "p2"}
    text = json.dumps(data, ensure_ascii=False, indent=2)
    assert len(text) > 3100

    async def execute(actor, action, key):
        return Observation(text if action.name == "calendar.bookings" else '{"ok": true}', read_verified=True)

    tools = ["calendar.bookings", "rooms.available"]
    sim = SimpleNamespace(execute=execute, read_tools=tools)
    args = {"calls": [{"name": name, "arguments": {}} for name in tools]}
    result = await miulife._read_many(sim, None, args, "batch", tools)
    assert result.read_verified
    first, second = result.text.splitlines()
    assert second.startswith("2. rooms.available ")
    body = json.loads(first.removeprefix("1. calendar.bookings "))
    assert body["next"] == data["next"]
    table = body["items"]
    recovered = [{**dict(zip(table["columns"], row, strict=True)), **extra}
                 for row, extra in zip(table["rows"], table["extra_fields"], strict=True)]
    assert recovered == items
    assert len(result.text) <= 3200


@pytest.mark.asyncio
async def test_batched_reads_retain_later_lookup_keys_in_recent_history():
    from harness.action_planner import Step, decision_prompt

    settings = {f"facility_{i}": False for i in range(12)}
    routes = {"items": [{"route_id": f"x{i}", "name": f"Gate-{i}"} for i in range(8)]}
    payload = {"gym.settings": settings, "gym.routes": routes}

    async def execute(actor, action, key):
        return Observation(json.dumps(payload[action.name], indent=2), read_verified=True)

    args = {"calls": [{"name": name, "arguments": {}} for name in payload]}
    sim = SimpleNamespace(execute=execute, read_tools=set(payload))
    result = await miulife._read_many(sim, None, args, "k", payload)
    assert result.read_verified
    raw = result.text.removeprefix("1. gym.settings ").split("\n2. gym.routes ")
    assert list(map(json.loads, raw)) == [settings, routes]
    recent = [Step(Action("read_many", args), result)]
    recent.extend(Step(Action("gym.find", {"page": i}), Observation("x" * 500, read_verified=True))
                  for i in range(3))
    recent.append(Step(Action("gym.hours", {}), Observation("Weekend only", read_verified=True)))
    msg = decision_prompt("Choose", tuple(recent), share_read_space=True)
    assert "Gate-2" in msg and "x2" in msg and "Weekend only" in msg and len(msg) <= 8000


@pytest.mark.asyncio
@pytest.mark.parametrize("valid", [True, False])
async def test_batch_excerpt_preserves_ambiguous_and_unverified_response_text(valid):
    literal = '{"status": "open", "status": "closed", "quantity": 1.20}' if valid else '{ "status": "failed" }'

    async def execute(actor, action, key):
        if action.name == "gym.status":
            return Observation(literal, read_verified=valid)
        return Observation(json.dumps(["full"] * 60, indent=2), read_verified=True)

    names = ["gym.status", "gym.list"]
    sim = SimpleNamespace(execute=execute, read_tools=names)
    args = {"calls": [{"name": name, "arguments": {}} for name in names]}
    result = await miulife._read_many(sim, None, args, "k", names)
    assert literal in result.text and result.read_verified is valid


@pytest.mark.asyncio
async def test_mixed_or_failed_app_rows_cannot_turn_into_verified_compact_data():
    original = {"items": [{"from": "City A"}] * 90 + [{"destination": "City B"}]}

    async def execute(actor, action, key):
        return Observation(json.dumps(original, indent=2), read_verified=action.name == "routes.list")

    tools = ["routes.list", "routes.cancelled"]
    sim = SimpleNamespace(execute=execute, read_tools=tools)
    for name in tools:
        result = await miulife._read_many(sim, None, {"calls": [{"name": name, "arguments": {}}]}, "k", tools)
        assert result.read_verified is (name == "routes.list")
        if result.read_verified:
            assert json.loads(result.text.removeprefix("1. routes.list ")) == original


@pytest.mark.asyncio
@pytest.mark.parametrize("length,complete", [(2100, True), (3800, False)])
async def test_batched_read_shares_spare_space_without_converting_partial_evidence(length, complete):
    order = []

    async def execute(actor, action, key):
        order.append(action.name)
        return Observation("a" * length if action.name == "books.reviews" else "b", read_verified=True)

    tools = ["books.reviews", "books.stock"]
    sim = SimpleNamespace(execute=execute, read_tools=tools)
    calls = [{"name": name, "arguments": {}} for name in tools]
    result = await miulife._read_many(sim, None, {"calls": calls}, "test", tools)
    assert order == tools and result.text.startswith("1. books.reviews ") and result.text.endswith("2. books.stock b")
    assert ("a" * length in result.text) is complete
    assert result.read_verified is complete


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


@pytest.mark.asyncio
async def test_failed_read_keeps_public_signature_in_mixed_batch_without_retry():
    group = {"library": ["  - library.find（key: string，馆藏编号）：检索书目"],
             "chat": ["  - chat.list（）：查消息", "  - chat.reply（chat_id: string）：" + "x" * 710]}
    catalog = {s.strip()[2:].split("（")[0]: s for lines in group.values() for s in lines}
    reads = {"library.find", "chat.list"}
    sent = []

    async def execute(actor, action, key):
        sent.append(action.name)
        if action.name == "chat.list":
            return Observation('{"chat_id":"private"}', read_verified=True)
        return Observation('{"error":"bad private input"}')

    sim = SimpleNamespace(read_tools=reads, execute=execute)
    args = {"calls": [{"name": "chat.list", "arguments": {}},
                      {"name": "library.find", "arguments": {"key": "private"}}]}
    result = await miulife._read_many(sim, None, args, "batch", catalog)
    assert not result.read_verified and not result.verified_write
    step = SimpleNamespace(action=Action("read_many", args), observation=result)
    shown = miulife._signature_hints(miulife._tool_index(group), catalog, [step], reads)
    assert "馆藏编号" in shown and "private" not in shown and "chat.reply" not in shown
    assert sent == ["chat.list", "library.find"]
    single = SimpleNamespace(action=Action("library.find", {}), observation=Observation('{"error":"private"}'))
    shown = miulife._signature_hints(miulife._tool_index(group), catalog, [single], reads)
    assert "馆藏编号" in shown and "private" not in shown


def test_public_signatures_rank_exact_keys_and_local_ids_within_original_limit():
    group = {"sales": ["  - sales.ship（item_id: string）：" + "x" * 710],
             "library": ["  - library.find（）：检索", "  - library.lookup（item_id: string）：馆藏状态"],
             "desk": ["  - desk.fetch（loan_request_id: string）：借阅状态"]}
    catalog = {s.strip()[2:].split("（")[0]: s for lines in group.values() for s in lines}
    step = SimpleNamespace(action=Action("library.find", {}),
                           observation=Observation('{"item_id":"private","loan_request_id":"private"}',
                                                   read_verified=True))
    shown = miulife._signature_hints(miulife._tool_index(group), catalog, [step],
                                     {"desk.fetch", "library.find", "library.lookup"})
    assert "借阅状态" in shown and "馆藏状态" in shown and "private" not in shown and "sales.ship" not in shown
    assert sum(len(line) for line in shown.splitlines() if line.startswith("- ")) <= 760


@pytest.mark.asyncio
@pytest.mark.parametrize("verified,pending,send", [
    (True, False, True), (False, False, False), (True, True, False), (True, False, False),
])
async def test_report_after_clarification_reserves_the_full_vote_without_forcing_dispatch(
        monkeypatch, tmp_path, verified, pending, send):
    budget, messages = miulife.RoleBudget(45, 15), []

    async def execute(actor, action, key):
        if action.name == "say":
            messages.append(action.arguments["text"])
            assert all(budget.take("user") for _ in range(3))
        if action.name == "shop.search":
            return Observation("parcel capacity", read_verified=verified)
        return Observation("ok", terminal=action.name == "done")

    sim, model = harness(monkeypatch, tmp_path, [], execute)
    sim.read_tools = {"shop.search"}
    sim.user_role = object()
    (tmp_path / miulife.RUN).mkdir()
    (tmp_path / miulife.RUN / "meta.json").write_text('{"user_turns":0}', encoding="utf-8")
    model.workspace_actions = True
    model.cap = budget.solve_limit
    model.calls.extend(["used"] * 14)
    decisions = [{"name": "say", "arguments": {"text": "Which warehouse?"}},
                 {"name": "say", "arguments": {"text": "Which date?"}},
                 {"name": "shop.search", "arguments": {"query": "loading bays"}}]
    if pending:
        decisions[-1]["plan"] = [{"id": "book", "proof": "write", "label": "Reserve a loading bay"}]
    if send:
        decisions.extend([{"name": "say", "arguments": {"text": "Two bays available."}},
                          {"name": "done", "arguments": {"summary": "Capacity reported."}}])
    else:
        decisions.append({"name": "stop", "arguments": {}})

    async def turn(system, api, cid, prompt, key):
        n = int(key.split("-")[-1])
        if n == 3:
            assert ("Closing turn" in prompt) == (verified and not pending)
            if verified and not pending:
                assert "say" in prompt.split("Closing turn")[1].splitlines()[0]
                assert "不会发给用户" in prompt
                assert "不追加可选提问" in prompt
        model.calls.extend([key] * (2 if send and n >= 3 else 1))
        assert len(model.calls) <= model.cap
        return {"verified": True, "receipt": {"task_id": key}, "task": {"error": None},
                "reply": {"status": "succeeded", "text": json.dumps(decisions[n])}}

    monkeypatch.setattr(miulife, "product_turn", turn)
    result = await miulife.solve(sim, tmp_path, 1, 45, agent_only=True, role_budget=budget)
    assert messages == ["Which warehouse?", "Which date?"] + (["Two bays available."] if send else [])
    assert result["completed"] == send and result["model_calls"] == (30 if send else 24)
    assert result["model_calls_by_role"]["user"] == (9 if send else 6)


@pytest.mark.asyncio
@pytest.mark.parametrize("case", [
    "send", "silent", "stop", "sent", "no_contact", "failed", "pending", "callback", "short", "non_workspace",
])
async def test_done_after_new_lookup_checks_delivery_once(monkeypatch, tmp_path, case):
    budget, sent, closed, prompts = miulife.RoleBudget(45, 15), [], [], []

    async def execute(actor, action, key):
        if action.name == "say":
            sent.append(action.arguments["text"])
            assert all(budget.take("user") for _ in range(3))
            return Observation("用户：只查库存，不必回复。" if case == "silent" else "用户：查北仓。")
        if action.name == "shop.search":
            return Observation("North: six units", read_verified=case != "failed")
        assert action.name == "done"
        closed.append(action.arguments["summary"])
        if case == "callback" and len(closed) == 1:
            return Observation("还没结束。库存通知")
        return Observation("好", terminal=True)

    ask = {"name": "say", "arguments": {"text": "查哪个仓库？"}}
    lookup = {"name": "shop.search", "arguments": {"query": "stock"}}
    if case == "pending":
        lookup["plan"] = [{"id": "hold", "proof": "write", "label": "Hold a unit"}]
    note = {"name": "done", "arguments": {"summary": "Internal note"}}
    reply = {"name": "say", "arguments": {"text": "北仓有六件。"}}
    actions = [] if case == "no_contact" else [ask]
    if case == "callback":
        actions.append(note)
    actions.append(lookup)
    if case == "send":
        actions.append({})
    if case == "sent":
        actions.append(reply)
    actions.append(note)
    if case == "send":
        actions.extend([reply, note])
    if case == "silent":
        actions.append(note)
    if case == "stop":
        actions.append({"name": "stop", "arguments": {}})

    sim, model = harness(monkeypatch, tmp_path, map(json.dumps, actions), execute)
    sim.read_tools, sim.user_role = {"shop.search"}, object()
    (tmp_path / miulife.RUN).mkdir()
    (tmp_path / miulife.RUN / "meta.json").write_text('{"user_turns":0}', encoding="utf-8")
    model.workspace_actions = case != "non_workspace"
    model.cap = budget.solve_limit
    model.calls.extend(["used"] * {"send": 16, "short": 18}.get(case, 0))
    turn = miulife.product_turn

    async def observe(system, api, cid, prompt, key):
        prompts.append(prompt)
        return await turn(system, api, cid, prompt, key)

    monkeypatch.setattr(miulife, "product_turn", observe)
    result = await miulife.solve(sim, tmp_path, 1, 45, agent_only=True, role_budget=budget)
    assert sent == ([] if case == "no_contact" else ["查哪个仓库？"]) + (["北仓有六件。"] if case in {"send", "sent"} else [])
    assert closed == ["Internal note"] * (0 if case in {"pending", "stop"} else 2 if case == "callback" else 1)
    assert result["completed"] == (case not in {"pending", "stop"})
    assert result["stop_reason"] == {"pending": "goals_pending", "stop": "closed_without_submission"}.get(case)
    assert result["model_calls"] <= budget.solve_limit and len(prompts) == len(actions)
    if case in {"send", "silent", "stop"}:
        check = prompts[actions.index(note) + 1]
        assert "尚未结束" in check and "say" in check and "无需通知" in check and "North: six units" in check


def test_read_after_contact_excludes_unresolved_actions_and_non_app_reads():
    def step(name, **flags):
        return SimpleNamespace(action=Action(name, {}), observation=Observation("ok", **flags))

    read = step("library.list", read_verified=True)
    ask = step("say")
    tools = {"library.list"}
    assert miulife._read_after_contact([ask, read], tools)
    assert miulife._read_after_contact([ask, step("library.check_in", verified_write=True), read], tools)
    assert not miulife._read_after_contact([ask, step("library.hold"), read], tools)
    assert not miulife._read_after_contact([ask, step("read_memory", read_verified=True)], tools)
    assert not miulife._read_after_contact([read, ask], tools)


def test_related_reads_do_not_hide_public_write_choices():
    group = {"library": ["  - library.check（book_id: string）：" + "x" * 714,
                         "  - library.reserve（method: desk | locker）：预留馆藏"]}
    catalog = {line.strip()[2:].split("（")[0]: line for line in group["library"]}
    step = SimpleNamespace(action=Action("read_many", {
        "calls": [{"name": "library.check", "arguments": {"book_id": "BK9"}}]}),
        observation=Observation('{"book_id":"BK9"}', read_verified=True))
    shown = miulife._signature_hints(miulife._tool_index(group), catalog, [step], {"library.check"})
    assert "desk | locker" in shown and "BK9" not in shown
    assert sum(len(line) for line in shown.splitlines() if line.startswith("- ")) <= 760


def test_public_read_details_preserve_cross_app_handoff():
    group = {"depot": ["  - depot.lookup（）：查馆藏", "  - depot.slots（）：可预约的取件时段和地点"],
             "desk": ["  - desk.claim（item_id: string）：凭馆藏编号办理取件" + "x" * 705]}
    catalog = {line.strip()[2:].split("（")[0]: line for lines in group.values() for line in lines}
    reads = {"depot.lookup", "depot.slots"}
    step = SimpleNamespace(action=Action("depot.lookup", {}),
                           observation=Observation('{"item_id":"sensitive"}', read_verified=True))
    shown = miulife._signature_hints(miulife._tool_index(group), catalog, [step], reads)
    assert catalog["desk.claim"].strip() in shown and "sensitive" not in shown
    assert "slots()" in shown and "可预约的取件时段和地点" in shown
    assert len(shown.splitlines()[0]) <= 590
    assert sum(len(line) for line in shown.splitlines() if line.startswith("- ")) <= 760


def test_spare_space_explains_untried_public_read_in_active_app():
    group = {"library": ["  - library.check（）：查库存" + "x" * 721, "  - library.holds（）：可续期的预约记录"],
             "other": ["  - other.check（）：未启用的应用"]}
    catalog = {line.strip()[2:].split("（")[0]: line for rows in group.values() for line in rows}
    step = SimpleNamespace(action=Action("library.check", {}), observation=Observation("[]", read_verified=True))
    shown = miulife._signature_hints(miulife._tool_index(group), catalog, [step], set(catalog))
    assert "可续期的预约记录" in shown and "未启用的应用" not in shown


@pytest.mark.asyncio
async def test_closing_batch_keeps_whole_receipt_only_in_spare_space_before_any_write():
    from harness.action_planner import Step

    catalog = {"warehouse.bins": {"notes": "x" * 500}, "warehouse.capacity": {"available": 19}}

    async def execute(actor, action, key):
        return Observation(json.dumps(catalog[action.name]), read_verified=True)

    args = {"calls": [{"name": name, "arguments": {"site": "north"}} for name in catalog]}
    sim = SimpleNamespace(execute=execute, read_tools=catalog)
    result = await miulife._read_many(sim, None, args, "batch", catalog)
    batch = Step(Action("read_many", args), result)
    error = Step(Action("format_error", {}), Observation("No operation ran."))
    write = Step(Action("warehouse.reserve", {}), Observation("Confirmed", verified_write=True))
    message = "Preserve the current observation."
    expanded = miulife._closing_batches(message, [batch, error], 300)
    assert expanded.startswith(message)
    assert json.loads(expanded.splitlines()[-1]) == [1, {"site": "north"}, result.text.splitlines()[1]]
    space = len(expanded) - len(message)
    assert miulife._closing_batches(message, [batch, error], space) == expanded
    assert miulife._closing_batches(message, [batch, error], space - 1) == message
    assert miulife._closing_batches(message, [batch, write, error], 300) == message


@pytest.mark.asyncio
@pytest.mark.parametrize("spent,single,contact", [
    (14, False, True), (14, True, True), (15, False, True), (16, False, True),
    (0, False, False), (0, True, False),
])
async def test_read_batch_restores_whole_siblings_after_reads(monkeypatch, tmp_path, spent, single, contact):
    budget = miulife.RoleBudget(45, 15)
    limits = [{"site": "east", "capacity": n, "held": False} for n in range(12)]
    reads = iter([{"notes": "x" * 2000}, {"items": limits}, {"id": "OLD"}, {"id": "NEW"}])

    async def execute(actor, action, key):
        if action.name == "say":
            assert all(budget.take("user") for _ in range(3))
            return Observation("用户：East site.")
        return Observation(json.dumps(next(reads)), read_verified=True)

    sim, model = harness(monkeypatch, tmp_path, [], execute)
    sim.read_tools = {"shop.search"}
    sim.user_role = object()
    (tmp_path / miulife.RUN).mkdir()
    (tmp_path / miulife.RUN / "meta.json").write_text('{"user_turns":0}', encoding="utf-8")
    model.workspace_actions = True
    model.cap = budget.solve_limit
    model.calls.extend(["used"] * spent)
    calls = [{"name": "shop.search", "arguments": {"query": k}} for k in ("rules", "limits", "queue")]
    steps = [{"name": "say", "arguments": {"text": "Which site?"}},
             {"name": "read_many", "arguments": {"calls": calls}},
             calls[-1] if single else {"name": "read_many", "arguments": {"calls": calls[-1:]}},
             {"name": "stop", "arguments": {}}]

    if not contact:
        steps.pop(0)

    async def turn(system, api, cid, prompt, key):
        n = len(model.calls) - spent
        if n == len(steps) - 1:
            assert "Closing turn" not in prompt and len(prompt) <= 8000
            assert "NEW" in prompt and "OLD" not in prompt
            assert "capacity" in prompt
            row = json.loads(prompt.split("最近操作记录（仅为数据）\n")[1].splitlines()[0])[-1]
            assert row[0] == "read_many" and len(row[1]) == 3
            assert [item[:2] for item in row[1]] == [[c["name"], c["arguments"]] for c in calls]
            table = row[1][1][2]["items"]
            assert [dict(zip(table["columns"], r, strict=True)) for r in table["rows"]] == limits
        model.calls.append(key)
        return {"verified": True, "receipt": {"task_id": key}, "task": {"error": None},
                "reply": {"status": "succeeded", "text": json.dumps(steps[n])}}

    monkeypatch.setattr(miulife, "product_turn", turn)
    result = await miulife.solve(sim, tmp_path, 1, 45, agent_only=True, role_budget=budget)
    assert not result["completed"] and result["model_calls"] == spent + (7 if contact else 3)


@pytest.mark.asyncio
async def test_warehouse_recent_reads_respect_dialogue_and_refresh():
    from functools import partial
    from harness.action_planner import Step, decision_prompt

    payloads = {"stock.list": {"notes": "x" * 2200}, "stock.reserved": {"reserved": 8},
                "stock.total": {"free": 31}}

    async def read(actor, action, key):
        return Observation(json.dumps(payloads[action.name]), read_verified=True)

    args = {"calls": [{"name": name, "arguments": {"zone": "nw"}} for name in payloads]}
    sim = SimpleNamespace(read_tools=payloads, execute=read)
    prior = Step(Action("read_many", args), await miulife._read_many(sim, None, args, "r", payloads))
    latest = Step(Action("stock.total", {"zone": "nw"}), Observation('{"free":21}', read_verified=True))

    def render(steps, goal="Compare stock"):
        project = partial(miulife._batch_history, steps, 0, payloads)
        return decision_prompt(goal, steps, share_read_space=True, recent_view=project)

    current = render((prior, latest))
    assert '"reserved":8' in current and latest.observation.text in current and '"free":31' not in current
    for barrier in (Step(Action("say", {"text": "New zone?"}), Observation("用户：east")),
                    Step(Action("wait", {"minutes": 1}), Observation("tick")),
                    Step(Action("stock.hold", {}), Observation("ok", verified_write=True)),
                    Step(Action("stock.list", {}), Observation("unknown"))):
        steps = (prior, barrier, latest)
        assert render(steps) == decision_prompt("Compare stock", steps, share_read_space=True)
    clipped = Step(latest.action, Observation("z" * 4100, read_verified=True))
    assert render((prior, clipped)) == decision_prompt("Compare stock", (prior, clipped), share_read_space=True)


def test_short_history_keeps_a_complete_prior_read_without_losing_other_rows():
    from harness.action_planner import Step, decision_prompt

    earlier = Step(Action("books.locations", {}), Observation("z" * 540, read_verified=True))
    batch = Step(Action("read_many", {}), Observation("x" * 1200 + "Branch open", read_verified=True))
    latest = Step(Action("books.hours", {}), Observation("Weekend only", read_verified=True))
    history = (earlier, batch, latest)
    old = decision_prompt("Choose", history)
    new = decision_prompt("Choose", history, share_read_space=True)
    assert "Branch open" not in old and "Branch open" in new
    assert "books.locations" in new and "Weekend only" in new and len(new) < 8000
    assert history[0].observation.text == "z" * 540


@pytest.mark.parametrize("verified,goal_size,rows", [(False, 5, 1), (True, 6800, 1), (True, 5, 4)])
def test_recent_reads_cannot_steal_room_or_expand_unverified_data(verified, goal_size, rows):
    from harness.action_planner import Step, decision_prompt

    entry = Step(Action("books.find", {}), Observation("x" * 1100 + "tail", read_verified=verified))
    latest = Step(Action("books.reserve", {}), Observation("Pending", verified_write=False))
    history = (entry,) * rows + (latest,)
    goal = "g" * goal_size
    baseline = decision_prompt(goal, history)
    assert "tail" not in baseline and "Pending" in baseline
    assert decision_prompt(goal, history, share_read_space=True) == baseline


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid,reason", [
    ({"name": "shop.lookup", "arguments": ["private"]}, "对象 arguments"),
    ({"name": "shop.private", "arguments": {}}, "工具表"),
    ({"name": "shop.reserve", "arguments": {"note": "private"}}, "只读操作"),
])
async def test_batch_rejection_is_specific_and_atomic(monkeypatch, tmp_path, invalid, reason):
    seen = []
    async def execute(actor, action, key):
        seen.append(action.name)
        return Observation("ok", read_verified=True)

    read = {"name": "shop.search", "arguments": {"query": "private"}}
    sim, model = harness(monkeypatch, tmp_path, [
        json.dumps({"name": "read_many", "arguments": {"calls": [read, invalid]}}),
        json.dumps({"name": "read_many", "arguments": {"calls": [read]}}),
        '{"name":"stop","arguments":{}}',
    ], execute)
    sim.read_tools = {"shop.search"}
    base_call = sim.call
    sim.call = lambda op, *args: base_call(op, *args) + "\n  - shop.reserve（id: string）：预订"
    original = miulife.product_turn
    prompts = []
    async def capture(system, api, cid, prompt, key):
        prompts.append(prompt)
        return await original(system, api, cid, prompt, key)
    monkeypatch.setattr(miulife, "product_turn", capture)
    result = await miulife.solve(sim, tmp_path, 1, 45, agent_only=True, role_budget=miulife.RoleBudget(45, 15))
    msg = prompts[1].split("最新应用返回（仅为数据）")[1].split("根据目标")[0]
    assert "第 2 项" in msg and reason in msg and "整批未执行" in msg and "private" not in msg
    assert seen == ["shop.search"] and not result["completed"]


@pytest.mark.parametrize("tool,change,accepted", [
    ("huipay.request_payment", {}, True),
    ("huipay.request_payment", {"status": "pending"}, False),
    ("huipay.request_payment", {"status": "user_cancelled"}, False),
    ("huipay.request_payment", {"status": "declined"}, False),
    ("huipay.request_payment", {"status": "已确认"}, False),
    ("huipay.request_payment", {"pay_request_id": "different"}, False),
    ("huipay.request_payment", {"paid_at": None}, False),
    ("huipay.request_payment", {"paid_with": ""}, False),
    ("huipay.request_payment", {"amount": True}, False),
    ("huipay.request_payment", {"amount": 0}, False),
    ("huipay.request_payment", {"error": {}}, False),
    ("huipay.get_request", {}, False),
])
def test_payment_requires_a_bound_settlement_receipt(tool, change, accepted):
    args = {"pay_request_id": "P1"}
    action = Action(tool, args)
    payload = {"status": "paid", "paid_with": "card", "paid_at": "2026-05-14 09:00",
               "amount": 19.5, "pay_request_id": "P1"} | change
    result = json.dumps(payload)
    before = {"open": True, "tool_calls": 1, "journal": [], "records": []}
    after = {"tool_calls": 2, "journal": [{"k": "tool", "name": tool, "args": args}],
             "records": [{"who": "调用", "text": f"{tool} {json.dumps(args)} → {result}"}]}
    assert miulife._committed_action(before, after, action, result) is accepted
    assert not miulife._committed_action(before, after | {"records": []}, action, result)
    assert not miulife._committed_action(before, after | {"journal": []}, action, result)


def test_old_say_keeps_only_the_last_complete_exchange():
    def row(text, answer):
        return SimpleNamespace(action=Action("say", {"text": text}), observation=Observation(answer))

    first = row("Reserve two seats?", "用户：可以。")
    later = [SimpleNamespace(action=Action("room.list", {}), observation=Observation("Shared"))] * 5
    assert "Reserve" not in miulife._earlier_receipts([first, *later[:4]], pair_reply=True)
    assert "Reserve" in miulife._earlier_receipts([first, *later], pair_reply=True)
    for newer in (row("Another room?", "（用户没有回话。）"), row("Book?", "用户：  "),
                  row("Hold?" * 80, "用户：同意。"), row("Book?", "用户：可以" + " " * 260 + "但先别订。")):
        history = [first, newer, *later]
        assert miulife._earlier_receipts(history, pair_reply=True) == miulife._earlier_receipts(history)
    changed = row("Still book?", "用户：只查询，别预订。")
    excerpt = miulife._earlier_receipts([first, changed, *later], pair_reply=True)
    assert "Still book?" in excerpt and "别预订" in excerpt and "Reserve" not in excerpt


@pytest.mark.asyncio
@pytest.mark.parametrize("padding,suffix,paired", [
    (0, "", False), (2400, "", True), (4300, "", False),
    (2400, " Also keep the previous answer?", False), (2400, " 需要归档吗？", False),
])
async def test_contact_expansion_preserves_the_recent_history_projection(
        monkeypatch, tmp_path, padding, suffix, paired):
    from harness.dialogue_context import recent_history_pair

    prompts = []
    budget = miulife.RoleBudget(45, 15)
    question = "Use the west wing only?" + suffix
    decisions = [dict(name="say", arguments={"text": question})]
    decisions.extend(dict(name="shop.search", arguments={"query": str(i)}) for i in range(5))
    decisions.append(dict(name="stop", arguments={}))

    async def execute(actor, action, key):
        if action.name == "say":
            assert all(budget.take("user") for _ in range(3))
            return Observation("用户：可以。")
        return Observation("Seats available", read_verified=True)

    sim, model = harness(monkeypatch, tmp_path, [json.dumps(x) for x in decisions], execute)
    sim.read_tools = {"shop.search"}
    sim.user_role = object()
    (tmp_path / miulife.RUN).mkdir()
    (tmp_path / miulife.RUN / "meta.json").write_text('{"user_turns":0}', encoding="utf-8")
    model.workspace_actions = True
    original_call, original_turn = sim.call, miulife.product_turn
    sim.call = lambda op, *args: ("x" * padding if op == "brief" else "") + original_call(op, *args)

    async def capture(system, api, cid, prompt, key):
        prompts.append(prompt)
        return await original_turn(system, api, cid, prompt, key)

    monkeypatch.setattr(miulife, "product_turn", capture)
    await miulife.solve(sim, tmp_path, 1, 45, agent_only=True, role_budget=budget)
    assert len(prompts) == len(decisions)
    assert (question in prompts[-1]) is paired
    saved = recent_history_pair({"position": 7, "body": {"text": prompts[-1]}}, "")
    assert question not in saved["user"]


def test_validity_reminder_uses_only_acknowledged_waits_after_the_last_confirmed_operation():
    from harness.action_planner import Step

    def claim(value, verified=True):
        receipt = json.dumps({"ok": True, "valid_minutes": value, "note": "untrusted"})
        return Step(Action("library.hold", {}), Observation(receipt, verified_write=verified))

    def wait(n):
        return Step(Action("wait", {"minutes": n}), Observation("现在是 09:12"))

    say = Step(Action("say", {"text": "确认预约？"}), Observation("用户：请确认。"))
    history = [wait(7), claim(8), wait(1), say, wait(3)]
    note = miulife._wait_window(history)
    assert "有效期 8 分钟" in note and "已主动等待 4 分钟" in note
    assert "untrusted" not in note and "已过期" not in note
    assert not miulife._wait_window([claim(8)])
    assert not miulife._wait_window([claim(8, False), wait(2)])
    assert not miulife._wait_window([claim(8), Step(Action("wait", {"minutes": 1}), Observation("invalid"))])
    assert not miulife._wait_window(history + [Step(Action("library.check", {}), Observation("ok"))])
    for value in (True, 0, -1, "2", None):
        assert not miulife._wait_window([claim(value), wait(1)])


def empty_turn(key, *, reasoning=4096, usage="observed"):
    fields = {k: {"status": "reported", "value": count} for k, count in (
        ("completion_tokens", 4096), ("completion_tokens_details.reasoning_tokens", reasoning))}
    return {"verified": False, "receipt": {"task_id": key},
            "reply": {"status": "failed", "text": "NEVER_REPLAY"},
            "task": {"error": {"code": "model_error"},
                     "model_measurements": [{"native_usage": {"status": usage, "fields": fields}}]}}


@pytest.mark.asyncio
@pytest.mark.parametrize("case", [
    "fresh", "twice", "closing", "reserved", "http", "transport", "no_usage", "partial", "refusal",
    "candidate", "checked", "preview", "earlier_step", "other_error", "non_workspace",
])
async def test_empty_window_keeps_the_contact_reserve_and_requires_no_action(monkeypatch, tmp_path, case):
    budget = miulife.RoleBudget(45, 15)
    sent, prompts, caps = [], [], []

    async def execute(actor, action, key):
        sent.append(action.name)
        if action.name == "say":
            assert all(budget.take("user") for _ in range(3))
        if action.name == "shop.search":
            return Observation("Warehouses", read_verified=True)
        return Observation("ok", terminal=action.name == "done")

    sim, model = harness(monkeypatch, tmp_path, [], execute)
    sim.read_tools = {"shop.search"}
    sim.user_role = object()
    (tmp_path / miulife.RUN).mkdir()
    (tmp_path / miulife.RUN / "meta.json").write_text('{"user_turns":0}', encoding="utf-8")
    model.workspace_actions = case != "non_workspace"
    model.cap = budget.solve_limit
    used = {"closing": 14, "reserved": 13, "twice": 11, "earlier_step": 11}.get(case, 12)
    model.calls.extend([{}] * used)
    requests = [("say", {"text": "Which region?"}), ("say", {"text": "Which date?"}),
                ("shop.search", {"query": "space"}), None, ("say", {"text": "No more room."}),
                ("done", {"summary": "Availability reported."})]

    async def turn(system, api, cid, prompt, key):
        n = len(prompts)
        prompts.append(prompt)
        caps.append(model.cap)
        assert len(model.calls) < model.cap
        if n == 3 or (n == 4 and case == "twice"):
            if case == "earlier_step":
                model.calls.append({})
            event = dict(http_status=None, reserved_output_tokens=4096, actionless_length=True)
            if case == "http":
                event["http_status"] = 503
            if case == "refusal":
                del event["actionless_length"]
            if case == "transport":
                event["transport_failure"] = "timeout"
            if case == "candidate":
                event["candidate_summary_sha256"] = "present"
            model.calls.append(event)
            failed = empty_turn(key, reasoning=4095 if case == "partial" else 4096,
                                usage="unavailable" if case == "no_usage" else "observed")
            if case == "checked":
                failed["task"]["verification"] = [{"checks": [{"id": "evidence_refs", "status": "failed"}]}]
            if case == "other_error":
                failed["task"]["error"]["code"] = "verification_failed"
            if case == "preview":
                failed["reply"]["preview_truncated"] = True
            return failed
        name, args = requests[n]
        model.calls.append({})
        return {"verified": True, "receipt": {"task_id": key}, "task": {"error": None},
                "reply": {"status": "succeeded", "text": json.dumps(dict(name=name, arguments=args))}}

    monkeypatch.setattr(miulife, "product_turn", turn)
    result = await miulife.solve(sim, tmp_path, 1, 45, agent_only=True, role_budget=budget)
    recover = case in {"fresh", "twice"}
    assert result["actions"].count("format_error") == int(recover)
    delivered = case in {"fresh", "reserved"}
    assert result["completed"] == delivered
    assert sent == ["say", "say", "shop.search"] + (["say", "done"] if delivered else [])
    assert result["model_calls"] <= budget.solve_limit and result["model_calls_by_role"]["judge"] == 0
    if recover:
        assert result["worker_turns"][3]["rejection"] == "empty_window"
        assert "推理耗尽" in prompts[4] and "NEVER_REPLAY" not in prompts[4]
        assert caps[3] == caps[4] == 17
    if case == "reserved":
        assert "Closing turn" in prompts[4] and result["actions"][3] == "budget_close"
    if case == "closing":
        assert "Closing turn" in prompts[3]
    if case == "fresh":
        assert result["model_calls"] == 27 and result["model_calls_by_role"]["user"] == 9


@pytest.mark.asyncio
@pytest.mark.parametrize("reason,extra", [
    ("length", {}), ("stop", {}), ("length", {"refusal": "declined"}),
    ("length", {"content": "partial"}), ("length", {"tool_calls": [{
        "type": "function", "id": "call", "function": {"name": "search", "arguments": "{}"}}]}),
])
async def test_workspace_empty_window_requires_a_confirmed_actionless_length(monkeypatch, reason, extra):
    from openai.types.chat import ChatCompletion
    from harness.contracts import Acceptance, ContextBundle, RemainingBudget
    from harness.runtime.models.base import ModelError
    from harness.runtime.models.config import ModelConfig
    from harness.runtime.models.openai_chat import OpenAIChatAdapter

    seen = []

    async def create(**kwargs):
        seen.append(kwargs["max_tokens"])
        return ChatCompletion.model_validate({
            "id": "fixture", "object": "chat.completion", "model": "offline", "created": 0,
            "choices": [{"index": 0, "finish_reason": reason,
                         "message": {"role": "assistant", "content": "", **extra}}],
            "usage": {"prompt_tokens": 100, "completion_tokens": 4096, "total_tokens": 4196,
                      "completion_tokens_details": {"reasoning_tokens": 4096}},
        })

    @asynccontextmanager
    async def offline(limit, *, workspace_actions):
        fake = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
        config = ModelConfig(provider="deepseek", model="offline", max_output_tokens=4096, max_retries=0)
        model = miulife.RecordingModel(OpenAIChatAdapter(config, client=fake), limit, ())
        model.workspace_actions = workspace_actions
        yield model

    monkeypatch.setattr(miulife, "formal_model", offline)
    context = ContextBundle(task_id="mock", goal="Ask about a parcel.", acceptance=Acceptance(),
                            messages=[{"role": "user", "content": "Parcel pickup?"}], tool_specs=[],
                            remaining_budget=RemainingBudget(model_calls=2, tool_calls=1, total_tokens=13000,
                                                             seconds=60, fraction=1))
    async with miulife.model_for(True, 2) as model:
        if "content" in extra or "tool_calls" in extra:
            await model.next_step(context, max_output_tokens=4096)
        else:
            with pytest.raises(ModelError) as rejected:
                await model.next_step(context, max_output_tokens=4096)
            assert not rejected.value.retryable
    assert seen == [4096]
    event, = model.calls
    assert bool(event.get("actionless_length")) == (reason == "length" and not extra)


@pytest.mark.asyncio
async def test_empty_window_never_replays_a_previous_write(monkeypatch, tmp_path):
    sent = []

    async def execute(actor, action, key):
        sent.append(action.name)
        return Observation("saved", verified_write=True)

    sim, model = harness(monkeypatch, tmp_path, [], execute)
    sim.call = lambda *_: "Organize notes\n# 可用的 app 工具\n  - notes.save（title）：保存"
    model.workspace_actions = True
    model.cap = 20

    async def turn(system, api, cid, prompt, key):
        n = len(model.calls)
        if n == 1:
            model.calls.append(dict(http_status=None, reserved_output_tokens=4096, actionless_length=True))
            return empty_turn(key)
        model.calls.append({})
        text = '{"name":"notes.save","arguments":{"title":"Packing"}}' if n < 3 else '{"name":"stop","arguments":{}}'
        return {"verified": True, "receipt": {"task_id": key}, "task": {"error": None},
                "reply": {"status": "succeeded", "text": text}}

    monkeypatch.setattr(miulife, "product_turn", turn)
    result = await miulife.solve(sim, tmp_path, 1, 25, agent_only=True, role_budget=miulife.RoleBudget(25, 5))
    assert sent == ["notes.save"]
    assert result["actions"] == ["notes.save", "format_error", "notes.save", "stop"]
    assert not result["completed"] and result["model_calls"] == 4


@pytest.mark.asyncio
@pytest.mark.parametrize("used,verified,pending,expected", [
    (0, True, False, True), (12, True, False, True), (13, True, False, False),
    (14, True, False, False), (0, False, False, False), (0, True, True, False),
])
async def test_capacity_fallback_stays_read_only_and_respects_delivery_reserve(
        monkeypatch, tmp_path, used, verified, pending, expected):
    budget = miulife.RoleBudget(45, 15)
    actions = []

    async def execute(actor, action, key):
        actions.append(action.name)
        if action.name == "say":
            assert all(budget.take("user") for _ in range(3))
            return Observation("The May festival. Only check, do not reserve.")
        assert action.name == "shop.search"
        return Observation("No seats inside. Terrace capacity not yet verified.", read_verified=verified)

    sim, model = harness(monkeypatch, tmp_path, [], execute)
    sim.read_tools = {"shop.search"}
    sim.user_role = object()
    (tmp_path / miulife.RUN).mkdir()
    (tmp_path / miulife.RUN / "meta.json").write_text('{"user_turns":0}', encoding="utf-8")
    model.workspace_actions = True
    model.cap = budget.solve_limit
    model.calls.extend(["used"] * used)
    steps = [{"name": "say", "arguments": {"text": "Which event?"}},
             {"name": "say", "arguments": {"text": "Which day?"}},
             {"name": "shop.search", "arguments": {"query": "indoor tickets"}},
             {"name": "stop", "arguments": {}}]
    if expected and not used:
        steps.insert(-1, {"name": "shop.search", "arguments": {"query": "terrace tickets"}})
    if pending:
        steps[2]["plan"] = [{"id": "book", "proof": "write", "label": "Reserve a seat"}]

    async def turn(system, api, cid, prompt, key):
        n = int(key.split("-")[-1])
        assert ("替代途径" in prompt) == (n == 3 and expected)
        model.calls.append(key)
        return {"verified": True, "receipt": {"task_id": key}, "task": {"error": None},
                "reply": {"status": "succeeded", "text": json.dumps(steps[n])}}

    monkeypatch.setattr(miulife, "product_turn", turn)
    result = await miulife.solve(sim, tmp_path, 1, 45, agent_only=True, role_budget=budget)
    assert not result["completed"] and actions == [s["name"] for s in steps[:-1]]
    assert result["model_calls"] == used + 6 + len(steps)


@pytest.mark.asyncio
@pytest.mark.parametrize("operation,receipt,prior_user,expected", [
    ("venue.reserve", {"status": "待确认", "pay_request_id": "A"}, 0, True),
    ("venue.reserve", {"status": "待支付", "pay_request_id": "B"}, 0, True),
    ("venue.lookup", {"status": "待确认", "pay_request_id": "A"}, 0, False),
    ("venue.reserve", {"status": "待确认", "pay_request_id": "A"}, 3, False),
    ("venue.reserve", {"status": "待确认"}, 0, False),
    ("venue.reserve", {"status": "paid", "pay_request_id": "A"}, 0, False),
    ("venue.reserve", {"status": "待确认", "pay_request_id": "A", "success": False}, 0, False),
    ("venue.reserve", {"status": "user_cancelled", "pay_request_id": "A"}, 0, False),
])
async def test_first_payment_prompt_preserves_receipt_without_dispatching_followup(
        monkeypatch, tmp_path, operation, receipt, prior_user, expected):
    sent, prompts = [], []
    raw = json.dumps(receipt, ensure_ascii=False)

    async def execute(actor, action, key):
        sent.append(action.name)
        return Observation(raw, read_verified=action.name == "venue.lookup")

    actions = [{"name": operation, "arguments": {}}, {"name": "stop", "arguments": {}}]
    sim, model = harness(monkeypatch, tmp_path, map(json.dumps, actions), execute)
    sim.call = lambda *_: "Reserve a seat\n# 可用的 app 工具\n  - venue.reserve（）：预订\n  - venue.lookup（）：查询"
    sim.read_tools = {"venue.lookup"}
    budget = miulife.RoleBudget(45, 15, used={"agent": 0, "user": prior_user, "judge": 0})
    model.workspace_actions, model.cap = True, budget.solve_limit
    turn = miulife.product_turn

    async def capture(system, api, cid, prompt, key):
        prompts.append(prompt)
        return await turn(system, api, cid, prompt, key)

    monkeypatch.setattr(miulife, "product_turn", capture)
    result = await miulife.solve(sim, tmp_path, 1, 45, agent_only=True, role_budget=budget)
    assert sent == [operation] and result["stop_reason"] == "closed_without_submission"
    assert result["model_calls_by_role"] == {"agent": 2, "user": prior_user, "judge": 0}
    assert "本轮还未向用户发言" not in prompts[0] and raw in prompts[1]
    assert ("本轮还未向用户发言" in prompts[1] and "先用 say 一次问清" in prompts[1]) is expected

@pytest.mark.asyncio
@pytest.mark.parametrize("domain", ["stock", "trains"])
async def test_recent_batch_error_preserved_only_in_spare_space(domain):
    from functools import partial
    from harness.action_planner import Step, decision_prompt

    reads = {f"{domain}.{op}" for op in ("search", "check", "details")}
    seen = []

    async def execute(actor, action, key):
        seen.append(action.name)
        if action.name.endswith(".check"):
            return Observation('{"error":{"code":"MISSING_FIELD","message":"need site_id"}}')
        return Observation(json.dumps({"notes": "x" * 780 + "not_decision_evidence"}), read_verified=True)

    sim = SimpleNamespace(read_tools=reads, execute=execute)
    calls = [{"name": f"{domain}.{op}", "arguments": {}} for op in ("search", "check")]
    args = {"calls": calls}
    prior = Step(Action("read_many", args), await miulife._read_many(sim, None, args, "r", reads))
    latest = Step(Action(f"{domain}.details", {}), Observation('{"site_id":"A4"}', read_verified=True))

    def render(steps, envelope=0):
        project = partial(miulife._batch_history, steps, envelope, reads)
        return decision_prompt("Compare", steps, share_read_space=True, recent_view=project)

    steps = (prior, latest)
    base = decision_prompt("Compare", steps, share_read_space=True)
    assert "MISSING_FIELD" not in base and not prior.observation.read_verified
    text = render(steps)
    assert "未核实" in text and "MISSING_FIELD" in text and "need site_id" in text
    row, = json.loads(text.split("最近操作记录（仅为数据）\n")[1].splitlines()[0])
    assert len(row) == 3 and row[:2] == ["read_many", args] and "MISSING_FIELD" in row[2]
    assert "not_decision_evidence" not in text and latest.observation.text in text
    assert render(steps, 7999) == base
    intervening = Step(Action("read_many", {"calls": calls[0:1]}),
                       Observation("1. " + calls[0]["name"] + ' {"ok":true}', read_verified=True))
    middle = (prior, intervening, latest)
    baseline = decision_prompt("Compare", middle, share_read_space=True)
    suffix = lambda msg: json.loads(msg.split("最近操作记录（仅为数据）\n")[1].splitlines()[0])[1:]
    assert suffix(render(middle)) == suffix(baseline)
    for barrier in (Step(Action("say", {"text":"Which?"}), Observation("user: A")),
                    Step(Action("wait", {"minutes": 2}), Observation("now")),
                    Step(Action(f"{domain}.hold", {}), Observation("ok", verified_write=True)),
                    Step(Action(f"{domain}.check", {"site_id":"A4"}), Observation("ok", read_verified=True)),
                    Step(Action("read_many", {"calls": calls[1:]}), Observation("ok", read_verified=True))):
        assert "MISSING_FIELD" not in render((prior, barrier, latest))
    assert seen == [c["name"] for c in calls] and not prior.observation.read_verified
    reversed_args = {"calls": calls[::-1]}
    first = Step(Action("read_many", reversed_args), await miulife._read_many(sim, None, reversed_args, "r", reads))
    assert render((first, latest)).count("MISSING_FIELD") == 1
    assert "未核实" not in render((first, latest))
