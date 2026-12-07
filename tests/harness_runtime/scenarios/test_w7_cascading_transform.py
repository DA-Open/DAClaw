"""Watch follows failures through more than one registered transformation."""

from datetime import timedelta

import pytest

from harness.contracts import RunLane, TaskStatus, utcnow
from harness.runtime.models import ScriptedModelAdapter, tool_step

from ..fakes import ACTOR, Clock
from ..unit.test_repositories import repos
from .test_data_analysis_end_to_end import query_refs
from .test_delivery_feedback import api_client
from .test_w4_http_ops import response_json
from .test_w5_da1_analysis import annotated, outlet, published_archive, query_rows
from .test_w6_s4b_memory import post, result, setup, write
from .test_w7_data_transform import pipeline, submit, upload
from .test_w7_transform_watch import check, runtime_watch, watch


async def transform(api, system, model, spec, name):
    model._script.extend([tool_step(("de.run_pipeline", spec)), submit])
    created = await api.post("/tasks", headers={"Idempotency-Key": name}, json={
        "goal": "Prepare a dataset of available seats.",
        "capability_ref": "data_transform@1",
        "input_refs": [f"file:{path}" for path in spec["sources"].values()],
    })
    assert created.status_code == 202, created.text
    finished = await system.worker().run_once()
    assert finished.task_id == created.json()["task_id"]
    assert finished.status is TaskStatus.SUCCEEDED, finished.error
    return await response_json(api.post(f"/data-transforms/{finished.task_id}/register"))


@pytest.mark.asyncio
@pytest.mark.parametrize("first", ["pending", "failed"])
async def test_watch_identifies_nested_failure_before_any_pending_sibling(repos, tmp_path, first):
    other = "pending" if first == "failed" else "failed"
    order = (first, other)
    clock = Clock(utcnow().replace(second=0, microsecond=0) + timedelta(minutes=5))
    model = ScriptedModelAdapter()
    system = setup(tmp_path, repos, model, clock=clock)

    def analysis(ctx):
        ref, = query_refs(ctx)
        (period, seats), = query_rows(ctx, ref)
        assert seats == "5"
        return write(f"{period} 期间可用座位数为 {annotated(seats, outlet('seats', ref, 'seats', 0, period))}。")

    async with system.lifespan(), api_client(system) as api:
        raw, parents = {}, {}
        for index, expected in enumerate(order):
            folder = tmp_path / str(index)
            folder.mkdir()
            path = raw[expected] = folder / "arrivals.csv"
            path.touch()
            await upload(api, path, "one", b"seats\n2\n" if expected == "pending" else b"seats\n3\n")
            parents[expected] = await transform(api, system, model, pipeline(path), f"prepare-{expected}")
        parent_paths = {name: parents[name]["subject_ref"] for name in order}
        combined = await transform(api, system, model, {
            "sources": parent_paths,
            "models": [
                {"name": "all_seats", "layer": "stg",
                 "sql": "SELECT seats FROM source('failed') UNION ALL SELECT seats FROM source('pending')"},
                {"name": "combined", "layer": "fct",
                 "sql": "SELECT sum(seats)::BIGINT AS seats FROM ref('all_seats')"},
            ],
            "output_model": "combined",
        }, "prepare-combined")
        logical = combined["subject_ref"]
        published = await repos.subscriptions.current_versions(ACTOR.scope_id, [logical, *parent_paths.values()])
        model._script.extend([
            tool_step(("data.connect", {"path": logical, "name": "combined"})),
            tool_step(("data.query", {"sql": "SELECT '2031-04' AS period, seats FROM combined"})),
            analysis, lambda ctx: result(ctx, "recompute"),
        ])
        baseline_task = await post(api, logical, "combined-baseline", "按当前数据列出 2031-04 的可用座位数。")
        baseline_result = await system.worker().run_once()
        assert baseline_result.status is TaskStatus.SUCCEEDED, baseline_result.error
        baseline, _ = await published_archive(api, baseline_task["task_id"])
        subscription = await watch(api, logical, baseline, clock, schedule="*/5 * * * *")

        clock.advance(1)
        failed_raw = await upload(api, raw["failed"], "two", b"unexpected_column\n5\n")
        clock.advance(1)
        await upload(api, raw["pending"], "two", b"seats\n7\n")
        assert (await check(api, subscription["id"]))["reason"] == "upstream_transform_pending"
        failed = await system.worker(lanes=[RunLane.BACKGROUND]).run_once()
        assert failed.status is TaskStatus.FAILED
        assert (await system.tasks.get(ACTOR.scope_id, failed.task_id)).subscription_id == parents["failed"]["id"]

        checked = await check(api, subscription["id"])
        assert checked["reason"] == "upstream_transform_failed" and checked["tasks"] == []
        status = checked["upstream_transform"]
        assert status["chain_id"] == combined["id"] and status["logical_path"] == logical
        assert status["output_revision"] == published[logical].seq
        assert status["input_revisions"] == {p: published[p].seq for p in parent_paths.values()}
        assert status["failure_chain_id"] == parents["failed"]["id"]
        assert status["failure_logical_path"] == parent_paths["failed"] and status["task_id"] == failed.task_id
        cause = await repos.subscriptions.event(ACTOR.scope_id, status["failure_event_id"])
        assert cause.task_id == failed.task_id
        assert cause.payload["input_versions"][str(raw["failed"])]["revision"] == failed_raw["revision"]

        clock.advance(600)
        await system.scheduler.tick()
        assert any(row.reason == "upstream_transform_failed" and row.decision == "skip"
                   for row in await repos.subscriptions.decisions(ACTOR.scope_id, subscription["id"]))
        assert not await repos.tasks.recent_subscription_tasks(
            ACTOR.scope_id, subscription["id"], terminal=False, limit=2,
        )
        current = await runtime_watch(api, subscription["id"])
        assert current["state"] == "failed" and current["upstream_transform"] == status
        item, = (await response_json(api.get("/inbox?snapshot=true")))["items"]
        assert item["kind"] == "transform_failure" and item["subscription_id"] == parents["failed"]["id"]

        await response_json(api.delete(f"/subscriptions/{parents['pending']['id']}"))
        denied = await api.post(f"/subscriptions/{subscription['id']}/check")
        assert denied.status_code == 403
        assert all(value not in denied.text for value in (*parent_paths.values(), cause.id, failed.task_id))
        assert "upstream_transform" not in await runtime_watch(api, subscription["id"])
