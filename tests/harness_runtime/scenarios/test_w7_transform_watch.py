"""Watch consumes only the currently covered transformation revision."""
import asyncio
from datetime import timedelta

import pytest

from harness.contracts import RunLane, TaskStatus, utcnow
from harness.runtime.models import ScriptedModelAdapter, tool_step

from ..fakes import ACTOR, Clock
from ..int1_kit import PilotScript
from ..unit.test_repositories import repos
from .test_data_analysis_end_to_end import query_refs
from .test_delivery_feedback import api_client
from .test_w4_http_ops import response_json
from .test_w5_da1_analysis import annotated, outlet, published_archive, query_rows
from .test_w6_s4b_memory import post, result, setup, write
from .test_w7_data_transform import initial, upload


async def watch(api, logical, baseline, clock, *, schedule=None):
    hour = clock().hour
    return await response_json(api.post("/subscriptions", json={
        "goal": "核对阅览室座位数变化", "subject_ref": logical, "resources": [logical],
        "capability_ref": "analysis_watch@1", "event_filter": {"kind": "source_changed"},
        "baseline_ref": baseline, "watch": {"query_index": 0, "column": "seats",
                                           "min_relative_change": 0.01},
        "schedule": schedule, "quiet_hours": [hour, (hour + 2) % 24],
    }))


async def runtime_watch(api, watch_id):
    status = await response_json(api.get("/runtime/status"))
    return next(item for item in status["subscriptions"] if item["id"] == watch_id)


async def check(api, watch_id):
    return await response_json(api.post(f"/subscriptions/{watch_id}/check"))


@pytest.mark.asyncio
@pytest.mark.parametrize("finish", ["recover-same-content", "revoke"])
async def test_watch_reports_transform_failure_without_using_last_good_data(repos, tmp_path, monkeypatch, finish):
    path = tmp_path / "arrivals.csv"
    path.touch()
    now = utcnow()
    clock = Clock(now.replace(second=0, microsecond=0) + timedelta(minutes=5 - now.minute % 5))
    model = ScriptedModelAdapter()
    pilot = PilotScript()
    system = setup(tmp_path, repos, model, clock=clock)
    background = system.worker(lanes=[RunLane.BACKGROUND])

    def analysis(ctx):
        ref, = query_refs(ctx)
        (period, seats), = query_rows(ctx, ref)
        assert seats == "9"
        return write(f"{period} 期间可用座位数为 {annotated(seats, outlet('seats', ref, 'seats', 0, period))}。")

    def queue_watch():
        pilot.watch(clock)
        model._script.extend(pilot.steps)
        pilot.steps.clear()

    async def output_version(logical):
        return (await repos.subscriptions.current_versions(ACTOR.scope_id, [logical]))[logical]

    async with system.lifespan(), api_client(system) as api:
        await upload(api, path, "v1", b"seats\n2\n7\n")
        original = await initial(api, system, model, path)
        assert original.status is TaskStatus.SUCCEEDED, original.error
        registration = await api.post(f"/data-transforms/{original.id}/register")
        assert registration.status_code == 201, registration.text
        chain = registration.json()
        logical = chain["subject_ref"]
        model._script.extend([
            tool_step(("data.connect", {"path": logical, "name": "capacity"})),
            tool_step(("data.query", {"sql": "SELECT '2030-04' AS period, seats FROM capacity"})),
            analysis, lambda ctx: result(ctx, "recompute"),
        ])
        queued = await post(api, logical, "capacity-baseline", "按当前数据统计 2030-04 的可用座位数。")
        assert (await system.worker().run_once()).status is TaskStatus.SUCCEEDED
        baseline, archive = await published_archive(api, queued["task_id"])
        assert archive["sources"][0]["path"] == logical
        immediate = await watch(api, logical, baseline, clock)
        scheduled = await watch(api, logical, baseline, clock, schedule="*/5 * * * *")

        clock.advance(1)
        await upload(api, path, "v2", b"seats\n3\n7\n")
        rerun = await background.run_once()
        assert rerun.status is TaskStatus.SUCCEEDED
        assert (await system.tasks.get(ACTOR.scope_id, rerun.task_id)).usage.model_calls == 0
        second = await output_version(logical)
        await system.scheduler.tick()
        queue_watch()
        checked = await background.run_once()
        assert checked.status is TaskStatus.SUCCEEDED
        assert (await system.tasks.get(ACTOR.scope_id, checked.task_id)).subscription_id == immediate["id"]
        assert pilot.observations[-1]["recompute"]["threshold"]["new"] == 10

        clock.advance(299)
        await system.scheduler.tick()
        (pending,) = await repos.tasks.recent_subscription_tasks(
            ACTOR.scope_id, scheduled["id"], terminal=False, limit=2,
        )
        assert pending.trigger_type == "schedule"
        pause_commit, return_to_commit = asyncio.Event(), asyncio.Event()
        commit = repos.tasks.commit

        async def commit_after_upload(lease, outcome, now, **options):
            if lease.task_id == pending.id:
                assert outcome.status is TaskStatus.SUCCEEDED and options.get("inbox") is not None
                pause_commit.set()
                await asyncio.wait_for(return_to_commit.wait(), timeout=10)
            return await commit(lease, outcome, now, **options)

        monkeypatch.setattr(repos.tasks, "commit", commit_after_upload)
        queue_watch()
        late = asyncio.create_task(background.run_once())
        try:
            await asyncio.wait_for(pause_commit.wait(), timeout=10)
            third = await upload(api, path, "v3", b"bad_column\n8\n")
            pending_status = await runtime_watch(api, scheduled["id"])
            active = pending_status["upstream_transform"]
            assert pending_status["state"] == "checking"
            assert active["reason"] == "upstream_transform_pending"
            assert active["input_revisions"] == {str(path): third["revision"]}
            assert active["output_revision"] == second.seq
            assert (await check(api, scheduled["id"]))["reason"] == "upstream_transform_pending"
            assert not await response_json(api.get("/inbox"))
        finally:
            return_to_commit.set()
            late_result = await late
        assert late_result.task_id == pending.id
        assert late_result.status is TaskStatus.FAILED
        assert late_result.result_ref is None
        assert not await repos.delivery.list(ACTOR.scope_id, subscription_id=scheduled["id"])

        snap = await response_json(api.get("/inbox?snapshot=true"))
        failed = await background.run_once()
        assert failed.status is TaskStatus.FAILED
        assert (await system.tasks.get(ACTOR.scope_id, failed.task_id)).subscription_id == chain["id"]
        assert (await output_version(logical)).id == second.id
        page = await response_json(api.get("/inbox", params={"after": snap["cursor"]}))
        change, = page["changes"]
        failure = change["item"]
        assert change["type"] == "upsert"
        assert failure["kind"] == "transform_failure" and failure["task_id"] == failed.task_id
        assert failure["upstream_transform"]["input_revisions"] == {str(path): third["revision"]}
        assert failure["upstream_transform"]["output_revision"] == second.seq
        assert (await response_json(api.get("/inbox?snapshot=true")))["items"] == [failure]
        assert not await response_json(api.get("/inbox?delivery_history=true"))
        pointer = f"/inbox/{failure['id']}/result"
        opened = await response_json(api.get(pointer))
        assert opened["status"] == "pending" and opened["summary"] == failure["summary"]
        ack = f"/inbox/{failure['id']}/ack"
        read = await response_json(api.post(ack, json={"status": "read"}))
        repeated = await response_json(api.post(ack, json={"status": "read"}))
        assert read == repeated and read["status"] == "read"
        (update,) = (await response_json(api.get("/inbox", params={"after": page["cursor"]})))["changes"]
        assert update["type"] == "upsert" and update["item"]["status"] == "read"
        assert (await response_json(api.get(pointer)))["status"] == "read"
        assert opened["decision"]["rationale"] == failure["summary"] and failure["created_at"]
        terminal = "handled" if finish == "recover-same-content" else "ignored"
        marked = await response_json(api.post(ack, json={"status": terminal}))
        assert marked["status"] == terminal
        assert marked["backfill_label"] == ("useful" if terminal == "handled" else "not_useful")
        explicit = await response_json(api.post(ack, json={"label": "harmful", "expected_feedback_version": 0}))
        assert explicit["status"] == terminal and explicit["feedback_version"] == 1
        assert explicit["backfill_label"] == "harmful"
        restarted = setup(tmp_path, repos, ScriptedModelAdapter(), clock=clock)
        async with api_client(restarted) as reopened:
            page = await response_json(reopened.get("/inbox?snapshot=true"))
            assert page["items"][0]["status"] == terminal
        assert (await api.get(pointer, headers={"Authorization": "Bearer other"})).status_code == 404
        assert (await api.post(ack, headers={"Authorization": "Bearer other"}, json={"status": terminal})).status_code == 404

        clock.advance(300)
        await system.scheduler.tick()
        rejected = await check(api, scheduled["id"])
        assert rejected["reason"] == "upstream_transform_failed" and rejected["tasks"] == []
        records = await repos.subscriptions.decisions(ACTOR.scope_id, scheduled["id"])
        assert any(row.decision == "skip" and row.reason == rejected["reason"] for row in records)
        assert await background.run_once() is None
        assert len(pilot.observations) == 2
        assert (await response_json(api.get("/inbox", params={"after": page["cursor"]})))["changes"] == []

        if finish == "revoke":
            await response_json(api.delete(f"/subscriptions/{chain['id']}"))
        else:
            fourth = await upload(api, path, "v4", b"seats\n7\n3\n")
            assert (await background.run_once()).status is TaskStatus.SUCCEEDED
            recovered = await output_version(logical)
            assert recovered.seq > second.seq and recovered.payload["sha256"] == second.payload["sha256"]
            assert recovered.payload["lineage"]["input_versions"][str(path)]["revision"] == fourth["revision"]
            assert "upstream_transform" not in await runtime_watch(api, scheduled["id"])
            assert (await check(api, scheduled["id"]))["reason"] == "unchanged_source"
            await system.scheduler.tick()
            queue_watch()
            checked = await background.run_once()
            assert checked.status is TaskStatus.SUCCEEDED
            assert (await system.tasks.get(ACTOR.scope_id, checked.task_id)).subscription_id == immediate["id"]
            assert pilot.observations[-1]["recompute"]["threshold"]["new"] == 10

        changes = (await response_json(api.get("/inbox", params={"after": page["cursor"]})))["changes"]
        gone, = [row for row in changes if row["id"] == failure["id"]]
        assert gone["type"] == "remove" and "item" not in gone
        assert (await api.get(pointer)).status_code == 404
        assert (await api.post(ack, json={"status": terminal})).status_code == 404
