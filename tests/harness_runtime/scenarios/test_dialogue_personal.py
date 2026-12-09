"""V4 dialogue controls through the authenticated API and both stores."""
import asyncio

import pytest

from harness.contracts import (
    Actor, AgentRole, MemoryKind, MemoryStatus, RunLane, Subscription, Task, TaskOrigin, TaskRequest, TaskStatus,
    TriggerType, utcnow,
)
from harness.runtime.models import ScriptedModelAdapter, result_step
from ..fakes import ACTOR, Clock
from ..unit.test_repositories import repos
from .test_dialogue import clients, page, send
from .test_w4_http_ops import response_json
from .test_w6_s4b_memory import setup
from .test_w7_data_transform import upload

pytestmark = pytest.mark.asyncio


async def new(api, path="/conversations", **data):
    return (await response_json(api.post(path, json=data)))["id"]


async def test_pin_pagination_and_delete_revokes_queue_and_artifacts(repos, tmp_path):
    model = ScriptedModelAdapter([result_step("private old answer")])
    clock = Clock(utcnow())
    system = setup(tmp_path, repos, model, clock=clock)
    async with system.lifespan(), clients(system) as (api, same, other):
        project = await new(api, "/projects", name="First")
        cid = await new(api, title="older")
        clock.advance(30)
        newer_project = await new(api, "/projects", name="Newer")
        newer = await new(api, title="newer")
        for path, pinned, newest in [("/conversations", cid, newer), ("/projects", project, newer_project)]:
            assert (await same.put(f"{path}/{pinned}/pin", json={"pinned": True})).status_code == 404
            await response_json(api.put(f"{path}/{pinned}/pin", json={"pinned": True}))
            first = await response_json(api.get(path, params={"limit": 1}))
            assert [row["id"] for row in first["items"]] == [pinned]
            second = await response_json(api.get(path, params={"before": first["before"], "limit": 1}))
            assert [row["id"] for row in second["items"]] == [newest]

        await response_json(send(api, cid, "show the private text", "before-delete"))
        assert (await system.worker().run_once()).status is TaskStatus.SUCCEEDED
        answer = (await page(api, cid))["items"][-1]
        active = await response_json(send(api, cid, "start a claimed turn", "active"))
        queued = await response_json(send(api, cid, "stay queued", "queued"))
        lease = await system.tasks.claim("held", [RunLane.FOREGROUND])
        assert lease.task_id == active["task_id"]
        assert (await other.delete(f"/conversations/{cid}")).status_code == 404
        deleted = await response_json(api.delete(f"/conversations/{cid}"))
        assert deleted == await response_json(api.delete(f"/conversations/{cid}"))
        assert (await repos.tasks.get(ACTOR.scope_id, queued["task_id"])).status is TaskStatus.CANCELLED
        assert (await repos.tasks.get(ACTOR.scope_id, active["task_id"])).status is TaskStatus.CANCELLING
        assert (await system.worker()._run(lease)).status is TaskStatus.CANCELLED
        assert (await api.get(f"/artifacts/{answer['result_ref']}")).status_code == 404
        assert (await api.get(f"/conversations/{cid}/messages")).status_code == 404
        assert (await send(api, cid, "new input", "after-delete")).status_code == 404

        child = await new(api, project_id=project)
        child_task = await response_json(send(api, child, "belongs to the project", "child"))
        await response_json(api.delete(f"/projects/{project}"))
        assert (await repos.tasks.get(ACTOR.scope_id, child_task["task_id"])).status is TaskStatus.CANCELLED
        assert await system.tasks.claim("empty", [RunLane.FOREGROUND]) is None
        assert (await api.get(f"/projects/{project}/sources")).status_code == 404
        assert (await api.get(f"/conversations/{child}")).status_code == 404
        assert (await api.post("/conversations", json={"project_id": project})).status_code == 404
        dara = (await response_json(api.get("/conversations/dara")))["id"]
        assert (await api.delete(f"/conversations/{dara}")).status_code == 409
        assert (await response_json(api.get("/conversations/dara")))["id"] == dara


async def test_project_deletion_rolls_back_cancellation_and_replays_once(repos, tmp_path, monkeypatch):
    model = ScriptedModelAdapter([result_step("old completed answer")])
    system = setup(tmp_path, repos, model)
    async with system.lifespan(), clients(system) as (api, _, other):
        project = await new(api, "/projects", name="Project")
        cid = await new(api, project_id=project)
        await response_json(send(api, cid, "old completed question", "old"))
        assert (await system.worker().run_once()).status is TaskStatus.SUCCEEDED
        result = (await page(api, cid))["items"][-1]["result_ref"]
        subscription = await repos.subscriptions.create(Subscription(
            scope_id=ACTOR.scope_id, owner_id=ACTOR.actor_id, goal="Linked test subscription",
            capability_ref="data_card@1", event_filter={"kind": "test"}, baseline_ref=result))
        original = await response_json(send(api, cid, "queued text to retry", "original"))
        await system.tasks.request_cancel(ACTOR.scope_id, original["task_id"], "cancel the original run")
        retry = await response_json(api.post(
            f"/conversations/{cid}/messages/{original['message_id']}/retry", headers={"Idempotency-Key": "retry"}))
        path = tmp_path / "preview.csv"
        path.touch()
        await upload(api, path, "version", b"seats\n7\n")
        source = await response_json(api.post(f"/projects/{project}/sources", json={"path": str(path)}))
        preview_path = f"/projects/{project}/sources/{source['id']}/preview"
        preview = await response_json(api.post(preview_path, headers={"Idempotency-Key": "preview"}))
        endpoint = f"/projects/{project}"
        assert (await other.delete(endpoint)).status_code == 404

        async with system.dialogue.store.transaction() as tx:
            session = type(tx)
        revoke = session.revoke

        async def interrupt(tx, sub, now):
            await revoke(tx, sub, now)
            raise OSError("injected storage failure after cancellation and revocation")

        ids = [retry["task_id"], preview["task_id"]]
        with monkeypatch.context() as patch:
            patch.setattr(session, "revoke", interrupt)
            assert (await api.delete(endpoint)).status_code == 500
        for task_id in ids:
            assert (await repos.tasks.get(ACTOR.scope_id, task_id)).status is TaskStatus.QUEUED
        assert (await repos.subscriptions.get(ACTOR.scope_id, subscription.id)).status == "active"
        assert (await api.get(endpoint)).status_code == 200
        assert (await api.get(f"/artifacts/{result}")).status_code == 200

        deleted = await response_json(api.delete(endpoint))
        assert deleted == await response_json(api.delete(endpoint))
        for task_id in ids:
            task = await repos.tasks.get(ACTOR.scope_id, task_id)
            assert task.status is TaskStatus.CANCELLED and task.version == 2
        revoked = await repos.subscriptions.get(ACTOR.scope_id, subscription.id)
        assert revoked.status == "revoked" and revoked.version == subscription.version + 1
        assert (await api.get(f"/artifacts/{result}")).status_code == 404
        assert (await api.post(preview_path)).status_code == 404
        assert await system.tasks.claim("no-orphan", [RunLane.FOREGROUND]) is None


async def test_recovery_settles_a_legacy_deleted_queue(repos, tmp_path):
    system = setup(tmp_path, repos, ScriptedModelAdapter())
    async with system.lifespan(), clients(system) as (api, _, __):
        cid = await new(api)
        queued = await response_json(send(api, cid, "queued before previous API stopped", "queued"))
        async with system.dialogue.store.transaction() as tx:
            # A prior backend could commit the tombstone before issuing the cancellation.
            await tx.update("conversations", cid, {"deleted_at": system.clock()})
        assert (await repos.tasks.get(ACTOR.scope_id, queued["task_id"])).status is TaskStatus.QUEUED
        await system.scheduler.tick()
        assert (await repos.tasks.get(ACTOR.scope_id, queued["task_id"])).status is TaskStatus.CANCELLED
        await system.scheduler.tick()
        assert (await repos.tasks.get(ACTOR.scope_id, queued["task_id"])).version == 2


async def test_supplement_is_idempotent_and_serialized_with_claim(repos, tmp_path):
    system = setup(tmp_path, repos, ScriptedModelAdapter())
    async with system.lifespan(), clients(system) as (api, same, _):
        cid = await new(api)
        first = await response_json(send(api, cid, "original input", "original"))
        path = f"/conversations/{cid}/messages/{first['message_id']}/supplement"

        def supplement(client, key, text):
            return client.post(path, headers={"Idempotency-Key": key}, json={"text": text})

        assert (await supplement(same, "amend", "not mine")).status_code == 404
        repeated = await asyncio.gather(*(response_json(supplement(api, "amend", "added exactly once")) for _ in range(2)))
        assert repeated[0] == repeated[1] and repeated[0]["task_id"] == first["task_id"]
        assert (await supplement(api, "amend", "different")).status_code == 409
        assert await response_json(send(api, cid, "original input", "original")) == first
        amended, lease = await asyncio.gather(
            supplement(api, "race", "racing addition"), system.tasks.claim("claim", [RunLane.FOREGROUND]))
        assert amended.status_code in (202, 409)
        if lease is None:
            # PostgreSQL skips the row if the supplement held its lock. The next worker poll claims the revised input.
            lease = await system.tasks.claim("after-amend", [RunLane.FOREGROUND])
        assert lease.task_id == first["task_id"]
        frozen = await system.tasks.get(ACTOR.scope_id, lease.task_id)
        assert frozen.goal.count("added exactly once") == 1
        assert ("racing addition" in frozen.goal) is (amended.status_code == 202)
        assert (await supplement(api, "too-late", "preserved in the client")).status_code == 409
        assert await response_json(supplement(api, "amend", "added exactly once")) == repeated[0]
        next_turn = await response_json(send(api, cid, "preserved in the client", "next"))
        view = await page(api, cid)
        assert view["items"][0]["text"] == frozen.goal
        assert view["items"][-1]["id"] == next_turn["reply_id"] and view["items"][-1]["queue_position"] == 2
        assert await system.tasks.claim("blocked", [RunLane.FOREGROUND]) is None
        await system.tasks.request_cancel(ACTOR.scope_id, lease.task_id, "cleanup")
        await system.worker()._run(lease)
        assert (await system.tasks.claim("next", [RunLane.FOREGROUND])).task_id == next_turn["task_id"]


async def test_retry_keeps_original_goal_and_supplement_receipt(repos, tmp_path):
    system = setup(tmp_path, repos, ScriptedModelAdapter())
    async with system.lifespan(), clients(system) as (api, _, __):
        cid = await new(api)
        turn = await response_json(send(api, cid, "original", "turn"))
        path = f"/conversations/{cid}/messages/{turn['message_id']}"
        receipt = await response_json(api.post(path + "/supplement", json={"text": "once"}, headers={"Idempotency-Key": "a"}))
        await system.tasks.request_cancel(ACTOR.scope_id, turn["task_id"], "cancel original")
        retry = await response_json(api.post(path + "/retry", headers={"Idempotency-Key": "retry"}))
        assert (await api.post(path + "/supplement", json={"text": "change"},
                               headers={"Idempotency-Key": "b"})).status_code == 409
        assert await response_json(api.post(path + "/supplement", json={"text": "once"},
                                           headers={"Idempotency-Key": "a"})) == receipt
        task = await repos.tasks.get(ACTOR.scope_id, retry["task_id"])
        assert task.goal == "original\n\nonce" and task.lease_epoch == 0


async def test_confirming_project_inference_does_not_copy_it_to_chat(repos, tmp_path):
    model = ScriptedModelAdapter([result_step("project source result")])
    system = setup(tmp_path, repos, model)
    async with system.lifespan(), clients(system) as (api, _, __):
        project = await new(api, "/projects", name="Source")
        cid = await new(api, project_id=project)
        turn = await response_json(send(api, cid, "source question", "source"))
        assert (await system.worker().run_once()).status is TaskStatus.SUCCEEDED
        candidate = await system.memory.remember(ACTOR.scope_id, ACTOR.actor_id, MemoryKind.PREFERENCE,
            "project-only-synthetic-marker", status=MemoryStatus.CANDIDATE, summary="Project preference",
            tags=[], source_ref=f"task:{turn['task_id']}", subject_ref=None, expires_at=None)
        confirmed = await response_json(api.post(f"/memories/{candidate.id}/confirm"))
        assert confirmed["status"] == "confirmed"

        def check(ctx):
            assert "project-only-synthetic-marker" not in str(ctx.messages)
            return result_step("Safe personal answer")

        model._script.append(check)
        dara = (await response_json(api.get("/conversations/dara")))["id"]
        await response_json(send(api, dara, "personal question", "personal"))
        assert (await system.worker().run_once()).status is TaskStatus.SUCCEEDED


async def test_personal_preferences_and_actor_pause_are_isolated(repos, tmp_path):
    model = ScriptedModelAdapter()
    system = setup(tmp_path, repos, model)
    async with system.lifespan(), clients(system) as (api, same, other):
        actor = Actor(scope_id=ACTOR.scope_id, actor_id="other-actor")
        await response_json(api.patch("/me", json={"nickname": "Anzu"}))
        assert (await response_json(api.get("/me")))["nickname"] == "Anzu"
        assert (await response_json(same.get("/me")))["nickname"] == ""
        assert (await response_json(other.get("/me")))["nickname"] == ""
        preference = await response_json(api.post("/memories", json={
            "kind": "preference", "text": "prefer synthetic copper diagrams", "summary": "Display copper"}))
        candidate = await response_json(api.post("/memories", json={
            "kind": "preference", "text": "unconfirmed silver preference", "summary": "Maybe silver", "status": "candidate"}))
        await response_json(same.post("/memories", json={
            "kind": "preference", "text": "peer synthetic ivory preferences", "summary": "Ivory"}))
        memory = await response_json(api.get("/me/memory"))
        assert [row["id"] for row in memory["confirmed"]] == [preference["id"]]
        assert [row["id"] for row in memory["candidates"]] == [candidate["id"]]
        assert (await same.get(f"/memories/{preference['id']}")).status_code == 404
        assert (await same.get(f"/artifacts/{preference['content_ref']}")).status_code == 404

        await response_json(api.put("/me/proactive-pause", json={"paused": True}))
        assert (await response_json(api.get("/me")))["proactive_paused"]
        assert not (await response_json(same.get("/me")))["proactive_paused"]
        for who in (ACTOR, actor):
            sub = await repos.subscriptions.create(Subscription(
                scope_id=who.scope_id, owner_id=who.actor_id, goal="Check",
                capability_ref="analysis_watch@1", event_filter={"kind": "test"}))
            origin = TaskOrigin(agent_role=AgentRole.PROACTIVE, run_lane=RunLane.BACKGROUND,
                                agent_profile_ref="proactive@1", trigger_type=TriggerType.SCHEDULE,
                                subscription_id=sub.id)
            task = Task.new(
                TaskRequest(request_key=f"personal-test-{who.actor_id}", goal="Check", capability_ref="analysis_watch@1"),
                who, origin, now=system.clock())
            await repos.tasks.create(task)
        peer = await system.tasks.claim("peer", [RunLane.BACKGROUND])
        assert (await system.tasks.get(actor.scope_id, peer.task_id)).actor_id == actor.actor_id
        assert await system.tasks.claim("paused", [RunLane.BACKGROUND]) is None

        ordinary = await new(api)
        dara = (await response_json(api.get("/conversations/dara")))["id"]

        def enabled(ctx):
            payload = str(ctx.messages)
            assert "copper diagrams" in payload
            assert "silver preference" not in payload and "ivory preferences" not in payload
            return result_step("A synthetic copper diagrams answer")

        for cid in (ordinary, dara):
            model._script.append(enabled)
            await response_json(send(api, cid, "Style for this test?", "voice"))
            assert (await system.worker().run_once()).status is TaskStatus.SUCCEEDED

        def enabled_followup(ctx):
            payload = str(ctx.messages)
            assert "Confirmed personal preferences" in payload
            assert "Earlier ordered turns" in payload and "Style for this test?" in payload
            return result_step("A continued synthetic answer")

        model._script.append(enabled_followup)
        await response_json(send(api, ordinary, "Keep going", "with-memory-followup"))
        assert (await system.worker().run_once()).status is TaskStatus.SUCCEEDED
        inbox_before = await page(api, ordinary)
        await response_json(api.patch("/me", json={"use_memory": False}))

        def disabled(ctx):
            assert "copper diagrams" not in str(ctx.messages)
            return result_step("Generic answer")

        model._script.append(disabled)
        await response_json(send(api, ordinary, "One more", "without-memory"))
        assert (await system.worker().run_once()).status is TaskStatus.SUCCEEDED
        await response_json(api.post(f"/memories/{preference['id']}/forget"))
        invalidated = await page(api, ordinary, after=inbox_before["after"])
        assert any(row["id"] == inbox_before["items"][-1]["id"] and row["status"] == "unavailable"
                   for row in invalidated["items"])
        await response_json(api.put("/me/proactive-pause", json={"paused": False}))
        owner = await system.tasks.claim("resume", [RunLane.BACKGROUND])
        assert (await system.tasks.get(ACTOR.scope_id, owner.task_id)).actor_id == ACTOR.actor_id
