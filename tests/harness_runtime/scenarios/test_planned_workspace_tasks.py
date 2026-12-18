"""Planned workspace input stays out of the worker queue until local consent."""

import asyncio
from datetime import timedelta
import json

import pytest

from harness.app import build_system
from harness.config import HarnessConfig
from harness.contracts import TaskStatus, utcnow
from harness.runtime.models import ScriptedModelAdapter, result_step
from harness.storage.runtime_controls import actor_pause_key
from scripts.harness.remote_folder_bridge import create_bridge

from ..fakes import ACTOR, Clock
from ..unit.test_repositories import repos
from .folder_bridge_fixture import Chooser, Wire, bound_socket
from .test_local_folder_bridge import _connect, _open, _selection
from .test_local_session_bridge import _json_ok
from .test_remote_local_folder_bridge import browser, build_files, credentials, listening

pytestmark = pytest.mark.asyncio


async def test_planned_wait_is_deduplicated_and_resumes_same_pinned_text(repos, tmp_path):
    clock = Clock(utcnow())
    auth, tokens = credentials()
    web, folder = build_files(tmp_path)
    model = ScriptedModelAdapter([result_step("Checked the approved plan input.")])
    system = build_system(
        HarnessConfig(artifact_root=tmp_path / "server", remote_local_folders=True, planned_workspace_tasks=True),
        model, repos=repos, clock=clock, policy_spec={
            "users": {ACTOR.scope_id: {"main": {"paths": [str(tmp_path)]}}},
            "features": {ACTOR.scope_id: {"local_devices": True, "workspace_evidence": True, "workspace_wait": True}},
        },
    )
    from harness.api.app import create_app

    async with system.lifespan():
        with bound_socket() as srv, bound_socket() as local:
            wire = Wire(create_app(system, auth))
            async with listening(wire, srv) as upstream:
                origin = f"http://127.0.0.1:{local.getsockname()[1]}"
                bridge = create_bridge(upstream, ACTOR, tmp_path / "private", origin, web, chooser=Chooser(folder), clock=clock)
                async with listening(bridge, local), browser(origin, tokens[0]) as api:
                    await _connect(api)
                    opened = await _json_ok(_open(api, await _selection(api), "open-folder"))
                    project = opened["project"]["id"]
                    conv = await api.post("/conversations", json={"project_id": project, "title": "Original place"})
                    assert conv.status_code == 201, conv.text
                    cid = conv.json()["id"]
                    prefix = f"/projects/{project}/local-folder"
                    picked = await _json_ok(api.get(prefix + "/preview", params={"path": "测试.md"}))
                    assert await _json_ok(api.get(prefix + "/plans")) == {"available": True, "max_bytes": 4096}
                    create = {"path": "测试.md", "version": picked["version"], "conversation_id": cid, "name": "Check",
                              "instruction": "Summarize the approved notes",
                              "at": (clock() + timedelta(minutes=1)).isoformat(), "confirm": True}
                    headers = {"Idempotency-Key": "plan-a"}
                    pause = actor_pause_key(ACTOR.scope_id, ACTOR.actor_id)
                    await repos.events.set_pause(pause, True, clock())
                    assert (await api.post(prefix + "/plans", json=create, headers=headers)).status_code == 409
                    await repos.events.set_pause(pause, False, clock())
                    wire.drop_once.add(("POST", "/me/scheduled-tasks"))
                    assert (await api.post(prefix + "/plans", json=create, headers=headers)).status_code == 503
                    # The original approval can be reconciled after a lost HTTP
                    # response even when the installation now sees new bytes.
                    original = (folder / "测试.md").read_bytes()
                    changed = folder / "测试.md"
                    changed.write_text("external update", encoding="utf-8")
                    saved = await _json_ok(api.post(prefix + "/plans", json=create, headers=headers))
                    assert await _json_ok(api.post(prefix + "/plans", json=create, headers=headers)) == saved
                    assert (await api.post(prefix + "/plans", json=create | {"name": "changed"}, headers=headers)).status_code == 409
                    clock.advance(61)
                    await asyncio.gather(system.scheduler.scheduled_tasks.tick(), system.scheduler.scheduled_tasks.tick())
                    plan = saved["id"]
                    async with repos.dialogue.transaction() as tx:
                        rules = await tx.rows("scheduled_rules", {})
                        durable = json.dumps(rules, ensure_ascii=False, default=str)
                        assert len(rules) == 1 and "测试.md" not in durable and picked["text"] not in durable
                        assert await tx.rows("runs", {}) == []
                    runs = (await _json_ok(api.get(f"/me/scheduled-tasks/{plan}/runs")))["items"]
                    assert len(runs) == 1 and runs[0]["status"] == "waiting_local"
                    assert str(runs[0]["scheduled_at"]) == saved["next_run_at"]
                    wait = runs[0]["workspace_wait"]["wait_id"]
                    resume = prefix + f"/plans/{wait}/resume"
                    assert (await api.post(resume, json={"confirm": False})).status_code == 400
                    assert (await api.post(resume, json={"confirm": True})).status_code == 409
                    async with repos.dialogue.transaction() as tx:
                        assert await tx.rows("runs", {}) == []
                    # Remint a new plan after changing the local bytes. The old
                    # wait is explicitly cancelled before the next occurrence.
                    cancelled = await api.delete(f"/conversations/{cid}/workspace-waits/{wait}")
                    assert cancelled.status_code == 200, cancelled.text
                    listing = (await _json_ok(api.get("/me/scheduled-tasks")))["items"]
                    assert next(rule for rule in listing if rule["id"] == plan)["last_status"] == "cancelled"
                    assert (await api.patch(f"/me/scheduled-tasks/{plan}", json={
                        "schedule": {"kind": "once", "timezone": "UTC",
                                     "at": (clock() + timedelta(minutes=2)).isoformat()},
                    })).status_code == 409
                    current = await _json_ok(api.get(prefix + "/preview", params={"path": "测试.md"}))
                    assert current["text"] != original.decode()
                    new = await _json_ok(api.post(prefix + "/plans", headers={"Idempotency-Key": "plan-b"}, json=create | {
                        "version": current["version"], "at": (clock() + timedelta(minutes=1)).isoformat(),
                    }))
                    clock.advance(61)
                    await system.scheduler.scheduled_tasks.tick()
                    second = (await _json_ok(api.get(f"/me/scheduled-tasks/{new['id']}/runs")))["items"][0]
                    wait = second["workspace_wait"]["wait_id"]
                    resume = prefix + f"/plans/{wait}/resume"
                    await repos.events.set_pause(pause, True, clock())
                    assert (await api.post(resume, json={"confirm": True})).status_code == 409
                    await repos.events.set_pause(pause, False, clock())
                    a, b = await asyncio.gather(*(api.post(resume, json={"confirm": True}) for _ in range(2)))
                    assert a.status_code == b.status_code == 200, (a.text, b.text)
                    assert a.json() == b.json() and a.json()["task_id"]
                    assert a.json()["reply_id"] == f"{wait}:assistant"
                    async with repos.dialogue.transaction() as tx:
                        assert len(await tx.rows("runs", {})) == 1
                        evidence, = await tx.rows("workspace_evidence", {})
                    assert evidence["fragments"][0]["path"] == "已确认计划文件.md"
                    assert evidence["fragments"][0]["text"] == current["text"]
                    result = await system.worker().run_once()
                    assert result is not None and result.status is TaskStatus.SUCCEEDED
                    messages = await _json_ok(api.get(f"/conversations/{cid}/messages"))
                    assert "Checked the approved plan input." in json.dumps(messages)
                    # Simulate reopening with local plan creation/scheduling
                    # disabled, while keeping the original dialogue data live.
                    system.scheduled_tasks.workspace_waits = None
                    listing = (await _json_ok(api.get("/me/scheduled-tasks")))["items"]
                    assert next(rule for rule in listing if rule["id"] == new["id"])["last_status"] == "submitted"
                    assert (await _json_ok(api.get(f"/me/scheduled-tasks/{new['id']}/runs")))["items"][0]["status"] == "submitted"
                    assert (await api.get(prefix + "/plans")).status_code == 404
                    system.scheduled_tasks.workspace_waits = system.dialogue.workspace_waits
                    await system.local_devices.revoke_device(ACTOR, opened["binding"]["device_id"])
                    assert (await api.post(resume, json={"confirm": True})).status_code == 409


async def test_planned_wait_recovers_lost_creation_without_repeating_create(repos, tmp_path):
    from harness.api.app import create_app

    clock = Clock(utcnow())
    auth, tokens = credentials()
    web, folder = build_files(tmp_path)
    private = tmp_path / "state"
    system = build_system(
        HarnessConfig(artifact_root=tmp_path / "server", remote_local_folders=True, planned_workspace_tasks=True),
        ScriptedModelAdapter([result_step("Reviewed the reconnected plan.")]), repos=repos, clock=clock, policy_spec={
            "users": {ACTOR.scope_id: {"main": {"paths": [str(tmp_path)]}}},
            "features": {ACTOR.scope_id: {"local_devices": True, "workspace_evidence": True, "workspace_wait": True}},
        },
    )
    async with system.lifespan():
        with bound_socket() as srv:
            wire = Wire(create_app(system, auth))
            async with listening(wire, srv) as upstream:
                with bound_socket() as first:
                    origin = f"http://127.0.0.1:{first.getsockname()[1]}"
                    app = create_bridge(upstream, ACTOR, private, origin, web, chooser=Chooser(folder), clock=clock)
                    async with listening(app, first), browser(origin, tokens[0]) as api:
                        await _connect(api)
                        opened = await _json_ok(_open(api, await _selection(api), "original-project"))
                        project = opened["project"]["id"]
                        conversation = await api.post("/conversations", json={"project_id": project, "title": "Restored project"})
                        assert conversation.status_code == 201, conversation.text
                        cid = conversation.json()["id"]
                        prefix = f"/projects/{project}/local-folder"
                        picked = await _json_ok(api.get(prefix + "/preview", params={"path": "测试.md"}))
                        wire.drop_once.add(("POST", "/me/scheduled-tasks"))
                        dropped = await api.post(prefix + "/plans", headers={"Idempotency-Key": "lost-no-resubmit"}, json={
                            "path": "测试.md", "version": picked["version"], "conversation_id": cid,
                            "name": "Restore receipt", "instruction": "Review the approved file",
                            "at": (clock() + timedelta(minutes=1)).isoformat(), "confirm": True,
                        })
                        assert dropped.status_code == 503
                        rule, = (await _json_ok(api.get("/me/scheduled-tasks")))["items"]
                        assert ("POST", "/me/scheduled-tasks/local-receipt") not in wire.calls
                clock.advance(61)
                await system.scheduler.scheduled_tasks.tick()
                with bound_socket() as restarted:
                    origin = f"http://127.0.0.1:{restarted.getsockname()[1]}"
                    app = create_bridge(upstream, ACTOR, private, origin, web, chooser=Chooser(), clock=clock)
                    async with listening(app, restarted), browser(origin, tokens[0]) as api:
                        await _connect(api)
                        occurrence, = (await _json_ok(api.get(f"/me/scheduled-tasks/{rule['id']}/runs")))["items"]
                        wait = occurrence["workspace_wait"]["wait_id"]
                        resume = prefix + f"/plans/{wait}/resume"
                        system.scheduled_tasks.workspace_waits = None
                        assert (await api.post(resume, json={"confirm": True})).status_code == 404
                        assert ("POST", "/me/scheduled-tasks/local-receipt") not in wire.calls
                        system.scheduled_tasks.workspace_waits = system.dialogue.workspace_waits
                        receipt = await _json_ok(api.post(resume, json={"confirm": True}))
                        assert receipt["reply_id"] == f"{wait}:assistant" and receipt["task_id"]
                        assert await _json_ok(api.post(resume, json={"confirm": True})) == receipt
                        assert wire.calls.count(("POST", "/me/scheduled-tasks")) == 1
                        assert wire.calls.count(("POST", "/me/scheduled-tasks/local-receipt")) == 1
                        completion = await system.worker().run_once()
                        assert completion is not None and completion.status is TaskStatus.SUCCEEDED
                        await system.local_devices.revoke_device(ACTOR, opened["binding"]["device_id"])
                        assert (await api.post(resume, json={"confirm": True})).status_code == 409
