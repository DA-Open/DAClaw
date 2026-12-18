"""Report notices pin actual historical inputs and never enqueue on review."""
from dataclasses import replace

import pytest

from harness.contracts import FeatureFlags, TaskStatus
from harness.runtime.models import ScriptedModelAdapter, tool_step

from ..fakes import ACTOR
from ..unit.test_repositories import repos
from .test_dialogue import clients
from .test_v4_data_workflows import (
    analysis_result, annotated, outlet, pipeline, project_source, query_refs, response_json, setup, submit, upload, write,
)


@pytest.mark.asyncio
async def test_report_updates_follow_the_verified_original_version_and_current_grant(repos, tmp_path):
    path = tmp_path / "monthly.csv"
    path.touch()
    model = ScriptedModelAdapter([tool_step(("de.run_pipeline", pipeline(path))), submit])
    system = setup(tmp_path, repos, model)
    flags = system.policy.features.get(ACTOR.scope_id, FeatureFlags())
    system.policy.features[ACTOR.scope_id] = flags.model_copy(update={"dialogue_recovery": True})
    system.config = replace(system.config, project_report_updates=True)
    async with system.lifespan(), clients(system) as (api, peer, outsider):
        project, cid, source = await project_source(api, path)
        flow = await response_json(api.post(f"/conversations/{cid}/data-workflows",
                                            headers={"Idempotency-Key": "original-report"}, json={
                                                "transform": "Summarize arrivals", "analysis": "Read total seats",
                                                "source_ids": [source],
                                            }))
        worker = system.worker()
        assert (await worker.run_once()).status is TaskStatus.SUCCEEDED
        await system.dialogue.workflows.advance_ready()
        flow_state = await response_json(api.get(f"/conversations/{cid}/data-workflows/{flow['id']}"))
        event = await repos.subscriptions.event(ACTOR.scope_id, flow_state["version_event"])

        def write_total(context):
            query, = query_refs(context)
            return write("总计 " + annotated("9", outlet("seats", query, "seats", 0, "2030-04")))

        model._script.extend([
            tool_step(("data.connect", {"path": event.subject_ref, "name": "capacity"})),
            tool_step(("data.query", {"sql": "SELECT '2030-04' AS period, seats FROM capacity"})),
            write_total, lambda context: analysis_result(context, "recompute"),
        ])
        completed = await worker.run_once()
        assert completed.status is TaskStatus.SUCCEEDED
        report = await system.dialogue.store.run_entry(completed.task_id)
        reply = report["id"] + ":assistant"
        parent = f"/conversations/{cid}/messages/{reply}"
        route = parent + "/report-updates"
        recovery = await response_json(api.get(parent + "/recovery"))
        assert recovery["report_updates_available"] is True
        started_calls = len(model.calls)
        initial = await response_json(api.get(route))
        assert initial["status"] == "current" and initial["changes"] == []

        await upload(api, path, "revision-b", b"seats\n20\n70\n")
        changed = await response_json(api.get(route))
        assert changed["status"] == "changed" and changed["fingerprint"]
        assert changed == await response_json(api.get(route))
        delta, = changed["changes"]
        assert delta["source_id"] == source and delta["current_revision"] > delta["used_revision"]
        assert str(tmp_path) not in str(changed)

        seen = await response_json(api.patch(route, json={"seen_fingerprint": changed["fingerprint"]}))
        assert seen["status"] == "seen"
        assert (await response_json(api.get(route)))["status"] == "seen"
        paused = await response_json(api.patch(route, json={"paused": True}))
        assert paused["status"] == "paused" and paused["changes"] == []
        await upload(api, path, "revision-a-bytes-again", b"seats\n2\n7\n")
        assert (await response_json(api.get(route)))["status"] == "paused"
        resumed = await response_json(api.patch(route, json={"paused": False}))
        assert resumed["status"] == "changed" and resumed["fingerprint"] != changed["fingerprint"]
        assert (await api.patch(route, json={"seen_fingerprint": changed["fingerprint"]})).status_code == 409
        assert (await response_json(api.get(route))) == resumed
        await response_json(api.put("/me/proactive-pause", json={"paused": True}))
        globally_paused = await response_json(api.get(route))
        assert globally_paused["status"] == "paused" and globally_paused["watch_paused"]
        await response_json(api.put("/me/proactive-pause", json={"paused": False}))
        assert (await response_json(api.get(route))) == resumed

        for denied in (peer, outsider):
            assert (await denied.get(route)).status_code == 404
            assert (await denied.patch(route, json={"paused": True})).status_code == 404
        assert (await api.delete(f"/projects/{project}/sources/{source}")).status_code == 200
        assert (await api.get(route)).status_code == 404
        assert await worker.run_once() is None and len(model.calls) == started_calls
