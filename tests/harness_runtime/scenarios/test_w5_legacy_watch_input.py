"""Capture the old Watch input from the existing HTTP settlement scenario."""

from dataclasses import dataclass
from datetime import timedelta
import json
from pathlib import Path

import pytest

from harness.contracts import Subscription
from scripts.harness.sim_pilot import LoopbackFeishu
from tests.harness_runtime.fakes import Clock
from tests.harness_runtime.scenarios.test_w4_http_ops import (
    ACTOR,
    BUSINESS_NOW,
    SQL,
    ApiPilot,
    backend,
    sales_csv,
)


@dataclass
class OldWatchSample:
    data: dict
    source: Path


async def old_watch_sample(backend, tmp_path):
    clock = Clock(BUSINESS_NOW)
    with LoopbackFeishu().serve() as peer:
        pilot = ApiPilot(tmp_path, peer, backend, clock=clock)
        await pilot.reset_database()
        async with pilot.running() as api:
            v1 = await pilot.upload(api, "ledger-v1", sales_csv(1))
            pilot.script.analysis([pilot.path], [SQL])
            main = await pilot.task(api, "main-ledger")
            assert main["status"] == "succeeded"
            assert main["capability_ref"] == "data_analysis@2"
            baseline_ref, archive = await pilot.baseline(api, main["task_id"])
            subscription = (await pilot.system.proactive.create_subscription(Subscription(
                scope_id=ACTOR["scope_id"],
                owner_id=ACTOR["actor_id"],
                goal="留意已确认结算净额",
                subject_ref=str(pilot.path),
                resources=[str(pilot.path)],
                capability_ref="analysis_watch@1",
                baseline_ref=baseline_ref,
                event_filter={"kind": "source_changed"},
                watch={"query_index": 0, "column": "settled_net", "min_relative_change": 0.05},
                delivery_mode="notify",
                quiet_hours=(0, 0),
                created_at=clock(),
                updated_at=clock(),
            ))).model_dump(mode="json")
            clock.now += timedelta(minutes=3)
            pilot.script.watch(clock)
            v2 = await pilot.upload(api, "ledger-v2", sales_csv(2))
            await pilot.verified_watch(api, v2, "propose_notify")

        seen, = pilot.script.observations
        baseline = seen["baseline"]
        assert baseline["ref"] == baseline_ref
        assert baseline["task_id"] == main["task_id"]
        assert seen["subscription"]["id"] == subscription["id"]
        assert baseline["sources"][0]["sha256"] == v1["sha256"]
        assert seen["trigger"]["new_sha256"] == v2["sha256"]
        assert baseline == {"ref": baseline_ref, **archive}
        assert "chart_refs" not in baseline and "report_ref" not in baseline
        query, = baseline["queries"]
        assert (seen["recompute"]["threshold"]["old"], seen["recompute"]["threshold"]["new"]) == (50, 69)
        memory_id, version = baseline_ref.split("@", 1)
        baseline = {
            **baseline,
            "ref": f"{memory_id.split(':', 1)[0]}:<baseline-id>@{version}",
            "task_id": "<main-task-id>",
            "queries": [{**query, "query_ref": "<query-id>"}],
        }
        subscription = {**subscription, "id": "<subscription-id>", "baseline_ref": baseline["ref"]}
        return OldWatchSample(
            {
                "baseline": baseline,
                "subscription": subscription,
                "watch_threshold": seen["threshold"],
                "subscription_clock": BUSINESS_NOW.isoformat(),
                "watch_clock": clock().isoformat(),
            },
            pilot.path,
        )


@pytest.mark.asyncio
async def test_analysis_v2_watch_input_matches_frozen_base(backend, tmp_path):
    sample = await old_watch_sample(backend, tmp_path)
    fixture = Path(__file__).parents[1] / "fixtures" / "w5_legacy_watch_input.json"
    expected = json.loads(fixture.read_text(encoding="utf-8"))

    # The fixture records its source relative to the test root. Restore the
    # actual path on the expected side so the observed path is tested too.
    fixture_source, = expected["baseline"]["sources"]
    assert fixture_source["path"] == expected["subscription"]["subject_ref"] == sample.source.name
    assert expected["subscription"]["resources"] == [sample.source.name]
    fixture_source["path"] = expected["subscription"]["subject_ref"] = str(sample.source)
    expected["subscription"]["resources"] = [str(sample.source)]
    assert sample.data == expected
