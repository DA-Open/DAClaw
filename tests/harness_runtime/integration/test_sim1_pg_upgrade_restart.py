"""A real 0005 database round-trip with an abandoned lease and a sent notice."""
from datetime import timedelta
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import create_async_engine

from harness.contracts import Acceptance, EventType, RunLane, TaskRequest, utcnow
from harness.runtime.models import result_step, tool_step
from harness.storage.migrate import run
from harness.storage.postgres import PgRepositories, async_url
from scripts.harness.sim_pilot import (
    APP_ORIGIN,
    AUTH_PATH,
    RECIPIENT,
    SEND_PATH,
    BusinessClock,
    LoopbackFeishu,
    Simulation,
    create_existing_watch,
    ledger,
    written_ref,
)

pytestmark = [pytest.mark.asyncio, pytest.mark.integration]


async def schema_state(engine):
    async with engine.connect() as conn:
        version = await conn.scalar(text("SELECT version_num FROM alembic_version"))
        suggestions = await conn.scalar(text("SELECT to_regclass('public.suggestions')"))
    return version, suggestions is not None


async def core_rows(engine):
    rows_by_table = {}
    async with engine.connect() as conn:
        for table in ("tasks", "attempts", "subscriptions", "inbox_items", "delivery_counters", "events", "memories"):
            rows = await conn.scalars(text(f"SELECT to_jsonb(row_) FROM {table} AS row_ ORDER BY to_jsonb(row_)::text"))
            rows_by_table[table] = rows.all()
    return rows_by_table


async def migrated_replay(dsn, root: Path):
    runtime = BusinessClock(utcnow())
    with LoopbackFeishu().serve() as feishu:
        old_db = PgRepositories.from_dsn(dsn, with_dialogue=False)
        try:
            await run(old_db.engine, "upgrade", "0005")
            assert await schema_state(old_db.engine) == ("0005", False)
            sim = Simulation(old_db, root, feishu, system_clock=runtime)
            async with sim.system.lifespan():
                path = ledger(sim.root / "original" / "service.duckdb")
                sub = await create_existing_watch(sim, path)
                sim.arm_watch()
                await sim.upload(path, ledger(sim.root / "revision" / "v2.duckdb", 2))
                assert (await sim.system.worker(lanes=[RunLane.BACKGROUND]).run_once()).status == "succeeded"
                notice, = await old_db.delivery.list(sim.actor.scope_id)
                sent = await sim.system.dispatcher.dispatch(sim.actor.scope_id, notice.id, RECIPIENT)
                assert sent.status == "succeeded"
                flight = await sim.system.tasks.create(TaskRequest(
                    request_key="in-flight-document", goal="Draft the next settlement note",
                    capability_ref="document_draft@1", acceptance=Acceptance(required_artifacts=["draft"], checks=[
                        {"id": "artifact_readable"}, {"id": "required_sections", "sections": ["Settlement note"]},
                    ]),
                ), sim.actor, APP_ORIGIN)
                lost_lease = await sim.system.tasks.claim("interrupted-worker", [RunLane.FOREGROUND])
                assert lost_lease.task_id == flight.id
            before = await core_rows(old_db.engine)
            await run(old_db.engine, "upgrade", "0006")
            assert await schema_state(old_db.engine) == ("0006", True)
            assert await core_rows(old_db.engine) == before
        finally:
            await old_db.close()

        new_db = PgRepositories.from_dsn(dsn, with_dialogue=False)
        try:
            await new_db.check_ready()
            sim.repos = new_db
            sim.system = sim.build()
            async with sim.system.lifespan():
                assert (await new_db.subscriptions.get(sim.actor.scope_id, sub.id)).status == "active"
                assert (await sim.system.tasks.get(sim.actor.scope_id, flight.id)).status == "running"
                retry = await sim.system.dispatcher.dispatch(sim.actor.scope_id, notice.id, RECIPIENT)
                assert retry.status == "deduplicated" and feishu.requests == [AUTH_PATH, SEND_PATH]
                runtime.move(runtime() + timedelta(seconds=61))
                assert await sim.system.scheduler.tick() == 1
                assert (await sim.system.tasks.get(sim.actor.scope_id, flight.id)).status == "queued"
                sim.plan.extend([
                    lambda _: tool_step(("artifacts.write", {"name": "draft", "content": "# Settlement note\nReady."})),
                    lambda context: result_step("New worker completed the draft", {"draft": written_ref(context)}),
                ])
                report = await sim.system.worker(lanes=[RunLane.FOREGROUND]).run_once()
                assert report.task_id == flight.id and report.status == "succeeded"
                assert report.attempt_id != lost_lease.attempt_id
                assert await new_db.suggestions.list(sim.actor.scope_id) == []
                receipt, = [e for e in await new_db.events.list(sim.actor.scope_id, task_id=notice.task_id)
                            if e.source == "delivery.feishu"]
                assert receipt.type == EventType.TOOL_ACTION and receipt.payload["receipt_ref"] == sent.receipt_ref
            finished = await core_rows(new_db.engine)
            await run(new_db.engine, "downgrade", "0005")
            assert await schema_state(new_db.engine) == ("0005", False)
            assert await core_rows(new_db.engine) == finished
            await run(new_db.engine, "upgrade", "0006")
            assert await schema_state(new_db.engine) == ("0006", True)
            assert await core_rows(new_db.engine) == finished

            sim.system = sim.build()
            async with sim.system.lifespan():
                assert (await sim.system.tasks.get(sim.actor.scope_id, flight.id)).status == "succeeded"
                assert (await sim.system.dispatcher.dispatch(sim.actor.scope_id, notice.id, RECIPIENT)).status == "deduplicated"
                assert feishu.requests == [AUTH_PATH, SEND_PATH]
        finally:
            await new_db.close()


async def test_sim1_pg_0005_upgrade_restart_preserves_inflight_and_zero_resend(pg_dsn, tmp_path):
    db_name = f"sim1_upgrade_{uuid4().hex}"
    url = make_url(async_url(pg_dsn))
    admin = create_async_engine(url, isolation_level="AUTOCOMMIT")
    try:
        async with admin.connect() as conn:
            await conn.execute(text(f'CREATE DATABASE "{db_name}"'))
        try:
            await migrated_replay(url.set(database=db_name).render_as_string(hide_password=False), tmp_path)
        finally:
            async with admin.connect() as conn:
                await conn.execute(text(f'DROP DATABASE "{db_name}"'))
    finally:
        await admin.dispose()
