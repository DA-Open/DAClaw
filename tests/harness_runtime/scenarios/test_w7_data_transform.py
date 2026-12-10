"""DE-1 through the HTTP task API and ordinary workers on both stores."""
import asyncio
import re
from pathlib import Path

import pytest

from harness.contracts import RunLane, TaskStatus
from harness.runtime.models import ScriptedModelAdapter, result_step, tool_step
from ..fakes import ACTOR
from ..unit.test_repositories import created, repos
from .test_data_analysis_end_to_end import tool_texts
from .test_delivery_feedback import api_client
from .test_w4_http_ops import response_json
from .test_w6_s4b_memory import setup

pytestmark = pytest.mark.asyncio


async def upload(api, path, key, content):
    return await response_json(api.put("/datasets/versions", params={"source_path": str(path)},
                                       headers={"Idempotency-Key": key}, content=content))


def pipeline(path, *, bad=False):
    return {
        "sources": {"arrivals": str(path)},
        "models": [
            {"name": "valid", "layer": "stg",
             "sql": "SELECT seats FROM source('arrivals') WHERE seats >= $floor",
             "parameters": {"floor": 0}},
            {"name": "capacity", "layer": "fct",
             "sql": "SELECT CAST(NULL AS BIGINT) AS seats FROM ref('valid')" if bad
             else "SELECT SUM(seats)::BIGINT AS seats FROM ref('valid')"},
        ],
        "output_model": "capacity",
    }


def submit(context):
    manifests = re.findall(r"transform_manifest: (art_[a-zA-Z0-9]+)", "\n".join(tool_texts(context)))
    assert manifests, tool_texts(context)
    return result_step("Converted the registered arrivals.", {"transform_manifest": manifests[-1]})


async def start(api, path, *, tool_calls=8, key="transform", max_tokens=10000):
    response = await api.post("/tasks", headers={"Idempotency-Key": key}, json={
        "goal": "Prepare a cleaned capacity table.",
        "capability_ref": "data_transform@1",
        "input_refs": [f"file:{path}"],
        "limits": {"max_tool_calls": tool_calls, "max_model_calls": 10, "max_total_tokens": max_tokens},
    })
    assert response.status_code == 202, response.text
    return response.json()["task_id"]


async def initial(api, system, model, path, *, tool_calls=8):
    def revise(context):
        assert "quality" in tool_texts(context)[-1], tool_texts(context)
        return tool_step(("de.run_pipeline", pipeline(path)))

    model._script.extend([tool_step(("de.run_pipeline", pipeline(path, bad=True))), revise, submit])
    # Leave token headroom for absolute paths in the three scripted model calls.
    task_id = await start(api, path, tool_calls=tool_calls, max_tokens=20_000)
    finished = await system.worker().run_once()
    assert finished.task_id == task_id
    return await system.tasks.get(ACTOR.scope_id, task_id)


@pytest.mark.parametrize("tool_calls, outcome", [(8, TaskStatus.SUCCEEDED), (1, TaskStatus.FAILED)])
async def test_transform_corrects_within_the_parent_budget(repos, tmp_path, tool_calls, outcome):
    path = tmp_path / "arrivals.csv"
    path.touch()
    model = ScriptedModelAdapter()
    system = setup(tmp_path, repos, model)
    async with system.lifespan(), api_client(system) as api:
        raw = await upload(api, path, "raw-one", b"seats\n2\n7\n")
        task = await initial(api, system, model, path, tool_calls=tool_calls)
        assert task.status == outcome, task.error
        logical = str(tmp_path / "derived_capacity.parquet")
        versions = await repos.subscriptions.current_versions(ACTOR.scope_id, [logical])
        if outcome is TaskStatus.FAILED:
            assert task.error.code == "budget_exhausted"
            assert task.error.message == "tool budget exhausted before a transformation passed"
            assert task.usage.tool_calls == task.usage.model_calls == 1
            assert not versions
        else:
            import pyarrow.parquet as parquet

            current = versions[logical]
            assert task.usage.tool_calls == 2
            assert task.usage.model_calls == 3
            assert current.payload["lineage"]["input_versions"][str(path)]["revision"] == raw["revision"]
            physical = Path(current.payload["version_path"])
            assert parquet.read_table(physical).to_pylist() == [{"seats": 9}]
            content = await response_json(api.get(f"/artifacts/{task.result_ref}"))
            assert "dbt_project.yml" in content["files"]


async def test_registered_pipeline_recovers_same_content_revision(repos, tmp_path):
    path = tmp_path / "arrivals.csv"
    path.touch()
    model = ScriptedModelAdapter()
    system = setup(tmp_path, repos, model)
    async with system.lifespan(), api_client(system) as api:
        await upload(api, path, "one", b"seats\n2\n7\n")
        task = await initial(api, system, model, path)
        assert task.status is TaskStatus.SUCCEEDED, task.error
        registration = f"/data-transforms/{task.id}/registration"
        followed = "/me/transform-watches"
        register = f"/data-transforms/{task.id}/register"
        assert (await response_json(api.get(registration)))["state"] == "available"
        assert (await response_json(api.get(followed)))["items"] == []
        chain, repeated = await asyncio.gather(response_json(api.post(register)), response_json(api.post(register)))
        assert chain["id"] == repeated["id"]
        assert (await response_json(api.get(registration)))["can_stop"]
        item, = (await response_json(api.get(followed)))["items"]
        assert item["id"] == chain["id"] and item["task_id"] == task.id
        assert item["title"] == "derived_capacity.parquet" and item["source_names"] == ["arrivals.csv"]
        assert item["paused"] is False and item["progress"] == "current"
        assert (await response_json(api.get(followed, headers={"Authorization": "Bearer other"})))["items"] == []
        logical = chain["subject_ref"]
        unrelated = await created(repos, key="unrelated-watch", lane=RunLane.BACKGROUND, priority=100,
                                  capability_ref="analysis_watch@1")
        foreground = await created(repos, key="foreground-rerun", priority=100, capability_ref="data_transform_rerun@1")
        runner = system.worker(lanes=(RunLane.BACKGROUND,), capabilities=("data_transform_rerun@1",))
        await upload(api, path, "two", b"seats\n3\n7\n")
        report = await runner.run_once()
        assert report.status is TaskStatus.SUCCEEDED, report.error
        second = (await repos.subscriptions.current_versions(ACTOR.scope_id, [logical]))[logical]
        assert (await response_json(api.get(registration)))["output_revision"] == second.seq
        assert (await response_json(api.post(f"/data-transforms/{task.id}/register")))["id"] == chain["id"]
        item, = (await response_json(api.get(followed)))["items"]
        assert item["id"] == chain["id"] and item["output_revision"] == second.seq
        assert (await system.tasks.get(ACTOR.scope_id, report.task_id)).usage.model_calls == 0

        bad = await upload(api, path, "three", b"unrelated\n1\n")
        assert (await runner.run_once()).status is TaskStatus.FAILED
        failed = await system.proactive.transform_status(ACTOR.scope_id, [logical])
        assert failed["reason"] == "upstream_transform_failed"
        assert failed["input_revisions"][str(path)] == bad["revision"]
        assert (await repos.subscriptions.current_versions(ACTOR.scope_id, [logical]))[logical].seq == second.seq

        repaired = await upload(api, path, "four", b"seats\n7\n3\n")
        assert (await runner.run_once()).status is TaskStatus.SUCCEEDED
        fourth = (await repos.subscriptions.current_versions(ACTOR.scope_id, [logical]))[logical]
        assert fourth.seq > second.seq and fourth.payload["sha256"] == second.payload["sha256"]
        assert fourth.payload["lineage"]["input_versions"][str(path)]["revision"] == repaired["revision"]
        assert await system.proactive.transform_status(ACTOR.scope_id, [logical]) is None
        assert second.payload["version_path"] == fourth.payload["version_path"]
        assert await system.transform.collect_prepared(grace_seconds=0) == []
        assert Path(fourth.payload["version_path"]).is_file()
        assert await runner.run_once() is None
        stopped = await response_json(api.patch(registration, json={"paused": True}))
        assert stopped["state"] == "stopped" and not stopped["can_register"]
        assert (await response_json(api.patch(registration, json={"paused": True}))) == stopped
        assert (await response_json(api.get(followed)))["items"][0]["paused"] is True
        assert (await response_json(api.post(register)))["id"] == chain["id"]
        assert (await response_json(api.get(followed)))["items"][0]["paused"] is True
        await upload(api, path, "five", b"seats\n30\n")
        assert await runner.run_once() is None
        assert (await response_json(api.patch(registration, json={"paused": False})))["state"] == "active"
        assert (await response_json(api.get(followed)))["items"][0]["paused"] is False
        assert (await runner.run_once()).status is TaskStatus.SUCCEEDED
        assert await runner.run_once() is None
        assert await system.worker(lanes=(RunLane.BACKGROUND,), capabilities=()).run_once() is None
        for untouched in unrelated, foreground:
            assert (await system.tasks.get(ACTOR.scope_id, untouched.id)).status is TaskStatus.QUEUED
        assert (await system.tasks.claim("default-background", [RunLane.BACKGROUND])).task_id == unrelated.id
        assert (await system.tasks.claim("default-foreground", [RunLane.FOREGROUND])).task_id == foreground.id


async def test_task_keeps_its_revision_when_identical_bytes_are_registered_again(repos, tmp_path):
    path = tmp_path / "arrivals.csv"
    path.touch()
    model = ScriptedModelAdapter()
    system = setup(tmp_path, repos, model)

    def stopped(context):
        assert "source revision was superseded" in tool_texts(context)[-1]
        return result_step("The input changed before this task could run.", {})

    model._script.extend([tool_step(("de.run_pipeline", pipeline(path))), stopped])
    async with system.lifespan(), api_client(system) as api:
        v1 = await upload(api, path, "one", b"seats\n2\n7\n")
        task_id = await start(api, path)
        original = await system.tasks.get(ACTOR.scope_id, task_id)
        v2 = await upload(api, path, "two", b"seats\n2\n7\n")
        assert v1["sha256"] == v2["sha256"] and v1["revision"] < v2["revision"]
        assert await start(api, path) == task_id
        assert (await system.tasks.get(ACTOR.scope_id, task_id)).input_refs == original.input_refs
        finished = await system.worker().run_once()
        assert finished.task_id == task_id and finished.status is TaskStatus.FAILED
        logical = str(tmp_path / "derived_capacity.parquet")
        assert not await repos.subscriptions.current_versions(ACTOR.scope_id, [logical])


async def test_two_sources_lock_parameters_and_all_revisions(repos, tmp_path):
    counts, regions = tmp_path / "arrivals.csv", tmp_path / "routes.csv"
    counts.touch()
    regions.touch()
    model = ScriptedModelAdapter()
    system = setup(tmp_path, repos, model)
    spec = {
        "sources": {"arrivals": str(counts), "routes": str(regions)},
        "models": [
            {"name": "registered", "layer": "stg",
             "sql": "SELECT * FROM source('arrivals') JOIN source('routes') USING (station)"},
            {"name": "regional", "layer": "int",
             "sql": "WITH good AS (SELECT * FROM ref('registered') WHERE seats >= $floor) "
                    "SELECT label, sum(seats)::BIGINT AS seats FROM good GROUP BY label",
             "parameters": {"floor": 3}},
            {"name": "capacity", "layer": "fct",
             "sql": "SELECT SUM(seats)::BIGINT AS seats FROM ref('regional')"},
        ],
        "output_model": "capacity",
    }
    model._script.extend([tool_step(("de.run_pipeline", spec)), submit])
    async with system.lifespan(), api_client(system) as api:
        first = await upload(api, counts, "count-one", b"station,seats\nA,2\nB,7\n")
        second = await upload(api, regions, "region-one", b"station,label\nA,north\nB,south\n")
        created = await api.post("/tasks", headers={"Idempotency-Key": "two-sources"}, json={
            "goal": "Summarize seat capacity by region.",
            "capability_ref": "data_transform@1",
            "input_refs": [f"file:{counts}", f"file:{regions}"],
        })
        assert created.status_code == 202, created.text
        report = await system.worker().run_once()
        assert report.status is TaskStatus.SUCCEEDED, report.error
        chain = await response_json(api.post(f"/data-transforms/{report.task_id}/register"))
        logical = chain["subject_ref"]
        original = (await repos.subscriptions.current_versions(ACTOR.scope_id, [logical]))[logical]
        assert {p: pin["revision"] for p, pin in original.payload["lineage"]["input_versions"].items()} == {
            str(counts): first["revision"], str(regions): second["revision"],
        }
        updated = await upload(api, regions, "region-two", b"station,label\nA,north\nB,south\n")
        rerunner = system.worker(lanes=(RunLane.BACKGROUND,))
        result = await rerunner.run_once()
        assert result.status is TaskStatus.SUCCEEDED, result.error
        after = (await repos.subscriptions.current_versions(ACTOR.scope_id, [logical]))[logical]
        assert {p: pin["revision"] for p, pin in after.payload["lineage"]["input_versions"].items()} == {
            str(counts): first["revision"], str(regions): updated["revision"],
        }
        assert original.payload["lineage"]["pipeline_version"] == after.payload["lineage"]["pipeline_version"]
        assert original.payload["lineage"]["run_key"] != after.payload["lineage"]["run_key"]
        assert original.payload["sha256"] == after.payload["sha256"]
        assert await rerunner.run_once() is None


async def test_prepared_output_stays_hidden_and_recovery_reaps_only_abandoned_bytes(repos, tmp_path):
    import asyncio
    import os

    from harness.contracts import utcnow
    from harness.personal.transform_types import PREPARE_SOURCE
    from ..fakes import Clock

    staged = asyncio.Event()
    wait = asyncio.Event()

    path = tmp_path / "arrivals.csv"
    path.touch()
    clock = Clock(utcnow())
    model = ScriptedModelAdapter([tool_step(("de.run_pipeline", pipeline(path))), submit])
    system = setup(tmp_path, repos, model, clock=clock)
    commit = system.tasks.commit

    async def interrupted(lease, outcome):
        assert outcome.status is TaskStatus.SUCCEEDED
        staged.set()
        await wait.wait()
        return await commit(lease, outcome)

    system.tasks.commit = interrupted
    async with system.lifespan(), api_client(system) as api:
        await upload(api, path, "one", b"seats\n2\n7\n")
        task_id = await start(api, path, max_tokens=30_000)
        attempt = asyncio.create_task(system.worker().run_once())
        try:
            async with asyncio.timeout(20):
                await staged.wait()
            receipt, = await repos.events.list(ACTOR.scope_id, task_id=task_id, source=PREPARE_SOURCE)
            physical = Path(receipt.payload["output"]["path"])
            # Control the filesystem clock independently of elapsed wall time.
            os.utime(physical, (clock.now.timestamp() - 10, clock.now.timestamp() - 10))
            assert physical.is_file()
            assert not await repos.subscriptions.current_versions(ACTOR.scope_id, [receipt.subject_ref])
            assert await system.transform.collect_prepared(grace_seconds=0) == []

            tools = ScriptedModelAdapter([tool_step(("files.read", {"path": str(physical)})),
                                          result_step("No prepared data was available.", {})])
            reader = setup(tmp_path, repos, tools, clock=clock)
            async with api_client(reader) as second:
                response = await second.post("/tasks", headers={"Idempotency-Key": "read-prepared"}, json={
                    "goal": "Read the indicated file.", "capability_ref": "document_draft@1",
                })
                assert response.status_code == 202, response.text
                await reader.worker().run_once()
                assert "dataset is no longer authorized" in tool_texts(tools.calls[-1])[-1]
        finally:
            attempt.cancel()
            await asyncio.gather(attempt, return_exceptions=True)
        clock.advance(system.config.lease_ttl_sec + 1)
        assert await repos.tasks.reclaim_expired(clock(), system.config.max_attempts) == 1
        def resume(context):
            assert "earlier attempt's prepared output cannot be submitted" in context.messages[0]["content"]
            return tool_step(("de.run_pipeline", pipeline(path)))

        resumed_model = ScriptedModelAdapter([resume, submit])
        rebooted = setup(tmp_path, repos, resumed_model, clock=clock)
        assert await rebooted.transform.collect_prepared(grace_seconds=0) == [physical]
        assert not physical.exists()
        assert not await repos.subscriptions.current_versions(ACTOR.scope_id, [receipt.subject_ref])
        resumed = await rebooted.worker().run_once()
        assert resumed.task_id == task_id and resumed.status is TaskStatus.SUCCEEDED, resumed.error
        versions = await repos.subscriptions.current_versions(ACTOR.scope_id, [receipt.subject_ref])
        assert versions[receipt.subject_ref].payload["sha256"] == receipt.payload["output"]["sha256"]
        assert versions[receipt.subject_ref].payload["initial"]
