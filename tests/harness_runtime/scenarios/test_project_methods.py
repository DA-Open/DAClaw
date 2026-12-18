"""Project method persistence does not carry historical numbers forward."""

import asyncio
import json

import pytest

from harness.contracts import Actor, IdempotencyConflict, NotFound, utcnow
from harness.project_methods import ProjectMethods

from ..fakes import ACTOR, Clock
from ..unit.test_repositories import repos
from .test_h3b_devices import _system

pytestmark = pytest.mark.asyncio


async def test_saved_recipe_idempotency_ownership_and_explicit_revocation(repos, tmp_path):
    clock = Clock(utcnow())
    system = _system(tmp_path, repos, clock)
    methods = ProjectMethods(system.dialogue.store, clock)
    async with repos.dialogue.transaction() as tx:
        target = await tx.insert("projects", {"id": "project_fixture", "scope_id": ACTOR.scope_id,
                                              "actor_id": ACTOR.actor_id, "name": "Monthly test",
                                              "created_at": clock(), "pinned": False, "deleted_at": None})
        await tx.insert("conversations", {"id": "conv_fixture", "scope_id": ACTOR.scope_id,
                                          "actor_id": ACTOR.actor_id, "project_id": target["id"],
                                          "kind": "project", "title": "Source conversation", "created_at": clock(),
                                          "activity_at": clock(), "deleted_at": None, "pinned": False, "archived": False,
                                          "cleared": 0})
    pid = target["id"]
    cols = {"orders": {"key": "id", "date": "day", "amount": "sale"},
            "refunds": {"key": "id", "date": "day", "amount": "refund"}}
    proof = {"recipe": "order_refunds.v1", "columns": cols, "verified_result_ref": "art_synthetic",
             "old_totals": {"stale": 99901}, "old_policy_text": "sensitive-local-fixture"}
    fields = {"name": "Reusable month", "output": "table", "conversation_id": "conv_fixture",
              "flow_id": "task_fixture", "proof": proof}
    with pytest.raises(NotFound):
        await methods.save(ACTOR, pid, "unverified", **(fields | {"proof": {"recipe": "order_refunds.v1"}}))
    first, second = await asyncio.gather(*(methods.save(ACTOR, pid, "same", **fields) for _ in range(2)))
    assert first == second
    assert first["spec"]["columns"] == cols and first["spec"]["output"] == "table"
    public = json.dumps(first, default=str, ensure_ascii=False)
    assert "99901" not in public and "sensitive-local-fixture" not in public
    assert await methods.list(ACTOR, pid) == [first]
    peer = Actor(scope_id=ACTOR.scope_id, actor_id="peer")
    with pytest.raises(NotFound):
        await methods.list(peer, pid)
    with pytest.raises(NotFound):
        await methods.revoke(peer, pid, first["id"])
    with pytest.raises(IdempotencyConflict):
        await methods.save(ACTOR, pid, "same", **(fields | {"name": "another method"}))
    assert (await methods.revoke(ACTOR, pid, first["id"]))["revoked"]
    assert (await methods.revoke(ACTOR, pid, first["id"]))["revoked"]
    assert await methods.list(ACTOR, pid) == []
    with pytest.raises(IdempotencyConflict):
        await methods.save(ACTOR, pid, "same", **fields)
