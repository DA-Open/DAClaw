"""Table selection is checked at real HTTP admission on both repositories."""
import asyncio

import pytest

from harness.contracts import EventType
from harness.runtime.models import ScriptedModelAdapter
from ..fakes import ACTOR
from ..unit.test_repositories import repos  # noqa: F401
from .test_data_workflow_reuse import analyze
from .test_dialogue import clients
from .test_v4_data_workflows import project_source
from .test_w4_http_ops import response_json
from .test_w6_s4b_memory import setup
from .test_w7_data_transform import pipeline, upload


pytestmark = pytest.mark.asyncio


async def source_revision(api, project, source):
    listing = await response_json(api.get(f"/projects/{project}/sources"))
    return next(item["revision"] for item in listing["items"] if item["id"] == source)


async def admissions(repos_):
    return {event.task_id for event in await repos_.events.list(ACTOR.scope_id) if event.type == EventType.TASK_CREATED}


def conflict(response, code="version_conflict"):
    assert response.status_code == 409 and response.json()["error_code"] == code, response.text


@pytest.mark.parametrize("workflow", [False, True], ids=["analysis", "de-da"])
async def test_preview_select_publish_aba_and_original_receipt(repos, tmp_path, workflow):
    path = tmp_path / "seats.csv"
    path.touch()
    system = setup(tmp_path, repos, ScriptedModelAdapter())
    async with system.lifespan(), clients(system) as (api, same_scope, other_scope):
        project, cid, source = await project_source(api, path)
        assert (await response_json(api.get("/dialogue/skills")))["table_input_revisions"] == 1
        preview = await response_json(api.post(f"/projects/{project}/sources/{source}/preview"))
        first = await source_revision(api, project, source)
        assert first == preview["revision"]
        assert (await system.worker().run_once()).status.value == "succeeded"
        base = f"/conversations/{cid}/" + ("data-workflows" if workflow else "messages")
        values = {"transform": "整理席位", "analysis": "统计席位"} if workflow else {"text": "统计席位", "mode": "analysis"}
        values |= {"source_ids": [source]}
        expected = values | {"expected_revisions": {source: first}}
        before = await admissions(repos)
        second = await upload(api, path, "v2", b"seats\n4\n34\n")
        conflict(await api.post(base, headers={"Idempotency-Key": "stale"}, json=expected))
        assert await admissions(repos) == before
        third = await upload(api, path, "restore-v1-bytes", b"seats\n2\n7\n")
        current = await source_revision(api, project, source)
        assert current > second["revision"] > first and current == third["revision"]
        conflict(await api.post(base, headers={"Idempotency-Key": "stale"}, json=expected))
        for bad in ({}, {"source_other": current}, {source: current, "source_other": current}, {source: str(current)},
                    {source: True}, {source: 0}):
            response = await api.post(base, headers={"Idempotency-Key": "bad"}, json=values | {"expected_revisions": bad})
            assert response.status_code == 400, response.text
        assert await admissions(repos) == before
        accepted_input = values | {"expected_revisions": {source: current}}
        recorded = await response_json(api.post(base, headers={"Idempotency-Key": "accepted"}, json=accepted_input))
        task_id = recorded["transform_task_id" if workflow else "task_id"]
        assert await admissions(repos) == before | {task_id}
        entry = await system.dialogue.store.run_entry(task_id)
        pin, = entry["body"]["selected"]
        assert (pin["id"], pin["revision"], pin["event"], pin["sha256"]) == (
            source, current, third["event_id"], third["sha256"],
        )
        updated = await upload(api, path, "v4", b"seats\n40\n")
        repeated = await response_json(api.post(base, headers={"Idempotency-Key": "accepted"}, json=accepted_input))
        assert repeated["transform_task_id" if workflow else "task_id"] == task_id
        conflict(await api.post(base, headers={"Idempotency-Key": "accepted"},
                                json=values | {"expected_revisions": {source: updated["revision"]}}), "idempotency_conflict")
        for foreign in (same_scope, other_scope):
            assert (await foreign.post(base, headers={"Idempotency-Key": "accepted"}, json=accepted_input)).status_code == 404
        await response_json(api.delete(f"/projects/{project}/sources/{source}"))
        for key in ("accepted", "after-revocation"):
            assert (await api.post(base, headers={"Idempotency-Key": key}, json=accepted_input)).status_code == 404
        assert await admissions(repos) == before | {task_id}


async def test_no_cross_table_versions_and_no_enqueue_after_concurrent_publish(repos, tmp_path, monkeypatch):
    path = tmp_path / "base.csv"
    other = tmp_path / "other.csv"
    for file in (path, other):
        file.touch()
    system = setup(tmp_path, repos, ScriptedModelAdapter())
    async with system.lifespan(), clients(system) as (api, _, __):
        project, cid, source = await project_source(api, path)
        await upload(api, other, "other", b"seats\n5\n9\n")
        extra = (await response_json(api.post(f"/projects/{project}/sources", json={"path": str(other)})))["id"]
        versions = {sid: await source_revision(api, project, sid) for sid in (source, extra)}
        base = f"/conversations/{cid}/messages"
        values = {"text": "比较两张表", "mode": "analysis", "source_ids": [source, extra]}
        wrong = {source: versions[extra], extra: versions[source]}
        before = await admissions(repos)
        conflict(await api.post(base, headers={"Idempotency-Key": "wrong"}, json=values | {"expected_revisions": wrong}))

        prepare = system.dialogue.prepare
        task_ready, may_accept = asyncio.Event(), asyncio.Event()

        async def block_after_prepare(*args, **kw):
            task = await prepare(*args, **kw)
            task_ready.set()
            await may_accept.wait()
            return task

        monkeypatch.setattr(system.dialogue, "prepare", block_after_prepare)
        request = asyncio.create_task(api.post(base, headers={"Idempotency-Key": "racing"},
                                               json=values | {"expected_revisions": versions}))
        try:
            await asyncio.wait_for(task_ready.wait(), 10)
            await upload(api, other, "concurrent", b"seats\n15\n24\n")
        finally:
            may_accept.set()
            response = await request
        conflict(response)
        assert await admissions(repos) == before
        page = await response_json(api.get(base))
        assert not page["items"]


async def test_verified_workflow_and_explicit_reuse_obey_original_choice(repos, tmp_path):
    path = tmp_path / "workflow.csv"
    path.touch()
    model = ScriptedModelAdapter()
    system = setup(tmp_path, repos, model)
    async with system.lifespan(), clients(system) as (api, _, __):
        project, cid, source = await project_source(api, path)
        await upload(api, path, "38", b"seats\n10\n28\n")
        revision = await source_revision(api, project, source)
        base = f"/conversations/{cid}"
        run = await response_json(api.post(base + "/data-workflows", headers={"Idempotency-Key": "original"}, json={
            "transform": "整理席位", "analysis": "统计席位", "source_ids": [source],
            "expected_revisions": {source: revision},
        }))
        await analyze(system, model, api, cid, run["id"], pipeline(path))
        text = "重新分析之前的一份数据"
        candidates = await response_json(api.post(base + "/messages", params={"include_input_revisions": True},
                                                 headers={"Idempotency-Key": "choose"}, json={"text": text}))
        choice, = candidates["reuse_candidates"]
        expected = {"text": text, "reply_to": choice["message_id"], "expected_revisions": choice["expected_revisions"]}
        assert choice["expected_revisions"] == {source: revision}
        before = await admissions(repos)
        endpoint = base + "/data-workflows/reuse"
        accepted = await response_json(api.post(endpoint, headers={"Idempotency-Key": "again"}, json=expected))
        assert await admissions(repos) == before | {accepted["transform_task_id"]}
        await upload(api, path, "newer", b"seats\n12\n28\n")
        returned = await response_json(api.post(endpoint, headers={"Idempotency-Key": "again"}, json=expected))
        assert returned["id"] == accepted["id"]
        conflict(await api.post(endpoint, headers={"Idempotency-Key": "after-change"}, json=expected))
        assert await admissions(repos) == before | {accepted["transform_task_id"]}
        await response_json(api.delete(f"/projects/{project}/sources/{source}"))
        assert (await api.post(endpoint, headers={"Idempotency-Key": "again"}, json=expected)).status_code == 404


async def test_tabular_conversation_attachment_uses_upload_receipt_revision(repos, tmp_path):
    system = setup(tmp_path, repos, ScriptedModelAdapter())
    async with system.lifespan(), clients(system) as (api, _, __):
        cid = (await response_json(api.get("/conversations/dara")))["id"]
        base = f"/conversations/{cid}"
        file = await response_json(api.post(base + "/attachments", params={"filename": "seats.csv"},
                                            headers={"Idempotency-Key": "file"}, content=b"seats\n20\n"))
        admission = await response_json(api.post(base + "/messages", headers={"Idempotency-Key": "bound"}, json={
            "text": "统计席位", "mode": "analysis", "attachment_ids": [file["id"]],
            "expected_revisions": {file["id"]: file["revision"]},
        }))
        entry = await system.dialogue.store.run_entry(admission["task_id"])
        pin, = entry["body"]["selected"]
        assert (pin["id"], pin["revision"], pin["sha256"]) == (file["id"], file["revision"], file["digest"])
