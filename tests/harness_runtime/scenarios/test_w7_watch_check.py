"""Manual Watch admission through the normal HTTP API and shared Scheduler."""
from datetime import timedelta

import pytest

from harness.contracts import RunLane, utcnow

from ..fakes import ACTOR, Clock
from ..int1_kit import PilotScript
from ..unit.test_repositories import repos
from .test_delivery_feedback import api_client
from .test_w4_http_ops import response_json
from .test_w5_da1_analysis import MARCH, ledger, make_system, post_analysis, published_archive, snapshots


@pytest.mark.asyncio
async def test_manual_watch_check_uses_the_registered_revision_once(repos, tmp_path):
    path = tmp_path / "ledger.csv"
    path.write_bytes(ledger())
    now = utcnow()
    clock = Clock(now.replace(second=0, microsecond=0) + timedelta(minutes=5 - now.minute % 5))
    pilot = PilotScript()
    pilot.analysis([path], [MARCH.replace("receipts", path.stem)])
    system = make_system(tmp_path, repos, pilot.model, clock=clock)
    async with system.lifespan(), api_client(system) as api:
        _, upload = await snapshots(api, path)
        queued = await post_analysis(api, path, version=2, require_html=False)
        done = await system.worker(lanes=[RunLane.BACKGROUND]).run_once()
        assert done.status == "succeeded", done
        baseline, _ = await published_archive(api, queued["task_id"])
        sub = await response_json(api.post("/subscriptions", json={
            "goal": "查看本期已结算金额变化", "subject_ref": str(path), "resources": [str(path)],
            "capability_ref": "analysis_watch@1", "event_filter": {"kind": "source_changed"},
            "baseline_ref": baseline, "watch": {"query_index": 0, "column": "march_net",
                                               "min_relative_change": 0.01},
            "schedule": "*/5 * * * *",
        }))
        check = f"/subscriptions/{sub['id']}/check"
        second = await upload(2)
        assert second["tasks"] == []
        outsider = await api.post(check, headers={"Authorization": "Bearer other"})
        assert outsider.status_code == 404

        await response_json(api.put(f"/subscriptions/{sub['id']}/pause", json={"paused": True}))
        paused = await response_json(api.post(check))
        assert paused["reason"] == "paused" and paused["tasks"] == []
        await response_json(api.put(f"/subscriptions/{sub['id']}/pause", json={"paused": False}))
        admitted = await response_json(api.post(check))
        watch, = admitted["tasks"]
        assert admitted["decision"] == "admit"
        duplicate = await response_json(api.post(check))
        assert all(ref["task_id"] == watch["task_id"] for ref in duplicate["tasks"])

        clock.advance(300)
        await system.scheduler.tick()
        decisions = await repos.subscriptions.decisions(ACTOR.scope_id, sub["id"])
        pinned, = [row for row in decisions if row.decision == "admit"]
        assert pinned.task_id == watch["task_id"]
        locked = pinned.input_snapshot["source_versions"][str(path)]
        assert locked == {"revision": second["revision"], "sha256": second["sha256"], "path": second["version_path"]}
        tasks = await repos.tasks.recent_subscription_tasks(ACTOR.scope_id, sub["id"], terminal=False, limit=5)
        assert [task.id for task in tasks] == [watch["task_id"]]
