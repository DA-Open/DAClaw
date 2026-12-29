"""Registered sources can opt into verified versioned data-card overviews."""
import asyncio
import json
from pathlib import Path

import pytest

from harness.context.builder import TRIGGER_HEADER
from harness.contracts import TaskStatus
from harness.runtime.models import ScriptedModelAdapter, result_step, tool_step
from scripts.harness.local_table_overview import LocalTableOverview
from ..fakes import ACTOR
from ..unit.test_repositories import repos  # noqa: F401
from .test_data_workflow_reuse import analyze
from .test_dialogue import clients
from .test_v4_data_workflows import project_source
from .test_w4_http_ops import response_json
from .test_w6_s4b_memory import setup
from .test_w7_data_transform import pipeline, upload


pytestmark = pytest.mark.asyncio


def card_steps(path, expected_version):
    def write(context):
        output = json.loads([m["content"] for m in context.messages if m.get("role") == "tool"][-1].splitlines()[1])
        brief = context.messages[1]["content"].partition(TRIGGER_HEADER)[2]
        trigger, _ = json.JSONDecoder().raw_decode(brief)
        assert trigger["data_version"] == str(expected_version), trigger
        card = {"schema_version": "1", "subject_ref": str(path), "data_version": trigger["data_version"],
            "meaning_source": "computed", "profile_action_id": output["action_id"], "profile": output["profile"],
            "inferences": []}
        return tool_step(("artifacts.write", {"name": "data_card", "media_type": "application/json",
                                              "content": json.dumps(card)}))

    def submit(context):
        output = [m["content"] for m in context.messages if m.get("role") == "tool" and "wrote artifact" in m["content"]][-1]
        return result_step("数据统计完成", {"data_card": output.split(" as ")[1].split(" ")[0]})

    return [tool_step(("data.profile", {"path": str(path)})), write, submit]


async def test_registered_directory_overview_can_query_the_trigger_snapshot(repos, tmp_path):
    source = tmp_path / "sales.csv"
    source.write_bytes(b"amount\n12\n8\n")

    class WithQuery(LocalTableOverview):
        async def next_step(self, context, **kwargs):
            tools = [m for m in context.messages if m["role"] == "tool"]
            if len(tools) == 1:
                return tool_step(("data.connect", {"path": str(source), "name": "sales"}))
            if len(tools) == 2:
                return tool_step(("data.query", {"sql": "SELECT SUM(amount) AS total FROM sales"}))
            return await super().next_step(context, **kwargs)

    model = WithQuery(ACTOR.scope_id)
    system = setup(tmp_path, repos, model)
    model.bind(system)
    async with system.lifespan(), clients(system) as (api, _, __):
        pid = (await response_json(api.post("/projects", json={"name": "overview"})))["id"]
        sid = (await response_json(api.post(f"/projects/{pid}/sources", json={"path": str(source)})))["id"]
        url = f"/projects/{pid}/sources/{sid}"
        await response_json(api.put(url + "/versions", headers={"Idempotency-Key": "first"}, content=source.read_bytes()))
        assert (await response_json(api.post(url + "/overview")))["status"] == "queued"
        source.write_bytes(b"amount\n999\n")
        report = await system.worker(lanes=("background",)).run_once()
        assert report.status is TaskStatus.SUCCEEDED
        query, = [a for a in await repos.actions.list_for_task(report.task_id) if a.tool == "data.query"]
        receipt = json.loads((await system.artifacts.read(query.result_ref, ACTOR)).content)
        assert receipt["status"] == "succeeded" and "| 20 |" in receipt["summary"]


@pytest.mark.parametrize("phase", ["before", "replay"])
async def test_overview_requires_the_uploaded_revision_even_with_equal_statistics(repos, tmp_path, monkeypatch, phase):
    from harness.tools.connectors.data_profile import DataProfileConnector

    model = LocalTableOverview(ACTOR.scope_id)
    system = setup(tmp_path, repos, model)
    model.bind(system)
    async with system.lifespan(), clients(system) as (api, _, __):
        pid = (await response_json(api.post("/projects", json={"name": "overview"})))["id"]
        data = b"amount,kind\n12,a\n8,b\n"
        uploaded = await response_json(api.post(f"/projects/{pid}/uploads", params={"filename": "sales.csv"},
                                            headers={"Idempotency-Key": "upload"}, content=data))
        overview = f"/projects/{pid}/sources/{uploaded['source_id']}/overview"
        assert (await response_json(api.post(overview)))["status"] == "queued"
        sub, = [s for s in await repos.subscriptions.list_for_scope(ACTOR.scope_id) if s.capability_ref == "data_card@1"]
        event = (await repos.subscriptions.current_versions(ACTOR.scope_id, [sub.subject_ref]))[sub.subject_ref]
        snapshot = Path(event.payload["version_path"])
        assert snapshot.is_relative_to(tmp_path) and snapshot.read_bytes() == data

        def replace_snapshot(content):
            replacement = tmp_path / "replacement.csv"
            replacement.write_bytes(content)
            replacement.replace(snapshot)

        if phase == "before":
            replace_snapshot(data.replace(b"12", b"36"))
        else:
            original = DataProfileConnector.replay

            async def changed(self, call):
                replace_snapshot(b"amount,kind\n8,b\n12,a\n")
                return await original(self, call)

            monkeypatch.setattr(DataProfileConnector, "replay", changed)
        report = await system.worker(lanes=("background",)).run_once()
        assert snapshot.read_bytes() != data
        assert report.status is TaskStatus.FAILED
        profiles = [a for a in await repos.actions.list_for_task(report.task_id) if a.tool == "data.profile"]
        assert profiles and all((a.status.value == "succeeded") == (phase == "replay") for a in profiles)
        current = (await response_json(api.get(overview)))["current"]
        assert current["status"] == "failed" and current["verified"] is False
        assert current["tables"] == [] and "metrics" not in current
        if phase == "before":
            receipt = json.loads((await system.artifacts.read(profiles[0].result_ref, ACTOR)).content)
            assert receipt["error"]["code"] == "forbidden"
        else:
            assert current["reason"] == "verification_failed"


async def test_project_data_overview_no_baseline_runs_verified_versions_and_respects_revocation(repos, tmp_path):
    model = LocalTableOverview(ACTOR.scope_id)
    system = setup(tmp_path, repos, model)
    model.bind(system)
    async with system.lifespan(), clients(system) as (api, peer, _):
        project = (await response_json(api.post("/projects", json={"name": "合成项目"})))["id"]
        upload_path = f"/projects/{project}/uploads"
        uploaded = await response_json(api.post(upload_path, params={"filename": "demo.csv"},
            headers={"Idempotency-Key": "new-file"}, content=b"amount,quality\n12,pass\n8,pass\n"))
        source_id = uploaded["source_id"]
        source_url = f"/projects/{project}/sources/{source_id}"
        overview = source_url + "/overview"
        private = await system.dialogue.store.get("attachments", uploaded["id"], ACTOR)
        v1 = uploaded["revision"]
        assert (await response_json(api.get(overview)))["status"] == "not_registered"
        assert (await peer.get(overview)).status_code == 404
        assert (await peer.post(overview)).status_code == 404
        configured = await asyncio.gather(*[response_json(api.post(overview)) for _ in range(2)])
        assert all(r["registered"] and r["status"] == "queued" for r in configured), configured
        subs = [s for s in await repos.subscriptions.list_for_scope(ACTOR.scope_id) if s.capability_ref == "data_card@1"]
        sub, = subs
        assert sub.baseline_ref is None
        assert all(item["id"] != sub.id for item in (await response_json(peer.get("/subscriptions"))))

        worker = system.worker(lanes=("background",))
        first = await worker.run_once()
        assert first.status == TaskStatus.SUCCEEDED, first.error
        health = await response_json(api.get(overview))
        assert health["status"] == "ready" and health["current"]["revision"] == v1
        assert health["current"]["tables"] == [{"rows": 2, "columns": 2, "missing_cells": 0}]
        assert len(await system.delivery.inbox(ACTOR.scope_id)) == 1
        first_inbox, = await system.delivery.inbox(ACTOR.scope_id)
        assert first_inbox.source_versions[private["logical"]].revision == v1

        change = await response_json(api.put(source_url + "/versions",
            headers={"Idempotency-Key": "changed-only-values"}, content=b"amount,quality\n24,pass\n8,\n"))
        v2 = change["revision"]
        assert v2 > v1 and len(change["tasks"]) == 1
        await response_json(api.patch(overview, json={"delivery_mode": "silent"}))
        second = await worker.run_once()
        assert second.status == TaskStatus.SUCCEEDED, second.error
        listing = await response_json(api.get(overview + "/runs"))
        assert [row["revision"] for row in listing["items"]] == [v2, v1]
        assert listing["items"][0]["tables"] == [{"rows": 2, "columns": 2, "missing_cells": 1}]
        assert listing["items"][1]["tables"] == [{"rows": 2, "columns": 2, "missing_cells": 0}]
        assert listing["items"][0]["metrics"] == [{"table": 1, "field": "amount", "min": 8, "max": 24, "mean": 16}]
        assert listing["items"][1]["metrics"] == [{"table": 1, "field": "amount", "min": 8, "max": 12, "mean": 10}]
        assert (await response_json(api.get(overview)))["status"] == "silent"
        assert not await system.delivery.inbox(ACTOR.scope_id)
        history = await system.delivery.read(ACTOR.scope_id, first_inbox.id, explicit=True, actor_id=ACTOR.actor_id)
        assert history["data_version"] == str(v1)
        assert "card" not in history and history["overview"]["tables"][0]["rows"] == 2
        assert not any(token in json.dumps(history) for token in ("top_values", "subject_ref", "inferences", "version_path"))
        assert (await peer.get(overview + "/runs")).status_code == 404
        await response_json(api.delete(source_url))
        assert (await api.get(overview + "/runs")).status_code == 404
        assert (await api.get("/artifacts/" + first.result_ref)).status_code == 404


async def test_derived_overview_hides_old_current_after_failure_and_recovers_after_valid_version(repos, tmp_path):
    path = tmp_path / "orders.csv"
    path.touch()
    model = ScriptedModelAdapter()
    system = setup(tmp_path, repos, model)
    async with system.lifespan(), clients(system) as (api, _, __):
        project, cid, source = await project_source(api, path)
        await upload(api, path, "ready-for-first-report", b"seats\n20\n18\n")
        flow_url = f"/conversations/{cid}/data-workflows"
        original = await response_json(api.post(flow_url, headers={"Idempotency-Key": "original"},
            json={"transform": "整理订单", "analysis": "报告合计", "source_ids": [source]}))
        historic = await analyze(system, model, api, cid, original["id"], pipeline(path))
        final = await response_json(api.get(flow_url + "/" + original["id"]))
        await response_json(api.post(f"/data-transforms/{original['id']}/register"))
        output = await repos.subscriptions.event(ACTOR.scope_id, final["version_event"])
        overview = f"/projects/{project}/sources/{final['source_id']}/overview"
        job = await response_json(api.post(overview))
        assert job["registered"] and job["revision"] == output.seq
        model._script.extend(card_steps(output.subject_ref, output.seq))
        worker = system.worker(lanes=("background",))
        report = await worker.run_once()
        assert report.status == TaskStatus.SUCCEEDED, report.error
        assert (await response_json(api.get(overview)))["status"] == "ready"

        await upload(api, path, "missing-column", b"wrong\n100\n200\n")
        failed = await worker.run_once()
        assert failed.status == TaskStatus.FAILED, failed.error
        await system.scheduler.tick()
        active = await response_json(api.get(overview))
        assert active["status"] == "failed" and active["reason"] == "upstream_transform_failed"
        assert active["current"] is None and not await system.delivery.inbox(ACTOR.scope_id)
        runs = (await response_json(api.get(overview + "/runs")))["items"]
        assert any(run["verified"] and run["revision"] == output.seq and not run["is_current"] for run in runs)
        timeline = await response_json(api.get(f"/conversations/{cid}/messages"))
        old = next(item for item in timeline["items"] if item["id"] == historic["id"])
        assert old["text"] == historic["text"] and "38" in old["text"]
        evidence = (await response_json(api.get(f"/conversations/{cid}/messages/{historic['id']}/artifacts?evidence=details")))["evidence"]
        assert evidence["output"]["revision"] == output.seq and evidence["output"]["rows"] == [["38"]]

        await upload(api, path, "repaired", b"seats\n70\n46\n")
        repaired = await worker.run_once()
        assert repaired.status == TaskStatus.SUCCEEDED, repaired.error
        result = (await repos.subscriptions.current_versions(ACTOR.scope_id, [output.subject_ref]))[output.subject_ref]
        assert result.seq > output.seq
        await system.scheduler.tick()
        model._script.extend(card_steps(output.subject_ref, result.seq))
        refreshed = await worker.run_once()
        assert refreshed.status == TaskStatus.SUCCEEDED, refreshed.error
        view = await response_json(api.get(overview))
        assert view["status"] == "ready" and view["revision"] == result.seq and view["current"]["verified"]
        assert view["current"]["metrics"] == [{"table": 1, "field": "seats", "min": 116, "max": 116, "mean": 116}]
        timeline = await response_json(api.get(f"/conversations/{cid}/messages"))
        assert next(item for item in timeline["items"] if item["id"] == historic["id"])["text"] == historic["text"]
