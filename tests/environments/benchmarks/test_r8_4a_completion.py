"""Caller-bound completion and fixed observations through the normal Gaia2 Worker."""
from contextlib import asynccontextmanager
import json
from types import SimpleNamespace

import pytest

from environments.benchmarks.harness_product import gaia2_native_product as gaia
from environments.benchmarks.harness_product.gaia2_native_worker import _result_page
from environments.benchmarks.harness_product.product import RecordingModel, digest
from harness.action_planner import Action, CompletionCheck, GoalLedger, Observation, RequiredGoal, Step
from harness.runtime.models import ScriptedModelAdapter, result_step


def test_frozen_requirements_reject_wrong_object_version_order_and_revision():
    goals = (
        RequiredGoal("remove", "Retire previous copy", "write", "files.remove", {"id": "old", "revision": "v1"}),
        RequiredGoal("read", "Inspect section", "read", "docs.read", {"id": "specified"}, ("remove",)),
        RequiredGoal("deliver", "Publish", "write", "files.create", {"id": "summary"}, ("read",)),
    )
    check = CompletionCheck("intent-v1", goals)
    wrong = (
        Step(Action("files.remove", {"id": "other", "revision": "v1"}), Observation("", verified_write=True)),
        Step(Action("files.remove", {"id": "old", "revision": "v0"}), Observation("", verified_write=True)),
        Step(Action("docs.read", {"id": "specified"}), Observation("", read_verified=True)),
    )
    assert check.verdict(wrong) == check.verdict(()) == "incomplete"
    assert not check.permits_write(Action("files.create", {"id": "summary"}), wrong)
    right = Step(Action("files.remove", {"id": "old", "revision": "v1"}), Observation("", verified_write=True))
    history = (*wrong, right)
    # A read done before the required operation cannot be recycled.
    assert [row["state"] for row in check.snapshot(history)] == ["verified", "pending", "pending"]
    history += wrong[-1:]
    create = Action("files.create", {"id": "summary"})
    assert check.permits_write(create, history)
    history += (Step(create, Observation("", verified_write=True)),)
    assert check.verdict(history) == "complete" and not check.permits_write(create, history)
    revised = check.revise("intent-v2", goals[:-1], history, reason="user changed requested result")
    assert check.verdict(history) == "complete" and revised.verdict(history) == "incomplete"


def test_user_revision_cannot_rebind_an_old_advisory_tool_receipt():
    ledger = GoalLedger(start=1)
    ledger.declare({"goals": [{"id": "current", "label": "Use the revised target", "proof": "write"}]})
    past = (Step(Action("edit", {"id": "old"}, "current"), Observation("", verified_write=True)),)
    candidate, linked = ledger.prepare_for_dispatch(Action("finish", {}, evidence={"e1": "current"}), past)
    assert candidate.name == "finish" and not linked
    assert ledger.pending(past)


GOAL = "Remove the old filter, then retain the cheapest medium filter. If it is tied, tell me instead."
FILTER = {"size": "medium"}
FIELDS = ["record_id", "price"]
SCAN = {"where": FILTER, "fields": FIELDS}


def policy(*, allow_ambiguity=True):
    return {
        "request_sha256": digest(GOAL.encode()), "allowed_reads": ["inventory.list"],
        "goals": [
            {"id": "remove", "label": "Remove old filter (caller-private-policy-sentinel)", "proof": "write", "action": "inventory.remove",
             "arguments": {"item_id": "old"}},
            {"id": "choose", "label": "Check every eligible price", "proof": "scan", "action": "read_result",
             "arguments": SCAN, "after": ["remove"], "minimum": FIELDS, "allow_ambiguity": allow_ambiguity,
             "collection_from": {"action": "inventory.list", "arguments": FILTER}},
            {"id": "retain", "label": "Retain unique option", "proof": "write", "action": "inventory.retain",
             "arguments": {}, "after": ["choose"], "selected_from": "choose", "selected_arg": "item_id"},
        ],
    }


def wire(value, *, read=False, write=False, page=None, messages=None):
    return {"observation": json.dumps(value), "truncated": False, "messages": messages or [],
            "read_verified": read, "verified_write": write, "page": page, "blocked": None}


def action(name, **arguments):
    return {"name": name, "arguments": arguments}


def page(index=0, count=1, id="matches"):
    return action("read_result", **SCAN, result_id=id, page_index=index, page_limit=2, page_count=count)


async def exercise(monkeypatch, tmp_path, decisions, *, tied=False, policy_value=None, notify=False, lost=False,
                   cap=10):
    wire_actions, rows_read = [], []
    results = ([{"record_id": "left", "price": 2}, {"record_id": "right", "price": 2},
                {"record_id": "extra", "price": 4}] if tied else
               [{"record_id": "left", "price": 8}, {"record_id": "right", "price": 8},
                {"record_id": "best", "price": 2}])
    adapter = RecordingModel(ScriptedModelAdapter([result_step(json.dumps(decision)) for decision in decisions]),
                             cap, ("caller-private-policy-sentinel",))

    @asynccontextmanager
    async def no_model_provider(*args):
        yield adapter

    class Input:
        def close(self):
            pass

    async def spawn(*args, **kwargs):
        return SimpleNamespace(stdin=Input(), returncode=0)

    async def receive(*args):
        return {"goal": GOAL, "apps": ["inventory"]}

    async def send(process, selected):
        name, args = selected.name, selected.arguments
        wire_actions.append((name, args))
        if name == "inventory.remove":
            if lost:
                raise TimeoutError("fixed connection loss")
            return wire({"result": "removed"}, write=True, messages=["Change requested."] if notify else None)
        if name == "inventory.list":
            return wire({"result_id": "matches", "total": 3, "fields": FIELDS})
        if name == "read_result":
            assert args["result_id"] == "matches"
            collection = ([row | FILTER for row in results], {*FIELDS, *FILTER})
            body, scope = _result_page({"matches": collection}, args)
            rows_read.extend(row["record_id"] for row in body["items"])
            return wire(body, read=True, page=scope)
        if name == "inventory.retain":
            return wire({"result": "retained"}, write=True)
        if name == "finish":
            return {"final": {"native_daemon_status": "complete",
                              "tool_counts": {"AgentUserInterface.send_message_to_user": 1}}}
        raise AssertionError(name)

    for key, val in {"formal_model": no_model_provider, "native_launch": lambda *a: ([], {}),
                     "_receive": receive, "_send": send}.items():
        monkeypatch.setattr(gaia, key, val)
    monkeypatch.setattr(gaia.asyncio, "create_subprocess_exec", spawn)
    await gaia.solve(tmp_path, tmp_path / "trial", "fixture", "fixture", None, None, "/python", cap,
                     completion_policy=policy() if policy_value is None else policy_value)
    return json.loads((tmp_path / "trial/run.json").read_bytes()), wire_actions, rows_read


@pytest.mark.asyncio
async def test_early_tie_wrong_object_and_wrong_winner_never_dispatch(monkeypatch, tmp_path):
    decisions = [action("inventory.remove", item_id="wrong"), action("inventory.remove", item_id="old"),
                 action("inventory.list", **FILTER), page(),
                 action("finish", answer="Already tied."), page(1),
                 action("inventory.retain", item_id="right"), action("inventory.retain", item_id="best"),
                 action("finish", answer="I could not verify the removal.")]
    run, calls, read = await exercise(monkeypatch, tmp_path, decisions)
    assert run["status"] == "submitted" and run["submission_kind"] == run["completion"] == "complete"
    assert [row["state"] for row in run["required_goals"]] == ["verified"] * 3
    assert [args["item_id"] for name, args in calls if name in {"inventory.remove", "inventory.retain"}] == ["old", "best"]
    assert read == ["left", "right", "best"] and all(row["verified"] for row in run["steps"])
    assert "Verified inventory.remove (old)" in calls[-1][1]["answer"]
    assert "could not verify" not in calls[-1][1]["answer"]


@pytest.mark.asyncio
@pytest.mark.parametrize("allow", [True, False])
async def test_complete_tie_only_notifies_when_authorized_and_never_writes(monkeypatch, tmp_path, allow):
    decisions = [action("inventory.remove", item_id="old"), action("inventory.list", **FILTER), page(count=2),
                 action("inventory.retain", item_id="left"), action("finish", answer="Everything was verified.")]
    if not allow:
        decisions.append(action("stop", summary="All done."))
    run, calls, _ = await exercise(monkeypatch, tmp_path, decisions, tied=True,
                                   policy_value=policy(allow_ambiguity=allow))
    assert all(name != "inventory.retain" for name, _ in calls)
    if allow:
        assert run["status"] == "submitted" and run["submission_kind"] == "clarification"
        assert run["required_goals"][-1]["state"] == "not_applicable"
        assert "left, right" in calls[-1][1]["answer"]
    else:
        assert run["status"] == "incomplete" and all(name != "finish" for name, _ in calls)
        assert "All done" not in run["partial_summary"]


@pytest.mark.asyncio
@pytest.mark.parametrize("lost", [True, False])
async def test_unknown_dispatch_or_user_revision_cannot_replay_or_fake_completion(monkeypatch, tmp_path, lost):
    decisions = [action("inventory.remove", item_id="old"), action("inventory.remove", item_id="old"),
                 action("stop", summary="Removed and verified all outcomes.")]
    run, calls, _ = await exercise(monkeypatch, tmp_path, decisions, lost=lost, notify=not lost)
    assert run["status"] == "incomplete" and [name for name, _ in calls] == ["inventory.remove"]
    if lost:
        assert run["stop_reason"] == "operation_unconfirmed"
        assert "No write was independently verified." in run["partial_summary"]
    else:
        assert run["completion"] == "request_changed" and len(run["request_versions"]) == 2
        assert "Verified inventory.remove (old)" in run["partial_summary"]
    assert all(word not in run["partial_summary"] for word in ["all outcomes", "All done"])
