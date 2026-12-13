"""Read a single recovery view through the normal owner-authenticated API."""

import pytest

from harness.contracts import FeatureFlags, TaskStatus
from harness.runtime.models import ScriptedModelAdapter, result_step, tool_step
from harness.runtime.models.base import ModelError

from ..fakes import ACTOR, Clock
from ..unit.test_repositories import repos
from .test_dialogue import clients, send
from .test_h3b1_workspace import _paired_conversation
from .test_h3b2_workspace_waits import _leave, _system as waits_system
from .test_p4a_device_export import (
    ANSWER, _approved, _original_result, _post, _prepare, _system as export_system, _target,
)
from .test_p2_table_sync import _publish
from .test_p4c_fixed_jobs import FORGED, _job, _synced_csv, _system as job_system
from .test_v4_data_workflows import (
    analysis_result, annotated, outlet, pipeline, project_source, query_refs, response_json, setup, submit, upload,
    write,
)
from .test_workspace_pages_many import EAST, WEST, _accept, _offer, _source, _stage, _system as pages_system


pytestmark = pytest.mark.asyncio


def _enable(system):
    flags = system.policy.features.get(ACTOR.scope_id, FeatureFlags())
    system.policy.features[ACTOR.scope_id] = flags.model_copy(update={"dialogue_recovery": True})
    return system


def _route(cid, mid):
    return f"/conversations/{cid}/messages/{mid}/recovery"


def _fail(_):
    raise ModelError("private underlying error")


async def test_workflow_recovery_reports_real_attempts_and_pins_when_bytes_return(repos, tmp_path, monkeypatch):
    path = tmp_path / "arrivals.csv"
    path.touch()
    model = ScriptedModelAdapter([tool_step(("de.run_pipeline", pipeline(path))), submit, _fail])
    system = _enable(setup(tmp_path, repos, model))
    async with system.lifespan(), clients(system) as (api, peer, outsider):
        project, cid, source = await project_source(api, path)
        base = f"/conversations/{cid}/data-workflows"
        flow = await response_json(api.post(base, headers={"Idempotency-Key": "run"}, json={
            "transform": "Summarize arrivals", "analysis": "Read total seats", "source_ids": [source],
        }))
        worker = system.worker()
        assert (await worker.run_once()).status is TaskStatus.SUCCEEDED
        await system.dialogue.workflows.advance_ready()
        initial = await worker.run_once()
        assert initial.status is TaskStatus.FAILED
        parent = await system.dialogue.store.run_entry(flow["id"])
        mid, reply = f"{parent['id']}:user", f"{parent['id']}:assistant"
        route = _route(cid, mid)
        result = await api.get(route)
        assert result.status_code == 200, result.text
        assert result.headers["Cache-Control"] == "no-store"
        old = result.json()
        assert (await response_json(api.get(_route(cid, reply)))) == old
        assert old["status"] == "failed" and old["next_action"] == "review_or_restart"
        assert old["workflow"]["transform"]["output"] == {"verified": True, "published": True, "available": True}
        assert old["workflow"]["analysis"]["current_task_id"] == initial.task_id
        assert old["output"] == {"verified": None, "published": False, "available": False}
        pinned, = old["inputs"]
        assert pinned["still_current"] is True
        for denied in (peer, outsider):
            assert (await denied.get(route)).status_code == 404

        restart = f"{base}/{flow['id']}/restart?analysis_only=true"
        retried = await response_json(api.post(restart, headers={"Idempotency-Key": "same-workflow-rerun"}))
        now = await response_json(api.get(route))
        assert now["status"] == "queued" and now["next_action"] == "wait"
        attempts = now["workflow"]["analysis"]["attempts"]
        assert {row["task_id"]: row["status"] for row in attempts} == {
            initial.task_id: "failed", retried["analysis_task_id"]: "queued",
        }
        assert attempts[0]["initial"]
        assert now["workflow"]["analysis"]["current_task_id"] == retried["analysis_task_id"]

        event = await repos.subscriptions.event(ACTOR.scope_id, retried["version_event"])

        def write_total(context):
            query, = query_refs(context)
            return write("总计 " + annotated("9", outlet("seats", query, "seats", 0, "2030-04")))

        model._script.extend([
            tool_step(("data.connect", {"path": event.subject_ref, "name": "capacity"})),
            tool_step(("data.query", {"sql": "SELECT '2030-04' AS period, seats FROM capacity"})),
            write_total, lambda context: analysis_result(context, "recompute"),
        ])
        assert (await worker.run_once()).status is TaskStatus.SUCCEEDED
        child = await system.dialogue.store.run_entry(retried["analysis_task_id"])
        child_route = _route(cid, f"{child['id']}:assistant")
        assert (await response_json(api.get(child_route)))["next_action"] == "open_result"

        from harness import dialogue_recovery

        get_versions = dialogue_recovery._versions
        changed_during_read = False

        async def publish_during_read(dialogue, actor, entry):
            nonlocal changed_during_read
            inputs = await get_versions(dialogue, actor, entry)
            if entry["id"] == parent["id"] and not changed_during_read:
                changed_during_read = True
                await upload(api, path, "v2", b"seats\n20\n70\n")
            return inputs

        with monkeypatch.context() as patch:
            patch.setattr(dialogue_recovery, "_versions", publish_during_read)
            racing = await api.get(child_route)
        assert changed_during_read and racing.status_code == 409, racing.text

        await upload(api, path, "v3", b"seats\n2\n7\n")
        observed = await response_json(api.get(route))
        child_view = await response_json(api.get(child_route))
        latest, = observed["inputs"]
        assert latest["used_revision"] == pinned["used_revision"] != latest["current_revision"]
        assert latest["still_current"] is False and observed["next_action"] == "select_current_inputs"
        assert child_view["next_action"] == observed["next_action"]
        assert child_view["inputs"] == observed["workflow"]["analysis"]["inputs"]
        assert child_view["inputs"][0]["still_current"] is True
        assert child_view["workflow"]["transform"]["inputs"] == observed["inputs"]
        assert observed["output"] == child_view["output"] == {"verified": True, "published": True, "available": True}
        for denied in (peer, outsider):
            assert (await denied.get(child_route)).status_code == 404
        assert str(path) not in str(observed) and "private underlying error" not in str(observed)
        reuse = await api.post(f"{base}/reuse", headers={"Idempotency-Key": "after-version-change"},
                               json={"text": "重新分析上次数据", "reply_to": reply})
        assert reuse.status_code == 409

        # Model a legacy DE entry with the durable authorization pins intact
        # but no recorded display revision. A matching live version proves
        # neither the original version number nor freshness.
        async with system.dialogue.store.transaction() as tx:
            old_entry = await tx.get("entries", parent["id"])
            legacy_pin, = old_entry["body"]["selected"]
            legacy_pin = {key: value for key, value in legacy_pin.items() if key != "revision"}
            await tx.update("entries", parent["id"], {"body": old_entry["body"] | {"selected": [legacy_pin]}})
        legacy = await response_json(api.get(child_route))
        original_pin, = legacy["workflow"]["transform"]["inputs"]
        assert original_pin["used_revision"] is None and original_pin["still_current"] is None
        assert legacy["output"]["available"] is True

        assert (await api.delete(f"/projects/{project}/sources/{source}")).status_code == 200
        assert (await api.get(route)).status_code == 404
        assert (await api.get(child_route)).status_code == 404


async def test_wait_recovery_projects_expiry_without_mutating_the_wait(repos, tmp_path):
    clock = Clock()
    system = _enable(waits_system(tmp_path, repos, clock))
    async with system.lifespan(), clients(system) as (api, peer, _):
        _, cid, _, binding = await _paired_conversation(api)
        pending = await _leave(api, cid, binding, "recovery-local-wait")
        route = _route(cid, pending["message_id"])
        created = await response_json(api.get(route))
        assert created["status"] == "waiting_local" and created["next_action"] == "continue_on_bound_device"
        assert not created["attempts"] and created["current_task_id"] is None
        assert (await peer.get(route)).status_code == 404
        wait_id = pending["workspace_wait"]["id"]
        saved = await system.dialogue.store.lookup("entries", wait_id)
        clock.advance(86401)
        expired = await response_json(api.get(route))
        assert expired["status"] == "expired" and expired["next_action"] == "select_current_inputs"
        assert await system.dialogue.store.lookup("entries", wait_id) == saved
        assert await system.worker().run_once() is None


async def test_recovery_displays_exact_export_receipt_without_confirming_local_write(repos, tmp_path):
    clock = Clock()
    system = _enable(export_system(tmp_path, repos, clock))
    async with system.lifespan(), clients(system) as (api, peer, _):
        project, cid, device, binding = await _paired_conversation(api)
        receipt, artifact = await _original_result(system, api, cid)
        prepared = await _prepare(api, device, _target(cid, receipt, artifact, binding))
        await _approved(api, device, prepared)
        issued = await response_json(_post(api, device, "begin-write", prepared))
        route = _route(cid, receipt["message_id"])
        check = {"device_operation_id": prepared["export_id"]}
        assert "device_operation" not in await response_json(api.get(route))
        writing = await response_json(api.get(route, params=check))
        assert writing["device_operation"]["status"] == "writing"
        assert not writing["device_operation"]["receipt_recorded"]
        clock.advance(60)
        missing = await response_json(api.get(route, params=check))
        assert missing["next_action"] == "check_device_receipt" and missing["device_operation"]["status"] == "unknown"
        assert issued["permit"] not in str(missing) and ANSWER not in str(missing)
        assert (await peer.get(route, params=check)).status_code == 404
        settled = await _post(api, device, "receipt", prepared, permit=issued["permit"],
                              outcome="written", sha256=prepared["sha256"])
        assert settled.status_code == 200, settled.text
        known = await response_json(api.get(route, params=check))
        assert known["device_operation"]["receipt_outcome"] == "written"
        assert known["device_operation"]["local_file_current"] is None
        assert (await api.delete(f"/projects/{project}/workspaces/{binding['id']}")).status_code == 200
        assert (await api.get(route, params=check)).status_code == 404
        assert (await api.get(route)).status_code == 200
        assert await system.worker().run_once() is None


async def test_disabled_recovery_preserves_original_message_route(repos, tmp_path):
    system = export_system(tmp_path, repos, Clock(), enabled=False)
    async with system.lifespan(), clients(system) as (api, _, _):
        _, cid, _, _ = await _paired_conversation(api)
        receipt, _ = await _original_result(system, api, cid)
        assert (await api.get(_route(cid, receipt["reply_id"]))).status_code == 404
        skills = await response_json(api.get("/dialogue/skills"))
        assert "dialogue_recovery" not in skills
        assert (await api.get(f"/conversations/{cid}/messages")).status_code == 200


async def test_cleared_turn_has_no_recovery_view(repos, tmp_path):
    system = _enable(setup(tmp_path, repos, ScriptedModelAdapter([result_step("已核对") ])))
    async with system.lifespan(), clients(system) as (api, _, _):
        cid = (await response_json(api.get("/conversations/dara")))["id"]
        receipt = await response_json(send(api, cid, "合成提问", "s3-clear"))
        assert (await system.worker().run_once()).status is TaskStatus.SUCCEEDED
        route = _route(cid, receipt["reply_id"])
        assert (await api.get(route)).status_code == 200
        assert (await api.post(f"/conversations/{cid}/clear")).status_code == 200
        assert (await api.get(route)).status_code == 404


async def test_recovery_links_fixed_job_to_actual_sync_version_but_not_offline_file(repos, tmp_path, monkeypatch):
    system = _enable(job_system(tmp_path, repos, ScriptedModelAdapter()))
    async with system.lifespan(), clients(system) as (api, _, _):
        device, binding, target, payload = await _synced_csv(api)
        accepted = await response_json(_job(api, device, "submit", payload, key="s3-job"))
        route = _route(target["conversation_id"], accepted["reply_id"])
        queued = await response_json(api.get(route))
        assert queued["fixed_job"]["published"] is False and queued["next_action"] == "wait"
        assert queued["output"] == {"verified": False, "published": False, "available": False}
        assert (await system.worker().run_once()).status is TaskStatus.SUCCEEDED
        original = await response_json(api.get(route))
        fixed = original["fixed_job"]
        assert fixed["published"] is True and fixed["available"] is True
        assert original["output"] == {"verified": True, "published": True, "available": True}
        assert original["next_action"] == "open_result"
        assert fixed["sync"]["last_synced_revision"] == payload["revision"]
        assert fixed["sync"]["local_file_current"] is None
        list_results = type(repos.verifications).list_for_task

        async def missing_for_fixed_job(repository, task_id):
            if task_id == accepted["task_id"]:
                return []
            return await list_results(repository, task_id)

        with monkeypatch.context() as patch:
            patch.setattr(type(repos.verifications), "list_for_task", missing_for_fixed_job)
            missing = await response_json(api.get(route))
        assert missing["status"] == "succeeded"
        assert missing["output"] == {"verified": False, "published": True, "available": False}
        assert missing["next_action"] == "review_result_availability"

        project = binding["project_id"]
        output_source = fixed["output_source_id"]
        assert (await api.post(f"/projects/{project}/sources/{output_source}/preview")).status_code == 202
        assert (await system.worker().run_once()).status is TaskStatus.SUCCEEDED
        assert (await api.delete(f"/projects/{project}/sources/{output_source}")).status_code == 200
        removed = await response_json(api.get(route))
        assert removed["output"] == {"verified": True, "published": True, "available": False}
        assert removed["next_action"] == "review_result_availability"
        new = await response_json(_publish(api, device, binding, 2, payload["revision"], "仓库,备注\n西区,第二批\n".encode()))
        changed = await response_json(api.get(route))
        assert changed["fixed_job"]["revision"] != new["revision"]
        assert changed["fixed_job"]["sync"]["current_revision"] == new["revision"]
        assert changed["fixed_job"]["sync"]["local_file_current"] is None
        assert changed["inputs"][0]["still_current"] is False
        assert await system.worker().run_once() is None


async def test_recovery_fixed_job_without_verified_output_does_not_show_delivery(repos, tmp_path):
    system = _enable(job_system(tmp_path, repos, ScriptedModelAdapter()))
    async with system.lifespan(), clients(system) as (api, _, _):
        device, _, target, payload = await _synced_csv(api)
        accepted = await response_json(_job(api, device, "submit", payload | {"result": FORGED}, key="s3-forged"))
        assert (await system.worker().run_once()).status is TaskStatus.FAILED
        view = await response_json(api.get(_route(target["conversation_id"], accepted["reply_id"])))
        assert view["status"] == "failed"
        assert view["output"] == {"verified": False, "published": False, "available": False}
        assert view["next_action"] == "review_or_restart"


async def test_recovery_shows_only_multiple_snapshot_versions_and_stops_after_revocation(repos, tmp_path):
    system = _enable(pages_system(tmp_path, repos, ScriptedModelAdapter()))
    async with system.lifespan(), clients(system) as (api, _, _):
        project, cid, device, binding = await _paired_conversation(api)
        private = "fixture-source-under-review"
        payload = _offer(cid, binding, [_source(EAST, private.encode()), _source(WEST, b"second document")])
        draft = await _stage(api, device, "recovery-many", payload)
        accepted = await _accept(api, cid, "recovery-many", draft)
        route = _route(cid, accepted["reply_id"])
        created = await response_json(api.get(route))
        assert created["workspace"]["kind"] == "workspace_snapshot"
        assert {item["relative_path"] for item in created["workspace"]["sources"]} == {EAST, WEST}
        assert all(item["page_ranges"] == [] for item in created["workspace"]["sources"])
        assert private not in str(created)
        assert (await api.delete(f"/projects/{project}/workspaces/{binding['id']}")).status_code == 200
        assert (await api.get(route)).status_code == 404
