"""Cross-app reconciliation and observable effects through the product workbench."""
import asyncio
import json

import pytest

from environments.benchmarks.harness_product import replan, workbench
from harness.contracts import Actor
from harness.cross_app import Change, Conflict, Resource, Snapshot, Unconfirmed, reconcile


def test_stale_plan_write_race_ack_loss_and_no_duplicate(tmp_path):
    out = tmp_path / "runs" / "probe"
    result = asyncio.run(workbench.run(tmp_path, out, ["replan"]))
    assert workbench.verify(out)
    card, = result["cases"]
    assert card["model_calls"] == 0 and card["tool_actions"] > 0
    state = json.loads((out / "replan/result.json").read_bytes())
    assert state["counts"] == [0, 1, 1] and state["applied"] == ["16:00"]
    assert state["traces"][1] == ["stale", "conflict", "lost_ack", "verified", "complete"]
    state["applied"].append("16:00")
    assert not replan.check(state)


def test_multiple_destinations_and_partial_recovery():
    actor = Actor(scope_id="lab", actor_id="test")
    data = {"inventory": "5", "list": None, "note": None}
    writes = []
    allowed = {"list"}

    def connector(name):
        async def read(owner):
            assert owner == actor
            return Snapshot(str(data[name]), data[name])

        async def commit(owner, expected, value, key):
            assert expected == str(data[name]) and owner == actor
            writes.append((name, key))
            data[name] = value

        return Resource(read, None if name == "inventory" else commit)

    destinations = ("list", "note")

    async def plan(view):
        quantity = view["inventory"].value
        return Change(next(n for n in destinations if view[n].value != quantity), quantity)

    def run():
        return asyncio.run(reconcile(
            actor, "stock", {k: connector(k) for k in data}, plan,
            lambda v: all(v[n].value == v["inventory"].value for n in destinations),
            permitted=lambda owner, name, op: op == "read" or name in allowed,
        ))

    with pytest.raises(PermissionError):
        run()
    assert data["list"] == "5" and data["note"] is None
    allowed.add("note")
    assert run() == ("verified", "complete")
    assert run() == ("complete",)
    assert [w[0] for w in writes] == list(destinations) and writes[0][1] != writes[1][1]


@pytest.mark.parametrize("case, error, attempts", [
    ("revoke", PermissionError, 0), ("forbidden", PermissionError, 0), ("read_only", PermissionError, 0),
    ("unknown", Unconfirmed, 1), ("no_change", Unconfirmed, 1), ("conflict", RuntimeError, 3),
    ("cancel", asyncio.CancelledError, 0), ("expired", TimeoutError, 0),
])
def test_no_unsafe_retry_or_dispatch(case, error, attempts):
    actor = Actor(scope_id="lab", actor_id="test")
    keys = []
    allowed = True

    async def read(owner):
        return Snapshot("v1", "old")

    async def commit(owner, expected, value, key):
        keys.append(key)
        if case == "unknown":
            raise TimeoutError
        if case == "conflict":
            raise Conflict

    async def plan(view):
        nonlocal allowed
        if case == "revoke":
            allowed = False
        if case == "cancel":
            raise asyncio.CancelledError
        if case == "expired":
            await asyncio.sleep(5)
        return Change({"forbidden": "other", "read_only": "src"}.get(case, "dst"), "new")

    with pytest.raises(error):
        asyncio.run(reconcile(actor, "intent", {"src": Resource(read), "dst": Resource(read, commit)},
                              plan, lambda v: False, permitted=lambda *args: allowed, max_steps=3,
                              timeout=0.03 if case == "expired" else 1))
    assert len(keys) == attempts
    assert len(set(keys)) <= 1
