"""Normal UI routes use the registered version, never a prior successful output."""
import asyncio

import pytest

from harness.contracts import TaskStatus
from harness.runtime.models import ScriptedModelAdapter, tool_step
from ..fakes import ACTOR
from ..unit.test_repositories import repos
from .test_dialogue import clients, send
from .test_data_analysis_end_to_end import query_refs
from .test_w5_da1_analysis import annotated, outlet
from .test_w6_s4b_memory import write, result as analysis_result
from .test_w4_http_ops import response_json
from .test_w6_s4b_memory import setup
from .test_w7_data_transform import pipeline, submit, upload

pytestmark = pytest.mark.asyncio


async def project_source(api, path):
    project = (await response_json(api.post("/projects", json={"name": "Seats"})))["id"]
    cid = (await response_json(api.post("/conversations", json={"project_id": project})))["id"]
    await upload(api, path, "v1", b"seats\n2\n7\n")
    bound = await response_json(api.post(f"/projects/{project}/sources", json={"path": str(path)}))
    return project, cid, bound["id"]


async def test_preview_uses_the_parser_and_loses_access_after_unbind(repos, tmp_path):
    path = tmp_path / "arrivals.csv"
    path.touch()
    system = setup(tmp_path, repos, ScriptedModelAdapter())
    async with system.lifespan(), clients(system) as (api, peer, _):
        project, _, source = await project_source(api, path)
        base = f"/projects/{project}/sources/{source}"
        assert (await peer.post(base + "/preview")).status_code == 404
        preview = await response_json(api.post(base + "/preview"))
        status = await system.worker().run_once()
        assert status.status == TaskStatus.SUCCEEDED, status.error
        assert (await response_json(api.post(base + "/preview")))["task_id"] == preview["task_id"]
        url = "/artifacts/" + status.result_ref
        artifact = await api.get(url)
        assert artifact.status_code == 200, artifact.text
        assert artifact.json()["rows"] == [["2"], ["7"]]
        assert (await peer.get(url)).status_code == 404
        await response_json(api.delete(base))
        assert (await api.get(url)).status_code == 404


@pytest.mark.parametrize("blocked", [None, "cancel", "revoke", "failed", "missing_receipt"])
async def test_durable_project_data_workflow(repos, tmp_path, blocked, monkeypatch):
    path = tmp_path / "arrivals.csv"
    path.touch()
    model = ScriptedModelAdapter()
    system = setup(tmp_path, repos, model)
    async with system.lifespan(), clients(system) as (api, peer, _):
        project, cid, source = await project_source(api, path)
        endpoint = f"/conversations/{cid}/data-workflows"
        headers = {"Idempotency-Key": "both"}
        payload = {"transform": "Sum seats.", "analysis": "Report seats.", "source_ids": [source]}
        run = await response_json(api.post(endpoint, headers=headers, json=payload))
        assert (await response_json(api.post(endpoint, headers=headers, json=payload)))["id"] == run["id"]
        assert (await api.post(endpoint, headers=headers, json=payload | {"analysis": "changed"})).status_code == 409
        resource = endpoint + "/" + run["id"]
        assert (await peer.get(resource)).status_code == 404
        if blocked in (None, "failed", "cancel"):
            later = await response_json(send(api, cid, "After both stages", "later"))
        if blocked == "cancel":
            await response_json(api.post("/tasks/" + run["transform_task_id"] + "/cancel"))
        else:
            if blocked == "failed":
                from harness.runtime.models import result_step
                model._script.extend([result_step("no output", {})] * 12)
            else:
                model._script.extend([tool_step(("de.run_pipeline", pipeline(path))), submit])
            report = await system.worker().run_once()
            assert report.status == (TaskStatus.FAILED if blocked == "failed" else TaskStatus.SUCCEEDED), report.error
            if blocked is None:
                assert await system.worker().run_once() is None
                page = await response_json(api.get(f"/conversations/{cid}/messages"))
                waiting = next(item for item in page["items"] if item.get("task_id") == later["task_id"])
                assert waiting["queue_position"] == 2
        if blocked in ("failed", "cancel"):
            # A failed upstream can never publish an analysis; the next turn
            # is claimable immediately, before the scheduler reflects the failure.
            lease = await system.tasks.claim("later-turn", ["foreground"])
            assert lease.task_id == later["task_id"]
        if blocked == "revoke":
            await response_json(api.delete(f"/projects/{project}/sources/{source}"))
        if blocked == "missing_receipt":
            async def missing(*args, **kwargs):
                raise ValueError("no verified transform receipt")
            monkeypatch.setattr(system.dialogue.transform, "_verified_receipt", missing)
        # New scheduler objects can resume using only the shared repository.
        from harness.data_workflows import DataWorkflows
        await asyncio.gather(*(DataWorkflows(system.dialogue).advance_ready() for _ in range(2)))
        if blocked:
            row = await system.dialogue.store.lookup("workflows", run["id"])
            assert row["analysis_task_id"] is None and row["phase"] in {"failed", "cancelled"}
            return
        result = await response_json(api.get(resource))
        child = await system.tasks.get(ACTOR.scope_id, result["analysis_task_id"])
        assert "dataset-version:" + result["version_event"] in child.input_refs
        assert len(await system.dialogue.store.sources(ACTOR, project)) == 2
        base = f"/projects/{project}/sources/{result['source_id']}"
        view = await response_json(api.get(base + "/lineage"))
        assert view["version_event"] == result["version_event"]
        nodes = {n["id"]: n for n in view["nodes"]}
        assert nodes["model:capacity"]["upstream"] == ["model:valid"]
        assert nodes["model:valid"]["upstream"] == ["source:arrivals"]
        assert nodes["source:arrivals"]["sample"]["rows"] == [["2"], ["7"]]
        assert nodes["model:capacity"]["sample"]["rows"] == [["9"]]
        assert (await peer.get(base + "/lineage")).status_code == 404
        def answer(ctx):
            ref, = query_refs(ctx)
            return write("Seats " + annotated("9", outlet("seats", ref, "seats", 0, "2030-04")))

        event = await system.repos.subscriptions.event(ACTOR.scope_id, result["version_event"])
        model._script.extend([tool_step(("data.connect", {"path": event.subject_ref, "name": "capacity"})),
                              tool_step(("data.query", {"sql": "SELECT '2030-04' AS period, seats FROM capacity"})),
                              answer, lambda ctx: analysis_result(ctx, "recompute")])
        report = await system.worker().run_once()
        assert report.task_id == child.id and report.status == TaskStatus.SUCCEEDED, report.error
        final = await response_json(api.get(resource))
        assert final["phase"] == "succeeded" and final["analysis_result_ref"] == report.result_ref
        later_turn = await system.dialogue.store.run_entry(later["task_id"])
        child_turn = await system.dialogue.store.run_entry(child.id)
        assert child_turn["position"] < later_turn["position"]

        read = system.dialogue.transform._json
        async def revoke_after_read(*args):
            manifest = await read(*args)
            await system.dialogue.store.remove_source(ACTOR, project, source)
            return manifest
        monkeypatch.setattr(system.dialogue.transform, "_json", revoke_after_read)
        assert (await api.get(base + "/lineage")).status_code == 404


@pytest.mark.parametrize("owner_kind", ["dara", "project", "project-chat"])
async def test_uploaded_table_can_preview_and_continue_without_manual_rebinding(repos, tmp_path, owner_kind):
    model = ScriptedModelAdapter()
    system = setup(tmp_path, repos, model)
    async with system.lifespan(), clients(system) as (api, peer, _):
        if owner_kind == "dara":
            cid = (await response_json(api.get("/conversations/dara")))["id"]
            upload_route = f"/conversations/{cid}/attachments"
        else:
            project = (await response_json(api.post("/projects", json={"name": "Uploads"})))["id"]
            cid = (await response_json(api.post("/conversations", json={"project_id": project})))["id"]
            upload_route = (f"/projects/{project}/uploads" if owner_kind == "project" else
                            f"/conversations/{cid}/attachments")
        uploaded = await response_json(api.post(upload_route, params={"filename": "seats.csv"},
                                      headers={"Idempotency-Key": "file"}, content=b"seats\n2\n7\n"))
        source = uploaded["id"]
        prefix = f"/conversations/{cid}/attachments/{source}" if owner_kind != "project" else f"/projects/{project}/sources/{uploaded['source_id']}"
        preview = await response_json(api.post(prefix + "/preview"))
        report = await system.worker().run_once()
        assert report.task_id == preview["task_id"] and report.status == TaskStatus.SUCCEEDED, report.error
        assert (await api.get("/artifacts/" + report.result_ref)).json()["rows"] == [["2"], ["7"]]
        assert (await peer.get("/artifacts/" + report.result_ref)).status_code == 404
        flow_url = f"/conversations/{cid}/data-workflows"
        run = await response_json(api.post(flow_url, headers={"Idempotency-Key": "together"},
            json={"transform": "sum", "analysis": "report", "attachment_ids": [source]}))
        original = await system.dialogue.store.lookup("attachments", source)
        model._script.extend([tool_step(("de.run_pipeline", pipeline(original["logical"]))), submit])
        await repos.events.set_pause(f"scope:{ACTOR.scope_id}", True, system.clock())
        transform = await system.worker().run_once()
        assert transform.status == TaskStatus.SUCCEEDED, transform.error
        await system.dialogue.workflows.advance_ready()
        result = await response_json(api.get(flow_url + "/" + run["id"]))
        assert result["phase"] == "analyzing", result
        output = (f"/conversations/{cid}/attachments/{result['attachment_id']}" if owner_kind != "project"
                  else f"/projects/{project}/sources/{result['source_id']}")
        nodes = (await response_json(api.get(output + "/lineage")))["nodes"]
        assert nodes[-1]["sample"]["rows"] == [["9"]]
        assert (await peer.get(output + "/lineage")).status_code == 404
        if owner_kind == "project-chat":
            assert await system.dialogue.store.sources(ACTOR, project) == []
            sibling = (await response_json(api.post("/conversations", json={"project_id": project})))["id"]
            assert (await api.get(f"/conversations/{sibling}/attachments/{result['attachment_id']}/lineage")).status_code == 404

async def test_continuation_retries_after_rollback_and_advances_other_workflows(repos, tmp_path, monkeypatch):
    from harness.data_workflows import DataWorkflows
    model = ScriptedModelAdapter()
    system = setup(tmp_path, repos, model)
    async with system.lifespan(), clients(system) as (api, _, _other):
        flows = []
        for name in ("first", "second"):
            folder = tmp_path / name
            folder.mkdir()
            path = folder / "seats.csv"
            path.touch()
            project, cid, source = await project_source(api, path)
            model._script.extend([tool_step(("de.run_pipeline", pipeline(path))), submit])
            run = await response_json(api.post(f"/conversations/{cid}/data-workflows",
                headers={"Idempotency-Key": "both"}, json={"transform": "sum", "analysis": "report", "source_ids": [source]}))
            report = await system.worker().run_once()
            assert report.status == TaskStatus.SUCCEEDED, report.error
            flows.append((project, cid, run["id"]))
        flows.sort(key=lambda item: item[2])
        project, cid, flow = flows[0]
        async with system.dialogue.store.transaction() as tx:
            transaction_type = type(tx)
        insert = transaction_type.create_task

        async def fail_before_child_commit(transaction, task, **kwargs):
            if task.conversation_id == cid:
                raise OSError("temporary storage failure")
            return await insert(transaction, task, **kwargs)

        with monkeypatch.context() as patch:
            patch.setattr(transaction_type, "create_task", fail_before_child_commit)
            await DataWorkflows(system.dialogue).advance_ready()
        assert (await system.dialogue.store.lookup("workflows", flow))["phase"] == "transforming"
        assert len(await system.dialogue.store.sources(ACTOR, project)) == 1
        assert (await system.dialogue.store.lookup("workflows", flows[1][2]))["phase"] == "analyzing"
        await DataWorkflows(system.dialogue).advance_ready()
        assert (await system.dialogue.store.lookup("workflows", flow))["phase"] == "analyzing"
        assert len(await system.dialogue.store.sources(ACTOR, project)) == 2

async def test_mixed_upload_transform_is_hidden_from_project_catalog_and_binding(repos, tmp_path, monkeypatch):
    from harness import dialogue_attachments as uploads
    model = ScriptedModelAdapter()
    system = setup(tmp_path, repos, model)
    async with system.lifespan(), clients(system) as (api, _, _other):
        project = (await response_json(api.post("/projects", json={"name": "Mixed inputs"})))["id"]
        cid = (await response_json(api.post("/conversations", json={"project_id": project})))["id"]
        # Force the project upload to sort first regardless of generated project IDs.
        original_hash = uploads._hash
        def ordered_ids(value):
            if value.endswith("\0project-file"):
                return "0" * 64
            if value.endswith("\0chat-file"):
                return "f" * 64
            return original_hash(value)
        monkeypatch.setattr(uploads, "_hash", ordered_ids)
        attached = []
        for endpoint, key in [(f"/projects/{project}/uploads", "project-file"),
                              (f"/conversations/{cid}/attachments", "chat-file")]:
            row = await response_json(api.post(endpoint, params={"filename": "seats.csv"},
                headers={"Idempotency-Key": key}, content=b"seats\n2\n"))
            attached.append(await system.dialogue.store.lookup("attachments", row["id"]))
        public, private = attached
        assert public["logical"] < private["logical"]
        run = await response_json(api.post(f"/conversations/{cid}/data-workflows", headers={"Idempotency-Key": "both"},
            json={"transform": "combine", "analysis": "report", "attachment_ids": [a["id"] for a in attached]}))
        spec = pipeline(public["logical"])
        spec["sources"]["extra"] = private["logical"]
        spec["models"][0].update(sql="SELECT a.seats + b.seats AS seats FROM source('arrivals') a CROSS JOIN source('extra') b",
                                 parameters={})
        model._script.extend([tool_step(("de.run_pipeline", spec)), submit])
        report = await system.worker().run_once()
        assert report.status == TaskStatus.SUCCEEDED, report.error
        await system.dialogue.workflows.advance_ready()
        flow = await response_json(api.get(f"/conversations/{cid}/data-workflows/{run['id']}"))
        output = await system.dialogue.store.lookup("attachments", flow["attachment_id"])
        catalog = (await response_json(api.get(f"/projects/{project}/available-sources")))["items"]
        assert output["logical"] not in {row["path"] for row in catalog}
        assert (await api.post(f"/projects/{project}/sources", json={"path": output["logical"]})).status_code == 404
        sibling = (await response_json(api.post("/conversations", json={"project_id": project})))["id"]
        assert (await api.get(f"/conversations/{sibling}/attachments/{output['id']}/lineage")).status_code == 404
        nodes = (await response_json(api.get(f"/conversations/{cid}/attachments/{output['id']}/lineage")))["nodes"]
        assert nodes[-1]["sample"]["rows"] == [["4"]]
