"""PostgreSQL transaction ordering and recovery from a separate verified backup."""
import asyncio
from dataclasses import replace
import json
from unittest.mock import patch
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.engine import make_url

from harness.contracts import utcnow
from harness.storage.postgres import PgRepositories
from scripts.harness.sim_pilot import LoopbackFeishu
from scripts.harness.w4_pg_ops import capture, connection_budget, restore

from ..fakes import Clock
from ..int1_kit import sales_csv
from ..scenarios.test_w4_http_ops import ACTOR, SQL, ApiPilot, eventually, response_json
from ..scenarios.test_w4_ops_recovery import subscribe_ledger

pytestmark = [pytest.mark.asyncio, pytest.mark.integration]
V3 = b"net\n140\n31\n"


@pytest.mark.parametrize("v3_first", [True, False], ids=["v3-before-v2-commit", "v2-commit-before-v3"])
async def test_w4_pg_orders_version_registration_commit_and_delivery(pg_dsn, tmp_path, v3_first):
    with LoopbackFeishu().serve() as peer:
        clock = Clock(utcnow())
        pilot = ApiPilot(tmp_path, peer, (pg_dsn, None), clock=clock)
        pilot.config = replace(pilot.config, feishu_auto_dispatch=v3_first)
        await pilot.reset_database()
        scope = ACTOR["scope_id"]

        async with pilot.running() as api:
            _, sub, _ = await subscribe_ledger(pilot, api)
            pilot.script.watch(pilot.clock)
            pilot.script.watch(pilot.clock)

            async def item_for(task_id):
                items = await pilot.system.repos.delivery.list(scope)
                return next((item for item in items if item.task_id == task_id), None)

            if v3_first:
                ready = asyncio.Event()
                release = asyncio.Event()
                commit = pilot.system.repos.tasks.commit

                async def hold_first_watch(lease, outcome, now, *, inbox=None):
                    if inbox is not None and not ready.is_set():
                        ready.set()
                        await asyncio.wait_for(release.wait(), 7)
                    return await commit(lease, outcome, now, inbox=inbox)

                with patch.object(pilot.system.repos.tasks, "commit", side_effect=hold_first_watch):
                    v2 = await pilot.upload(api, "race-v2", sales_csv(2))
                    await asyncio.wait_for(ready.wait(), 6)
                    try:
                        clock.advance(30)
                        v3 = await pilot.upload(api, "race-v3", V3)
                    finally:
                        release.set()
                    assert not v3["tasks"]
                    v2_id = v2["tasks"][0]["task_id"]
                    prior = await eventually(lambda: item_for(v2_id))
                    assert (prior.mode, prior.suppressed_by, prior.notice_reserved) == ("silent", "superseded", False)
            else:
                v2 = await pilot.upload(api, "race-v2", sales_csv(2))
                await pilot.verified_watch(api, v2, "propose_notify")
                v2_id = v2["tasks"][0]["task_id"]
                prior = await eventually(lambda: item_for(v2_id))
                assert (prior.mode, prior.suppressed_by, prior.notice_reserved) == ("notify", None, False)
                assert not peer.requests
                pause_url = f"/subscriptions/{sub['id']}/pause"
                await response_json(api.put(pause_url, json={"paused": True}))
                clock.advance(30)
                v3 = await pilot.upload(api, "race-v3", V3)
                assert not v3["tasks"]
            assert v3["revision"] > v2["revision"]

        pilot.config = replace(pilot.config, feishu_auto_dispatch=True)
        async with pilot.running() as api:
            if not v3_first:
                await asyncio.sleep(0.16)
                assert not peer.requests
                await response_json(api.put(pause_url, json={"paused": False}))

            async def admitted():
                rows = (await api.get(f"/subscriptions/{sub['id']}/decisions")).raise_for_status().text.splitlines()
                return next((record for record in map(json.loads, rows)
                             if record["event_id"] == v3["event_id"] and record["task_id"]), None)

            new = await eventually(admitted)
            decision = await pilot.verified_watch(api, {"tasks": [new]}, "propose_notify")
            assert decision["claims"][0]["new"] == 171

            async def receipts():
                return list(peer.messages)

            received, = await eventually(receipts)
            assert "171" in received["content"]
            inbox, = await response_json(api.get("/inbox"))
            assert inbox["task_id"] == new["task_id"]
            assert (await item_for(v2_id)).notice_reserved is False
            await asyncio.sleep(0.16)
            assert len(peer.messages) == 1



async def test_w4_pg_pool_and_cold_restore_without_original_paths(pg_dsn, tmp_path):
    with LoopbackFeishu().serve() as peer:
        pilot = ApiPilot(tmp_path, peer, (pg_dsn, None))
        pilot.config = replace(pilot.config, feishu_auto_dispatch=False, feishu_allowed_recipients=())
        await pilot.reset_database()
        budget = await connection_budget(pg_dsn, pilot.config, (1, 1, 1, 1))
        assert budget.required == 12
        assert budget.required <= budget.available
        insufficient = await connection_budget(pg_dsn, pilot.config, (1, 1, 1, 1),
                                                extra_reserved=budget.available - 11)
        assert insufficient.required > insufficient.available

        async with pilot.running() as api:
            main, sub, baseline = await subscribe_ledger(pilot, api)
            assert baseline["queries"][0]["values"] == [["50"]]

        original_artifacts = pilot.config.artifact_root
        original_versions = pilot.config.data_version_root
        bundle = tmp_path / "backup"
        await asyncio.to_thread(capture, pg_dsn, bundle, original_artifacts, original_versions)
        artifacts = tmp_path / "restored-artifacts"
        versions = tmp_path / "restored-versions"
        original_artifacts.rename(tmp_path / "offline-artifacts")
        original_versions.rename(tmp_path / "offline-versions")
        assert not original_artifacts.exists() and not original_versions.exists()
        manifest = json.loads((bundle / "manifest.json").read_text(encoding="utf-8"))
        assert "database.dump" in manifest["sha256"]
        assert any(name.startswith("versions/") for name in manifest["sha256"])
        assert any(name.startswith("artifacts/") for name in manifest["sha256"])

        name = f"harness_w4_restore_{uuid4().hex}"
        restored_dsn = make_url(pg_dsn).set(database=name).render_as_string(hide_password=False)
        admin = PgRepositories.from_dsn(pg_dsn, isolation_level="AUTOCOMMIT")
        try:
            async with admin.engine.connect() as conn:
                await conn.execute(text(f'CREATE DATABASE "{name}"'))
            summary = await restore(restored_dsn, bundle, artifacts, versions)
            assert summary["artifacts"] > 0 and summary["versions"] == 1
            scope = ACTOR["scope_id"]
            for role in ("main", "proactive"):
                pilot.policy["users"][scope][role]["paths"] = [str(pilot.path), str(versions)]
            pilot.dsn = restored_dsn
            pilot.config = replace(pilot.config, database_dsn=restored_dsn,
                                   artifact_root=artifacts, data_version_root=versions)
            async with pilot.running() as api:
                _, restored = await pilot.baseline(api, main["task_id"])
                assert restored == baseline
                assert restored["queries"][0]["sql"] == SQL
                subscriptions = await response_json(api.get("/subscriptions"))
                assert [row["id"] for row in subscriptions] == [sub["id"]]
                pilot.script.watch(pilot.clock)
                upload = await pilot.upload(api, "restored-v2", sales_csv(2))
                assert upload["version_path"].startswith(str(versions))
                result = await pilot.verified_watch(api, upload, "propose_notify")
                assert (result["claims"][0]["old"], result["claims"][0]["new"]) == (50, 69)
                assert not peer.requests
                assert not original_artifacts.exists() and not original_versions.exists()
            print(json.dumps({"pool_required": budget.required, "pool_available": budget.available,
                              "verified_backup_files": len(manifest["sha256"]), "restored": summary,
                              "v1": 50, "v2": 69, "external_http_requests": len(peer.requests)}, sort_keys=True))
        finally:
            try:
                async with admin.engine.connect() as conn:
                    await conn.execute(text(f'DROP DATABASE IF EXISTS "{name}"'))
            finally:
                await admin.close()
