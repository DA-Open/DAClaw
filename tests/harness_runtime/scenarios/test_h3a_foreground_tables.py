"""The foreground table contract does not grant background authority."""

import pytest

from harness.contracts import AgentRole, TaskStatus
from harness.runtime.models import ScriptedModelAdapter, tool_step

from ..fakes import ACTOR
from ..unit.test_repositories import repos
from .test_data_analysis_end_to_end import query_refs, tool_texts
from .test_dialogue import clients, response_json, send, setup
from .test_dialogue_attachments import pilot_paths
from .test_w5_da1_analysis import annotated, outlet, published_archive, query_rows
from .test_w6_s4b_memory import result, write
from .test_w7_data_transform import pipeline, submit


pytestmark = pytest.mark.asyncio

CSV = b"seats\n28\n39\n"
UPLOAD = {"params": {"filename": "seats.csv"}, "headers": {"Idempotency-Key": "initial"}, "content": CSV}


def analysis_steps(path, expected=67):
    def answer(context):
        refs = query_refs(context)
        assert len(refs) == 1, tool_texts(context)
        ref, = refs
        value = str(expected)
        assert query_rows(context, ref) == [["2030-04", value]]
        return write("合计 " + annotated(value, outlet("seats", ref, "seats", 0, "2030-04")))

    return [
        tool_step(("data.connect", {"path": str(path), "name": "capacity"})),
        tool_step(("data.query", {"sql": "SELECT '2030-04' AS period, SUM(seats)::BIGINT AS seats FROM capacity"})),
        answer, lambda ctx: result(ctx, "recompute"),
    ]


async def test_main_only_conversation_upload_preview_and_analysis(repos, tmp_path):
    model = ScriptedModelAdapter()
    system = setup(tmp_path, repos, model, paths=pilot_paths(tmp_path))
    system.policy.users[ACTOR.scope_id].pop(AgentRole.PROACTIVE)
    async with system.lifespan(), clients(system) as (api, peer, _):
        capabilities = await response_json(api.get("/dialogue/skills"))
        assert capabilities["foreground_tables"]["uploads"] == 1
        cid = (await response_json(api.post("/conversations", json={})))["id"]
        base = f"/conversations/{cid}/attachments"
        assert (await api.post(base, **UPLOAD)).status_code == 404
        new = "/foreground" + base
        assert (await peer.post(new, **UPLOAD)).status_code == 404
        assert (await api.post(new, **(UPLOAD | {"params": {"filename": "image.png"}}))).status_code == 400
        attached = await response_json(api.post(new, **UPLOAD))
        assert await response_json(api.post(new, **UPLOAD)) == attached
        assert (await api.post(new, **(UPLOAD | {"content": b"seats\n0\n"}))).status_code == 409
        row = await system.dialogue.store.lookup("attachments", attached["id"])
        event = await repos.subscriptions.event(ACTOR.scope_id, row["event"])
        assert event.payload["foreground_upload"] is True
        assert (await peer.get(base + "/" + attached["id"])).status_code == 404
        assert await response_json(api.get(base + "/" + attached["id"])) == attached

        preview = await response_json(api.post(base + "/" + attached["id"] + "/preview"))
        preview_run = await system.worker().run_once()
        assert preview_run.task_id == preview["task_id"] and preview_run.status is TaskStatus.SUCCEEDED
        assert (await response_json(api.get("/artifacts/" + preview_run.result_ref)))["rows"] == [["28"], ["39"]]

        model._script.extend(analysis_steps(row["logical"]))
        requested = await response_json(send(api, cid, "交接座位数", "table-total",
                                             mode="analysis", attachment_ids=[attached["id"]]))
        finished = await system.worker().run_once()
        assert finished.task_id == requested["task_id"] and finished.status is TaskStatus.SUCCEEDED, finished.error
        assert await response_json(api.get("/subscriptions")) == []
        assert await repos.subscriptions.list_for_scope(ACTOR.scope_id) == []
        timeline = await response_json(api.get(f"/conversations/{cid}/messages"))
        assert next(item for item in timeline["items"] if item["id"] == requested["reply_id"])["text"] == "合计 67"
        assert (await api.get("/artifacts/" + finished.result_ref)).status_code == 200
        assert (await api.get(f"/conversations/{cid}/export")).status_code == 200
        await response_json(api.delete(f"/conversations/{cid}"))
        assert (await api.get(base + "/" + attached["id"])).status_code == 404
        assert (await api.get("/artifacts/" + finished.result_ref)).status_code == 404
        dara = (await response_json(api.get("/conversations/dara")))["id"]
        dara_upload = await response_json(api.post(f"/foreground/conversations/{dara}/attachments", **UPLOAD))
        await response_json(api.post(f"/conversations/{dara}/clear"))
        assert (await api.get(f"/conversations/{dara}/attachments/{dara_upload['id']}")).status_code == 404


async def test_main_only_project_transform_continuation_and_watch_boundary(repos, tmp_path, monkeypatch):
    model = ScriptedModelAdapter()
    system = setup(tmp_path, repos, model, paths=pilot_paths(tmp_path))
    grants = system.policy.users[ACTOR.scope_id]
    proactive = grants.pop(AgentRole.PROACTIVE)
    transform = system.dialogue.transform
    sandbox = transform._sandbox

    async def check_parser_plan(request, call):
        from harness.personal.transform import TransformService

        isolated = TransformService(repos, system.artifacts, transform.versions)
        task, args = await isolated.authorized_action(call.scope_id, call.task_id, call.attempt_id, call.action_id)
        rebuilt, _, _ = await isolated.plan(task, args)
        assert rebuilt == request
        return await sandbox(request, call)

    monkeypatch.setattr(transform, "_sandbox", check_parser_plan)
    async with system.lifespan(), clients(system) as (api, peer, _):
        project = (await response_json(api.post("/projects", json={"name": "Workspaces"})))["id"]
        cid = (await response_json(api.post("/conversations", json={"project_id": project})))["id"]
        assert (await api.post(f"/projects/{project}/uploads", **UPLOAD)).status_code == 404
        uploaded = await response_json(api.post(f"/foreground/projects/{project}/uploads", **UPLOAD))
        source_id = uploaded["source_id"]
        url = f"/projects/{project}/sources"
        [source] = (await response_json(api.get(url)))["items"]
        assert source["available"] and source["id"] == source_id and source["revision"] == uploaded["revision"]
        assert (await peer.post(url + f"/{source_id}/preview")).status_code == 404
        assert (await response_json(api.get(url + f"/{source_id}/lineage")))["revision"] == source["revision"]

        model._script.extend([tool_step(("de.run_pipeline", pipeline(source["path"]))), submit])
        endpoint = f"/conversations/{cid}/data-workflows"
        run = await response_json(api.post(
            endpoint, headers={"Idempotency-Key": "de-da"},
            json={"transform": "整理表格", "analysis": "核对交接座位数", "source_ids": [source_id]},
        ))
        prepared = await system.worker().run_once()
        assert prepared.task_id == run["transform_task_id"] and prepared.status is TaskStatus.SUCCEEDED, prepared.error
        await system.dialogue.workflows.advance_ready()
        continued = await response_json(api.get(endpoint + "/" + run["id"]))
        assert continued["analysis_task_id"], continued["error"]
        version = await repos.subscriptions.event(ACTOR.scope_id, continued["version_event"])
        assert version.payload["lineage"]["input_versions"][source["path"]]["revision"] == source["revision"]
        derived = url + "/" + continued["source_id"]
        assert (await response_json(api.get(derived + "/lineage")))["version_event"] == version.id
        model._script.extend(analysis_steps(version.subject_ref))
        completed = await system.worker().run_once()
        assert completed.task_id == continued["analysis_task_id"] and completed.status is TaskStatus.SUCCEEDED, completed.error
        assert (await response_json(api.get(endpoint + "/" + run["id"])))["phase"] == "succeeded"
        assert not await repos.subscriptions.list_for_scope(ACTOR.scope_id)

        # Watch admission requires its own permission even for the already verified source.
        model._script.extend(analysis_steps(source["path"]))
        analysis = await response_json(send(api, cid, "核对原始表格合计", "watch-baseline",
                                            mode="analysis", source_ids=[source_id]))
        assert (await system.worker().run_once()).status is TaskStatus.SUCCEEDED
        baseline, _ = await published_archive(api, analysis["task_id"])
        watch = {"goal": "Check seats", "subject_ref": source["path"], "resources": [source["path"]],
                 "capability_ref": "analysis_watch@1", "event_filter": {"kind": "source_changed"},
                 "baseline_ref": baseline, "watch": {"query_index": 0, "column": "seats", "min_relative_change": 0.1}}
        assert (await api.post("/subscriptions", json=watch)).status_code in (403, 404)
        assert not await repos.subscriptions.list_for_scope(ACTOR.scope_id)
        grants[AgentRole.PROACTIVE] = proactive
        created = await response_json(api.post("/subscriptions", json=watch))
        new = await response_json(api.put(url + f"/{source_id}/versions", content=b"seats\n90\n",
                                          headers={"Idempotency-Key": "effective-change"}))
        assert new["revision"] > source["revision"]
        decisions = await repos.subscriptions.decisions(ACTOR.scope_id, created["id"])
        assert any(row.event_id == new["event_id"] and row.task_id for row in decisions)
        grants.pop(AgentRole.PROACTIVE)
        assert (await api.post("/subscriptions", json=watch)).status_code in (403, 404)
        assert (await response_json(api.get(url)))["items"][0]["available"]

