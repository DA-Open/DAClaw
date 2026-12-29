"""Scope, pagination and read-back regression without a provider or a real app."""
from contextlib import asynccontextmanager
import json
from types import SimpleNamespace

import pytest

from environments.benchmarks.harness_product import gaia2_native_product as gaia
from environments.benchmarks.harness_product.gaia2_native_worker import _result_page
from environments.benchmarks.harness_product.product import RecordingModel
from harness.action_planner import Action, CollectionRef, CompletionCheck, Observation, Page, RequiredGoal, Step
from harness.contracts import Actor
from harness.cross_app import CandidatePage, ComparisonRequest, Resource, Snapshot, Unconfirmed, reconcile_comparison
from harness.runtime.models import ScriptedModelAdapter, result_step


SOURCE = "inventory.find"
FILTER = {"model": "reusable"}
FIELDS = ["id", "cost"]
REF = CollectionRef("collection-a", "version-1", SOURCE, FILTER)
ACTOR = Actor(scope_id="test-space", actor_id="test-owner")


def shown(ref, index, size, items, total, *, extra=None):
    args = {"result_id": ref.id, "where": {}, "fields": [*FIELDS, "label"], **(extra or {})}
    next_index = index + 1 if (index + 1) * size < total else None
    return Step(Action("read_result", args), Observation("", page=Page(index, size, next_index),
        data={"items": items, "total": total}, collection=ref, read_verified=True))


def opened(ref=REF, args=FILTER):
    return Step(Action(SOURCE, args), Observation("", collection=ref))


def checks(where=None):
    arguments = {"fields": FIELDS} | ({"where": where} if where is not None else {})
    return CompletionCheck("request-1", (
        RequiredGoal("compare", "Check eligible supplies", "scan", "read_result", arguments,
                     minimum=("id", "cost"), collection_from=(SOURCE, FILTER), require_collection=True),
        RequiredGoal("update", "Keep the verified option", "write", "storage.save", {}, ("compare",),
                     selected_from="compare", selected_arg="id"),
    ))


ITEMS = [{"id": "shelf", "cost": 12}, {"id": "stack", "cost": 5}, {"id": "wall", "cost": 2}]


@pytest.mark.parametrize("fault", ["missing_where_binding", "wrong_source_args", "wrong_collection", "gap",
    "second_source", "repeated_id", "wrong_scope", "extra_filter", "projected_out_metric", "different_total", "refresh", "new_request"])
def test_partial_or_replaced_collection_never_allows_a_dependent_write(fault):
    check = checks(None if fault == "missing_where_binding" else {})
    first = shown(REF, 0, 2, ITEMS[:2], 3)
    last = shown(REF, 1, 2, ITEMS[2:], 3)
    origin = opened()
    if fault == "wrong_source_args":
        origin = opened(args=FILTER | {"recent_only": True})
    elif fault == "wrong_collection":
        last = shown(CollectionRef(REF.id, "version-2", SOURCE, FILTER), 1, 2, ITEMS[2:], 3)
    elif fault == "second_source":
        last = shown(CollectionRef(REF.id, REF.snapshot, "inventory.nearby", FILTER), 1, 2, ITEMS[2:], 3)
    elif fault == "gap":
        first = shown(REF, 0, 1, ITEMS[:1], 3)
    elif fault == "repeated_id":
        last = shown(REF, 1, 2, [ITEMS[0]], 3)
    elif fault == "wrong_scope":
        last = shown(REF, 1, 2, ITEMS[2:], 3, extra={"where": {"id": "wall"}})
    elif fault == "extra_filter":
        last = shown(REF, 1, 2, ITEMS[2:], 3, extra={"featured_only": True})
    elif fault == "projected_out_metric":
        last = shown(REF, 1, 2, [{"id": "wall"}], 3, extra={"fields": ["id"]})
    elif fault == "different_total":
        first = shown(REF, 0, 2, ITEMS[:2], 4)
    history = (origin, first, last)
    if fault == "refresh":
        history += (opened(CollectionRef("fresh", "version-2", SOURCE, FILTER)),)
    elif fault == "new_request":
        check = check.revise("request-2", check.goals, history, reason="the user changed scope")
    assert check.verdict(history) == "incomplete"
    assert not check.permits_write(Action("storage.save", {"id": "wall"}), history)
    assert check.permits_write(Action("unrelated.touch", {}), history)


def test_page_limit_changes_keep_the_range_when_actual_offsets_are_contiguous():
    check = checks({})
    history = (opened(), shown(REF, 0, 2, ITEMS[:2], 3),
               shown(REF, 2, 1, ITEMS[2:], 3, extra={"allow_fewer_pages": True}))
    assert check.permits_write(Action("storage.save", {"id": "wall"}), history)
    assert not check.permits_write(Action("storage.save", {"id": "wall", "account": "other"}), history)
    assert check.comparison_guard(Action("storage.save", {"id": "wall"}), history) == REF
    assert check.verdict(history) == "incomplete"
    history += (Step(Action("storage.save", {"id": "wall"}), Observation("", verified_write=True)),)
    assert check.verdict(history) == "complete"


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["success", "lost_ack", "incomplete", "expired", "revoked", "tie", "empty"])
async def test_registered_application_comparison_rechecks_state_and_does_not_replay(mode):
    chosen = Snapshot("save-0", "previous")
    writes = []
    rows = ITEMS if mode != "tie" else [{**p, "cost": 2} for p in ITEMS]
    rows = [] if mode == "empty" else rows
    allowed = True

    async def open_collection(actor, request):
        assert actor == ACTOR and request.arguments == FILTER
        return REF

    async def read_page(actor, ref, index, limit, where):
        nonlocal allowed
        assert ref == REF and actor == ACTOR and where == {}
        if mode == "revoked":
            allowed = False
        start = index * limit
        page = Page(index, limit, index + 1 if start + limit < len(rows) else None)
        return CandidatePage(ref, page, rows[start:start + limit], len(rows))

    async def current(actor, ref):
        return ref == REF and mode != "expired"

    async def reading(actor):
        return chosen

    async def commit(actor, revision, value, key):
        nonlocal chosen
        assert revision == chosen.revision and actor == ACTOR
        writes.append((key, value))
        chosen = Snapshot("save-1", value)
        if mode == "lost_ack":
            raise ConnectionError("the simulator lost the write response")

    async def run():
        request = ComparisonRequest("request-1", SOURCE, FILTER, {}, "id", "cost", ask_on_tie=True)
        return await reconcile_comparison(ACTOR, request, "storage", Resource(reading, commit),
            open_collection=open_collection, read_page=read_page, source_current=current,
            permitted=lambda actor, resource, operation: actor == ACTOR and allowed,
            page_limit=2, max_pages=1 if mode == "incomplete" else 3)

    if mode == "revoked":
        with pytest.raises(PermissionError):
            await run()
        assert not writes
        return
    response = await run()
    expected = {"success": "complete", "lost_ack": "complete", "incomplete": "incomplete",
                "expired": "incomplete", "tie": "clarification", "empty": "no_match"}
    assert response.state == expected[mode]
    if response.state == "complete":
        assert chosen.value == "wall" and len(writes) == 1
        assert (await run()).receipts == ("complete",)
        assert len(writes) == 1
    else:
        assert not writes


def wire(data, *, ref=None, read=False, write=False, page=None, messages=()):
    return {"observation": json.dumps(data), "read_verified": read, "verified_write": write,
            "page": page, "messages": list(messages), "truncated": False, "blocked": None,
            **({"collection": vars(ref)} if ref else {})}


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["normal", "tie", "revised"])
async def test_public_comparison_worker_checks_the_whole_simulated_collection(monkeypatch, tmp_path, mode):
    goal = ("Remove the Harbor Court apartment from my saved list. Then add the highest-priced two-bedroom "
            "property to my saved list. Ask me if there is a tie.")
    query = "rent-a-flat.search-apartments"
    source = {"number_of_bedrooms": 2}
    ref = CollectionRef("list", "live-version", query, source)
    rows = [{"apartment_id": identity, "price": price, "bedrooms": 2, "saved": False}
            for identity, price in [("north", 8), ("south", 5), ("ridge", 8 if mode == "tie" else 15)]]
    rows.insert(1, {"apartment_id": "kept", "price": 8, "bedrooms": 2, "saved": True})
    saved = {"old"}
    calls = []

    def action(operation, **kwargs):
        return {"name": operation, "arguments": kwargs}

    paging = {"result_id": "list", "where": {"saved": False},
              "fields": ["apartment_id", "price", "bedrooms", "saved"], "page_limit": 2}
    decisions = [
        action(query, name="Harbor Court", saved_only=True),
        action("rent-a-flat.remove-saved-apartment", apartment_id="wrong"),
        action("rent-a-flat.remove-saved-apartment", apartment_id="old"),
        action(query, **source),
        action("read_result", **paging, page_index=0),
        action("rent-a-flat.save-apartment", apartment_id="north"),
        action("read_result", **paging, page_index=1),
        action("rent-a-flat.save-apartment", apartment_id="ridge"),
        action("finish", answer="Done"),
        action("stop"),
    ]
    adapter = RecordingModel(ScriptedModelAdapter([result_step(json.dumps(row)) for row in decisions]), 10, ())

    @asynccontextmanager
    async def fake_model(*_):
        yield adapter

    async def spawn(*_, **__):
        return SimpleNamespace(stdin=SimpleNamespace(close=lambda: None), returncode=0)

    async def receive(_):
        return {"goal": goal, "apps": ["rent-a-flat"]}

    async def send(_, selected, **controls):
        name, args = selected.name, selected.arguments
        calls.append((name, args, controls))
        if name == query and "name" in args:
            return wire({"data": {"old": {"apartment_id": "old", "name": "Harbor Court"}}}, read=True)
        if name == query:
            assert controls["capture_collection"] and args == source
            return wire({"result_id": ref.id, "total": len(rows)}, ref=ref)
        if name == "read_result":
            page, meta = _result_page({"list": (rows, set(paging["fields"]))}, args)
            return wire(page, ref=ref, read=True, page=meta,
                        messages=["Search for a different property."] if mode == "revised" and args["page_index"] else ())
        if name == "rent-a-flat.remove-saved-apartment":
            assert controls["fence"]
            saved.remove(args["apartment_id"])
            return wire({"status": "success"}, write=args["apartment_id"] not in saved)
        if name == "rent-a-flat.save-apartment":
            assert controls["collection_guard"] == {"id": ref.id, "snapshot": ref.snapshot}
            saved.add(args["apartment_id"])
            return wire({"status": "success"}, write=args["apartment_id"] in saved)
        if name == "finish":
            return {"final": {"native_daemon_status": "complete",
                              "tool_counts": {"AgentUserInterface.send_message_to_user": 1}}}
        raise AssertionError(name)

    for name, implementation in {"formal_model": fake_model, "native_launch": lambda *_: ([], {}),
                                 "_receive": receive, "_send": send}.items():
        monkeypatch.setattr(gaia, name, implementation)
    monkeypatch.setattr(gaia.asyncio, "create_subprocess_exec", spawn)
    path = tmp_path / "run"
    await gaia.solve(tmp_path, path, "fake", "fake", None, None, "/python", 10, bind_public_comparisons=True)
    report = json.loads((path / "run.json").read_bytes())
    assert report["binding"] == "public_request" and report["model_calls"] <= 10
    assert not any(args.get("apartment_id") in {"wrong", "north"} for _, args, _ in calls)
    assert saved == ({"ridge"} if mode == "normal" else set())
    expected = {"normal": "complete", "tie": "clarification", "revised": "request_changed"}
    assert report["completion"] == expected[mode]
    if mode == "tie":
        answer = calls[-1][1]["answer"]
        assert "north, ridge" in answer and "Harbor Court" in answer
        assert "2 unsaved" in answer and "kept" not in answer
        assert report["steps"][-1]["answer_rewritten"] is True
        assert report["steps"][-1]["submitted_answer_sha256"] == gaia.digest(answer.encode())
        assert "2-bedroom" in answer and "highest price of 8" in answer
        assert "haven't saved" in answer and "south" not in answer
    if mode == "revised":
        assert all(name != "finish" for name, _, _ in calls)


def test_unbound_requests_do_not_change_unrelated_single_action_scope():
    assert gaia.bind_public_request("Save Harbor Court for me.", ["rent-a-flat"])[:3] == (None, frozenset(), ())
    assert gaia.bind_public_request("Pick the cheapest concert ticket.", ["rent-a-flat", "city"])[2] == ()
    assert gaia.bind_public_request("Pick the cheapest apartment with a pool.", ["rent-a-flat"])[2] == (
        "rent-a-flat.save-apartment",)
    partial, _, protected, _ = gaia.bind_public_request(
        "Remove the Harbor Court apartment from my saved list and then add the cheapest apartment near a park.",
        ["rent-a-flat"])
    assert [g.id for g in partial.goals] == ["locate_existing", "remove_existing"]
    assert protected == ("rent-a-flat.save-apartment",)

@pytest.mark.parametrize("department, amount, expected", [
    ("science", 10, "verified"), ("science", 5, "ambiguity"), ("art", 10, "pending"),
])
def test_shared_comparison_checks_full_expense_department(department, amount, expected):
    request = ComparisonRequest("v1", "expenses.list", {"year": 2026}, {"department": "science"},
                                "invoice", "amount", maximize=True, ask_on_tie=True)
    goal = request.scan_goal("largest")
    ref = CollectionRef("expenses", "v1", request.source, request.arguments)
    history = (
        Step(Action(request.source, request.arguments), Observation("", collection=ref)),
        Step(Action("read_result", {**goal.arguments, "result_id": ref.id}), Observation(
            "", read_verified=True, collection=ref, page=Page(0, 2, None),
            data={"total": 2, "items": [
                {"invoice": "a", "amount": 5, "department": "science"},
                {"invoice": "b", "amount": amount, "department": department},
            ]})),
    )
    row, = CompletionCheck(request.version, (goal,)).snapshot(history)
    assert row["state"] == expected
    if expected == "verified":
        assert row["winners"] == ("b",)
    with pytest.raises(ValueError, match="conflicting"):
        request.scan_goal("largest", match_rows={"department": "art"})


def test_conditional_change_does_not_authorize_early_removal_or_provide_solution_steps():
    request = "Remove the Harbor Court apartment from my saved list and then add the cheapest apartment only if open."
    unbound, _, protected, _ = gaia.bind_public_request(request, ["rent-a-flat"])
    assert unbound is None and "rent-a-flat.save-apartment" in protected
    bound, _, _, hint = gaia.bind_public_request(
        "Remove the Harbor Court apartment from my saved list and then add the cheapest two-bedroom apartment.",
        ["rent-a-flat"])
    assert bound is not None
    assert not any(goal.action in hint or goal.id in hint for goal in bound.goals)
    assert "Harbor Court" not in hint


def test_public_progress_identifies_unread_pages_only_within_the_active_snapshot():
    check = checks({})
    first = shown(REF, 0, 2, ITEMS[:2], 3)
    last = shown(REF, 1, 2, ITEMS[2:], 3)
    history = (opened(), first, first)
    current = json.loads(gaia._public_progress(check, history))[0]
    assert current["coverage_gap"] == {"result_id": REF.id, "page_limit": 2, "first_unread_page": 1,
                                       "fields": ["id", "cost", "label"]}
    assert "verified_id" not in current
    fresh = opened(CollectionRef("fresh", "version-2", SOURCE, FILTER))
    assert "coverage_gap" not in gaia._public_progress(check, (*history, fresh))
    complete = json.loads(gaia._public_progress(check, (*history, last)))[0]
    assert complete["verified_id"] == "wall" and "coverage_gap" not in complete
