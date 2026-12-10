"""V4 dialogue controls through the authenticated API and both stores."""
import asyncio
from base64 import b64decode, b64encode
from io import BytesIO

import pytest
from PIL import Image, PngImagePlugin

from harness.contracts import (
    Actor, AgentRole, MemoryKind, MemoryStatus, RunLane, Subscription, Task, TaskOrigin, TaskRequest, TaskStatus,
    TriggerType, utcnow,
)
from harness.runtime.models import ScriptedModelAdapter, result_step
from ..fakes import ACTOR, Clock
from ..unit.test_repositories import repos
from .test_dialogue import clients, context_part, page, send
from .test_w4_http_ops import response_json
from .test_w6_s4b_memory import setup
from .test_w7_data_transform import upload

pytestmark = pytest.mark.asyncio


async def new(api, path="/conversations", **data):
    return (await response_json(api.post(path, json=data)))["id"]


async def test_watch_delivery_preferences_are_projected_after_owner_confirmation(repos, tmp_path):
    system = setup(tmp_path, repos, ScriptedModelAdapter())
    async with system.lifespan(), clients(system) as (api, peer, _):
        watch = await repos.subscriptions.create(Subscription(
            scope_id=ACTOR.scope_id, owner_id=ACTOR.actor_id, goal="Inventory",
            capability_ref="analysis_watch@1", event_filter={"kind": "source_changed"},
            quiet_hours=(14, 23), delivery_mode="ask",
        ))
        dara = (await response_json(api.get("/conversations/dara")))["id"]
        path = f"/conversations/{dara}/actions"
        initial, = (await response_json(api.get("/me/watches")))["items"]
        assert initial["id"] == watch.id and initial["quiet_hours"] == [14, 23]
        assert initial["delivery_mode"] == "ask"
        assert not (await response_json(peer.get("/me/watches")))["items"]

        for hours, mode in (([15, 0], "digest"), ([0, 0], "silent")):
            request = {"subscription_id": watch.id, "operation": "preferences",
                       "preferences": {"quiet_hours": hours, "delivery_mode": mode}}
            proposal = await response_json(api.post(path, json=request))
            assert (await response_json(api.get("/me/watches")))["items"] == [initial]
            confirm = {"token": proposal["confirmation_token"]}
            assert (await peer.post(path + "/confirm", json=confirm)).status_code == 404
            saved = await response_json(api.post(path + "/confirm", json=confirm))
            assert saved["version"] == initial["version"] + 1
            initial, = (await response_json(api.get("/me/watches")))["items"]
            assert initial["quiet_hours"] == hours and initial["delivery_mode"] == mode


async def test_profile_avatar_is_private_normalized_and_resettable(repos, tmp_path):
    original = BytesIO()
    metadata = PngImagePlugin.PngInfo()
    metadata.add_text("Comment", "removed on save")
    Image.new("RGBA", (300, 180), (48, 124, 180, 160)).save(original, format="PNG", pnginfo=metadata)
    uri = "data:image/png;base64," + b64encode(original.getvalue()).decode("ascii")
    system = setup(tmp_path, repos, ScriptedModelAdapter())

    async with system.lifespan(), clients(system) as (api, same_scope, other_scope):
        assert (await response_json(api.get("/me")))["avatar"] is None
        saved = await response_json(api.patch("/me", json={"avatar": uri, "nickname": "Anzu"}))
        assert saved["avatar"] != uri
        header, encoded = saved["avatar"].split(",", 1)
        assert header == "data:image/png;base64"
        with Image.open(BytesIO(b64decode(encoded))) as avatar:
            assert avatar.size == (128, 128)
            assert "Comment" not in avatar.info
            assert avatar.getpixel((57, 58)) == pytest.approx((48, 124, 180, 160), abs=1)

        assert (await response_json(same_scope.get("/me")))["avatar"] is None
        assert (await response_json(other_scope.get("/me")))["avatar"] is None
        assert (await same_scope.patch("/me", json={"actor_id": ACTOR.actor_id, "avatar": uri})).status_code == 400

        for invalid in ("data:image/png;base64,notAnImage", uri.replace("/png", "/jpeg"),
                        "data:image/svg+xml;base64,PHN2Zz4K", "https://example.com/avatar.png"):
            response = await api.patch("/me", json={"avatar": invalid, "nickname": "unsaved"})
            assert response.status_code == 400
        assert await response_json(api.get("/me")) == saved

        updated = await response_json(api.patch("/me", json={"nickname": "Azure", "use_memory": False}))
        assert updated["avatar"] == saved["avatar"]
        reset = await response_json(api.patch("/me", json={"avatar": None}))
        assert reset["avatar"] is None and reset["nickname"] == "Azure" and not reset["use_memory"]
        assert (await response_json(api.get("/me")))["avatar"] is None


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


async def test_recent_conversation_rename_and_read_markers_are_owner_only(repos, tmp_path):
    system = setup(tmp_path, repos, ScriptedModelAdapter())
    async with system.lifespan(), clients(system) as (api, same, other):
        cid = await new(api)
        path = f"/conversations/{cid}"
        initial = await response_json(api.get(path))
        assert not initial["unread"]
        assert (await same.patch(path, json={"title": "另一个账号"})).status_code == 404
        renamed = await response_json(api.patch(path, json={"title": " 重命名 "}))
        assert renamed["title"] == "重命名"
        assert renamed["activity_at"] == initial["activity_at"]

        for peer in (same, other):
            assert (await peer.put(path + "/unread", json={"unread": True})).status_code == 404
        marked = await response_json(api.put(path + "/unread", json={"unread": True}))
        assert marked["unread"] and marked["activity_at"] == initial["activity_at"]
        assert await response_json(api.put(path + "/unread", json={"unread": True})) == marked
        await page(api, cid)
        assert (await response_json(api.get(path)))["unread"]
        assert (await response_json(api.get("/conversations")))["items"][0]["unread"]
        assert not (await response_json(api.put(path + "/unread", json={"unread": False})))["unread"]
        assert not (await response_json(api.get("/conversations")))["items"][0]["unread"]

        dara = await response_json(api.get("/conversations/dara"))
        assert "unread" not in dara
        assert (await api.put(f"/conversations/{dara['id']}/unread", json={"unread": True})).status_code == 409
        assert (await api.patch(f"/conversations/{dara['id']}", json={"title": "a" * 49})).status_code == 400
        assert (await response_json(api.get("/conversations/dara")))["new_reminders"] == dara["new_reminders"]


async def test_recent_conversation_moves_owner_text_history_out_of_and_between_projects(repos, tmp_path):
    model = ScriptedModelAdapter([result_step("已完成")])
    system = setup(tmp_path, repos, model)
    async with system.lifespan(), clients(system) as (api, same, other):
        cid = await new(api, title="可移动对话")
        path = f"/conversations/{cid}"
        own_project = await new(api, "/projects", name="我的项目")
        another_project = await new(api, "/projects", name="第二个项目")
        foreign_projects = [await new(peer, "/projects", name="其他账号项目") for peer in (same, other)]
        pending = await response_json(send(api, cid, "保留内容", "text"))
        assert (await api.put(path + "/project", json={"project_id": own_project})).status_code == 409
        lease = await system.tasks.claim("move-fixture", [RunLane.FOREGROUND])
        assert lease.task_id == pending["task_id"]
        assert (await api.put(path + "/project", json={"project_id": own_project})).status_code == 409
        assert (await system.worker()._run(lease)).status is TaskStatus.SUCCEEDED
        for peer, foreign_project in zip((same, other), foreign_projects):
            assert (await peer.put(path + "/project", json={"project_id": foreign_project})).status_code == 404
            assert (await api.put(path + "/project", json={"project_id": foreign_project})).status_code == 404

        await response_json(api.put(path + "/pin", json={"pinned": True}))
        await response_json(api.put(path + "/unread", json={"unread": True}))
        moved = await response_json(api.put(path + "/project", json={"project_id": own_project}))
        assert (moved["kind"], moved["project_id"], moved["pinned"], moved["unread"]) == ("project", own_project, True, True)
        assert await response_json(api.put(path + "/project", json={"project_id": own_project})) == moved
        assert (await page(api, cid))["items"][-1]["text"] == "已完成"
        assert [row["id"] for row in (await response_json(api.get("/conversations", params={"project_id": own_project})))["items"]] == [cid]

        await response_json(api.patch(path, json={"archived": True}))
        assert (await api.put(path + "/project", json={"project_id": another_project})).status_code == 409
        await response_json(api.patch(path, json={"archived": False}))
        assert (await response_json(api.put(path + "/project", json={"project_id": another_project})))["project_id"] == another_project
        assert not (await response_json(api.get("/conversations", params={"project_id": own_project})))["items"]
        detached = await response_json(api.put(path + "/project", json={"project_id": None}))
        assert (detached["kind"], detached["project_id"]) == ("ordinary", None)
        dara = await response_json(api.get("/conversations/dara"))
        assert (await api.put(f"/conversations/{dara['id']}/project", json={"project_id": own_project})).status_code == 409


async def test_recent_conversation_project_move_rejects_bound_resources(repos, tmp_path):
    system = setup(tmp_path, repos, ScriptedModelAdapter([result_step("已记录")]))
    async with system.lifespan(), clients(system) as (api, _, __):
        project = await new(api, "/projects", name="项目")
        has_attachment = await new(api)
        path = f"/conversations/{has_attachment}"
        assert (await api.post(path + "/attachments", params={"filename": "sample.csv"},
                               headers={"Idempotency-Key": "upload"}, content=b"qty\n2\n")).status_code == 201
        response = await api.put(path + "/project", json={"project_id": project})
        assert response.status_code == 409
        assert (await response_json(api.get(path)))["project_id"] is None

        source = await response_json(api.post(f"/projects/{project}/uploads", params={"filename": "input.csv"},
                                              headers={"Idempotency-Key": "source"}, content=b"qty\n2\n"))
        has_source = await new(api, project_id=project)
        selected = await response_json(send(api, has_source, "整理", "source-turn",
                                            mode="transform", source_ids=[source["source_id"]]))
        await system.tasks.request_cancel(ACTOR.scope_id, selected["task_id"], "fixture complete")
        endpoint = f"/conversations/{has_source}"
        assert (await api.put(endpoint + "/project", json={"project_id": None})).status_code == 409
        assert (await response_json(api.get(endpoint)))["project_id"] == project

        linked = await new(api)
        await response_json(send(api, linked, "旧内容", "linked"))
        assert (await system.worker().run_once()).status is TaskStatus.SUCCEEDED
        result = (await page(api, linked))["items"][-1]["result_ref"]
        await repos.subscriptions.create(Subscription(
            scope_id=ACTOR.scope_id, owner_id=ACTOR.actor_id, goal="原有关联",
            capability_ref="data_card@1", event_filter={"kind": "test"}, baseline_ref=result,
        ))
        assert (await api.put(f"/conversations/{linked}/project", json={"project_id": project})).status_code == 409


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
            payload = context_part(ctx)
            assert payload["preferences"] and "Style for this test?" in str(payload["recent_turns"])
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
