"""Normal UI routes use the registered version, never a prior successful output."""
import asyncio

import pytest

from harness.contracts import Action, ActionStatus, RunLane, TaskStatus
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


async def test_workflow_tool_progress_updates_same_running_turn(repos, tmp_path):
    path = tmp_path / "progress.csv"
    path.touch()
    system = setup(tmp_path, repos, ScriptedModelAdapter())
    async with system.lifespan(), clients(system) as (api, _, __):
        _, cid, source = await project_source(api, path)
        endpoint = f"/conversations/{cid}/data-workflows"
        original = await response_json(api.post(endpoint, headers={"Idempotency-Key": "progress"}, json={
            "transform": "整理表格", "analysis": "读合计", "source_ids": [source],
        }))
        lease = await system.tasks.claim("progress-worker", [RunLane.FOREGROUND])
        assert lease.task_id == original["transform_task_id"]
        timeline = f"/conversations/{cid}/messages"
        initial = await response_json(api.get(timeline))
        initial_reply = next(item for item in initial["items"] if item["kind"] == "assistant")
        assert initial_reply["status"] == "running" and "progress" not in initial_reply
        await repos.actions.register(Action(
            task_id=lease.task_id, attempt_id=lease.attempt_id, logical_key="step-1:0",
            tool="de.run_pipeline", request_hash="sha256:test", read_only=False, status=ActionStatus.RUNNING,
        ))
        delta = await response_json(api.get(timeline, params={"after": initial["after"]}))
        reply = next(item for item in delta["items"] if item["kind"] == "assistant")
        assert reply["status"] == "running"
        assert reply["progress"] == {"label": "整理表格", "status": "running"}
        assert (await response_json(api.get(timeline, params={"after": delta["after"]})))["items"] == []


@pytest.mark.parametrize("blocked", [None, "cancel", "revoke", "failed", "missing_receipt", "archived"])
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
        if blocked in (None, "failed", "cancel", "archived"):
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
            if blocked in (None, "archived"):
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
        if blocked not in (None, "archived"):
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
        placeholder_secret = "sk-proj-" + "ReadOnlyFixture" * 3
        def answer(ctx):
            ref, = query_refs(ctx)
            return write("Seats " + annotated("9", outlet("seats", ref, "seats", 0, "2030-04"))
                         + "\n合成令牌：" + placeholder_secret + "\n\n## 方法\n仅显示已核验的座位数。\n" + "补充说明。" * 3200)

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
        child_reply_id = child_turn["id"] + ":assistant"
        timeline = await response_json(api.get(f"/conversations/{cid}/messages"))
        reply = next(entry for entry in timeline["items"] if entry["id"] == child_reply_id)
        assert reply["text"].startswith("Seats 9")
        assert "## 方法" in reply["text"] and placeholder_secret not in reply["text"]
        assert "## Question" not in reply["text"] and "## Evidence" not in reply["text"] and "result_ref" not in reply
        assert reply["preview_truncated"]
        full = await api.get(reply["full_text_url"])
        assert full.status_code == 200 and len(full.text) > len(reply["text"])
        assert full.text.startswith("Seats 9") and placeholder_secret not in full.text and "## Evidence" not in full.text
        assert (await peer.get(reply["full_text_url"])).status_code == 404
        shared = await api.get(f"/conversations/{cid}/export")
        assert shared.status_code == 200 and "Seats 9" in shared.text
        assert "正文节选" in shared.text and placeholder_secret not in shared.text and "## Evidence" not in shared.text
        sent = await response_json(send(api, cid, "请复述结论", "quoted-safe", reply_to=child_reply_id))
        timeline = await response_json(api.get(f"/conversations/{cid}/messages"))
        quote = next(entry["quote"]["text"] for entry in timeline["items"] if entry["id"] == sent["message_id"])
        assert quote.startswith("Seats 9") and placeholder_secret not in quote
        evidence_path = f"/conversations/{cid}/messages/{child_turn['id']}:assistant/artifacts"
        compact = (await response_json(api.get(evidence_path + "?evidence=summary")))["evidence"]
        assert compact["output"]["row_count"] == compact["output"]["column_count"] == 1
        assert compact["output"]["rows"] == [["9"]]
        assert not compact["nodes"] and not compact["queries"]
        assert (await peer.get(evidence_path + "?evidence=details")).status_code == 404
        details = (await response_json(api.get(evidence_path + "?evidence=details")))["evidence"]
        raw = next(item for item in details["sources"] if item["name"] == path.name)
        assert raw["sample"]["rows"] == [["2"], ["7"]]
        assert raw["revision"] != details["output"]["revision"]
        assert "sum(" in next(node["sql"] for node in details["nodes"] if node["name"] == "capacity").lower()
        assert details["queries"][0]["rows"] == [["2030-04", "9"]]
        assert details["queries"][0]["sql"] == "SELECT '2030-04' AS period, seats FROM capacity"
        if blocked == "archived":
            await upload(api, path, "v2-evidence", b"seats\n20\n70\n")
            refreshed = (await response_json(api.get(evidence_path + "?evidence=details")))["evidence"]
            assert refreshed["sources"] == details["sources"]
            assert refreshed["output"] == details["output"]

        read = system.dialogue.transform._json
        async def revoke_after_read(*args):
            manifest = await read(*args)
            await system.dialogue.store.remove_source(ACTOR, project, source)
            return manifest
        monkeypatch.setattr(system.dialogue.transform, "_json", revoke_after_read)
        target = evidence_path + "?evidence=details" if blocked == "archived" else base + "/lineage"
        assert (await api.get(target)).status_code == 404
        assert (await api.get(evidence_path + "?evidence=details")).status_code == 404


async def test_failed_workflow_restarts_with_its_original_attachment(repos, tmp_path):
    from harness.runtime.models.base import ModelError

    def unavailable(_):
        raise ModelError("Fixture model unavailable")

    model = ScriptedModelAdapter([unavailable])
    system = setup(tmp_path, repos, model)
    async with system.lifespan(), clients(system) as (api, peer, _):
        cid = (await response_json(api.get("/conversations/dara")))["id"]
        file = await response_json(api.post(f"/conversations/{cid}/attachments", params={"filename": "orders.csv"},
                                            headers={"Idempotency-Key": "upload"}, content=b"amount\n30\n70\n"))
        base = f"/conversations/{cid}/data-workflows"
        run = await response_json(api.post(base, headers={"Idempotency-Key": "run"},
                                           json={"transform": "Clean orders", "analysis": "Analyze orders", "attachment_ids": [file["id"]]}))
        restart = base + "/" + run["id"] + "/restart"
        headers = {"Idempotency-Key": "same-restart"}
        assert (await api.post(restart, headers=headers)).status_code == 409
        report = await system.worker().run_once()
        assert report.status == TaskStatus.FAILED
        failure = await response_json(api.get(base + "/" + run["id"]))
        assert failure["phase"] == "failed" and failure["analysis_task_id"] is None
        assert failure["transform_error"]["code"] == "model_error"
        assert (await peer.post(restart, headers=headers)).status_code == 404
        restarted = await response_json(api.post(restart, headers=headers))
        replay = await response_json(api.post(restart, headers=headers))
        assert replay["id"] == restarted["id"] != run["id"]
        entry = await system.dialogue.store.run_entry(restarted["transform_task_id"])
        assert entry["body"]["attachments"] == [file["id"]]
        assert entry["body"]["selected"][0]["id"] == file["id"]
        assert entry["body"]["workflow"]["goal"] == "Analyze orders"


@pytest.mark.parametrize("historical", [False, True], ids=["analysis-only", "older-full-rerun"])
async def test_workflow_retries_only_failed_analysis_with_same_verified_version(repos, tmp_path, historical, monkeypatch):
    from harness.contracts import Event, EventType, NotFound
    from harness.runtime.models.base import ModelError
    from harness.workflow_costs import workflow_cost_report

    def unavailable(_):
        raise ModelError("Fixture analysis unavailable")

    path = tmp_path / "arrivals.csv"
    path.touch()
    model = ScriptedModelAdapter()
    system = setup(tmp_path, repos, model)
    async with system.lifespan(), clients(system) as (api, peer, _):
        pid, cid, source = await project_source(api, path)
        base = f"/conversations/{cid}/data-workflows"
        run = await response_json(api.post(base, headers={"Idempotency-Key": "run"}, json={
            "transform": "Summarize arrivals", "analysis": "Read total seats", "source_ids": [source],
        }))
        model._script.extend([tool_step(("de.run_pipeline", pipeline(path))), submit, unavailable])
        worker = system.worker()
        first = await worker.run_once()
        assert first.status == TaskStatus.SUCCEEDED
        await system.dialogue.workflows.advance_ready()
        original = await response_json(api.get(base + "/" + run["id"]))
        failed = await worker.run_once()
        assert failed.task_id == original["analysis_task_id"] and failed.status == TaskStatus.FAILED
        assert (await response_json(api.get(base + "/" + run["id"])))["phase"] == "failed"

        restart = base + "/" + run["id"] + "/restart"
        async def costs(flow_id=run["id"]):
            return await workflow_cost_report(system.dialogue, ACTOR, cid, flow_id)

        incomplete = await costs()
        assert incomplete["succeeded_tasks"] == 1 and incomplete["delivered_workflows"] == 0
        assert incomplete["settled_tokens_per_delivered_workflow"] is None
        if historical:
            await response_json(send(api, cid, "later conversation", "later"))
            assert (await api.post(restart + "?analysis_only=true",
                                   headers={"Idempotency-Key": "older-analysis"})).status_code == 409
            headers = {"Idempotency-Key": "historical-legacy-restart"}
            entire = await response_json(api.post(restart, headers=headers))
            repeated = await response_json(api.post(restart, headers=headers))
            assert entire["id"] == repeated["id"] != original["id"] and entire["phase"] == "transforming"
            rerun = await system.dialogue.store.run_entry(entire["transform_task_id"])
            initial = await system.dialogue.store.run_entry(original["transform_task_id"])
            assert rerun["body"]["selected"] == initial["body"]["selected"]
            assert {row["task_id"] for row in (await costs())["tasks"]} == {
                original["transform_task_id"], original["analysis_task_id"],
            }
            assert {row["task_id"] for row in (await costs(entire["id"]))["tasks"]} == {entire["id"]}
            return

        restart += "?analysis_only=true"
        headers = {"Idempotency-Key": "same-analysis-retry"}
        assert (await peer.post(restart, headers=headers)).status_code == 404
        restarted = await response_json(api.post(restart, headers=headers))
        replay = await response_json(api.post(restart, headers=headers))
        assert replay == restarted
        assert restarted["analysis_task_id"] != original["analysis_task_id"]
        for field in ("id", "transform_task_id", "version_event", "transform_result_ref"):
            assert restarted[field] == original[field]

        model._script.append(unavailable)
        failed_retry = await worker.run_once()
        assert failed_retry.task_id == restarted["analysis_task_id"] and failed_retry.status is TaskStatus.FAILED
        final_headers = {"Idempotency-Key": "another-analysis-retry"}
        last_retry = await response_json(api.post(restart, headers=final_headers))
        assert last_retry["analysis_task_id"] not in {failed.task_id, failed_retry.task_id}
        event = await repos.subscriptions.event(ACTOR.scope_id, restarted["version_event"])

        def write_total(context):
            query, = query_refs(context)
            return write("总计 " + annotated("9", outlet("seats", query, "seats", 0, "2030-04")))

        model._script.extend([
            tool_step(("data.connect", {"path": event.subject_ref, "name": "capacity"})),
            tool_step(("data.query", {"sql": "SELECT '2030-04' AS period, seats FROM capacity"})),
            write_total,
            lambda context: analysis_result(context, "recompute"),
        ])
        recovered = await worker.run_once()
        assert recovered.task_id == last_retry["analysis_task_id"] and recovered.status == TaskStatus.SUCCEEDED
        current = await response_json(api.get(base + "/" + run["id"]))
        assert current["phase"] == "succeeded"
        assert (await response_json(api.post(restart, headers=final_headers)))["analysis_task_id"] == recovered.task_id
        assert await worker.run_once() is None

        expected = await costs()
        rows = {row["task_id"]: row for row in expected["tasks"]}
        assert rows.keys() == {first.task_id, failed.task_id, failed_retry.task_id, recovered.task_id}
        assert rows[failed.task_id]["initial"] is True and not rows[failed.task_id]["current"]
        assert rows[failed_retry.task_id]["initial"] is False and not rows[failed_retry.task_id]["current"]
        assert rows[recovered.task_id]["current"] is True
        assert expected["visible_model_call_events"] == 8
        assert expected["settled_task_budget"]["model_calls"] == 6
        assert expected["succeeded_tasks"] == 2 and expected["delivered_workflows"] == 1
        assert expected["settled_tokens_per_delivered_workflow"] > expected["settled_tokens_per_succeeded_task"]
        assert expected["measured_calls"] == 0
        assert expected["linked_history_complete"] and expected["event_scan_complete"]
        assert expected["missing_model_call_events_lower_bound"] == 0
        assert all(group["protocol"] == "unknown" and not group["native_fields"]
                   and group["http_dispatch_lower_bound"]["sum_reported"] is None for group in expected["groups"])
        assert str(path) not in str(expected) and "Fixture analysis unavailable" not in str(expected)
        with pytest.raises(NotFound):
            await workflow_cost_report(system.dialogue, ACTOR.model_copy(update={"actor_id": "peer"}), cid, run["id"])
        assert await costs() == expected

        list_events = type(repos.events).list

        async def partly_observed(repository, *args, **kwargs):
            rows = await list_events(repository, *args, **kwargs)
            return [row for row in rows if row.task_id != failed.task_id or row.type is not EventType.MODEL_CALL]

        with monkeypatch.context() as patch:
            patch.setattr(type(repos.events), "list", partly_observed)
            missing = await costs()
        assert missing["event_scan_complete"] and missing["visible_model_call_events"] == 7
        assert missing["missing_model_call_events_lower_bound"] == 1
        assert missing["settled_task_budget"] == expected["settled_task_budget"]

        events = await repos.events.list(ACTOR.scope_id, task_id=failed.task_id)
        old, = [e for e in events if e.type is EventType.MODEL_CALL]
        await repos.events.append(Event(scope_id=old.scope_id, task_id=old.task_id, attempt_id=old.attempt_id,
                                        type=old.type, payload=old.payload))
        duplicate = await costs()
        assert duplicate["visible_model_call_events"] == 8
        recorded = next(row for row in duplicate["tasks"] if row["task_id"] == failed.task_id)
        assert recorded["duplicate_events"] == 1

        assert (await api.delete(f"/projects/{pid}/sources/{source}")).status_code == 200
        with pytest.raises(NotFound):
            await costs()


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


async def test_message_table_join_preview_uses_original_version_and_current_access(repos, tmp_path):
    model = ScriptedModelAdapter()
    system = setup(tmp_path, repos, model)
    async with system.lifespan(), clients(system) as (api, peer, _):
        assert (await response_json(api.get("/dialogue/skills")))["max_table_inputs"] == 12
        project = (await response_json(api.post("/projects", json={"name": "Orders"})))["id"]
        cid = (await response_json(api.post("/conversations", json={"project_id": project})))["id"]
        orders = await response_json(api.post(f"/projects/{project}/uploads", params={"filename": "orders.csv"},
            headers={"Idempotency-Key": "orders"}, content=b"customer_id,amount\n1,20\n2,8\n1,10\n"))
        customers = await response_json(api.post(f"/conversations/{cid}/attachments", params={"filename": "customers.csv"},
            headers={"Idempotency-Key": "customers"}, content=b"customer_id,segment\n1,retail\n2,trade\n"))
        turn = await response_json(send(api, cid, "按客户类别关联订单并合计", "combine", mode="transform",
                                      source_ids=[orders["source_id"]], attachment_ids=[customers["id"]]))
        entry = await system.dialogue.store.run_entry(turn["task_id"])
        left, right = entry["body"]["selected"]
        spec = {
            "sources": {"orders": left["logical"], "customers": right["logical"]},
            "models": [{"name": "segment_totals", "layer": "fct", "sql":
                "SELECT c.segment, SUM(o.amount)::BIGINT AS total FROM source('orders') o "
                "JOIN source('customers') c ON c.customer_id=o.customer_id GROUP BY c.segment ORDER BY c.segment"}],
            "output_model": "segment_totals",
        }
        model._script.extend([tool_step(("de.run_pipeline", spec)), submit])
        done = await system.worker().run_once()
        assert done.status == TaskStatus.SUCCEEDED, done.error
        manifest = await system.dialogue.transform._json(ACTOR.scope_id, ACTOR.actor_id, done.result_ref)
        assert sorted(manifest["output"]["models"][-1]["sample"]["rows"]) == [["retail", "30"], ["trade", "8"]]
        source = f"/projects/{project}/sources/{orders['source_id']}"
        await response_json(api.put(source + "/versions", headers={"Idempotency-Key": "v2"}, content=b"customer_id,amount\n1,99\n"))
        timeline = f"/conversations/{cid}/messages"
        msg = next(item for item in (await response_json(api.get(timeline)))["items"] if item["id"] == turn["message_id"])
        assert [(item["name"], item["revision"]) for item in msg["inputs"]] == [
            ("orders.csv", left["revision"]), ("customers.csv", right["revision"])]
        historical = f"{timeline}/{msg['id']}/inputs/{orders['source_id']}"
        assert (await peer.post(historical + "/preview")).status_code == 404
        assert (await response_json(api.get(historical + "/lineage")))["version_event"] == left["event"]
        preview = await response_json(api.post(historical + "/preview"))
        assert preview["version_event"] == left["event"]
        task = await system.worker().run_once()
        assert task.status == TaskStatus.SUCCEEDED, task.error
        artifact = "/artifacts/" + task.result_ref
        assert (await response_json(api.get(artifact)))["rows"] == [["1", "20"], ["2", "8"], ["1", "10"]]
        await response_json(api.delete(source))
        assert (await api.post(historical + "/preview")).status_code == 404
        assert (await api.get(historical + "/lineage")).status_code == 404
        assert (await api.get(artifact)).status_code == 404
        hidden = next(item for item in (await response_json(api.get(timeline)))["items"] if item["id"] == turn["message_id"])
        assert "inputs" not in hidden
