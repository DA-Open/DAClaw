"""Public settings, delayed notices, and the real loopback Feishu connector."""
import asyncio
from dataclasses import replace
import json

import pytest
import sqlalchemy as sa

from harness.contracts import ReconcileResult
from harness.personal.selection_constraints import permits_candidate
from harness.personal.scheduled_preferences import paper_preferences
from harness.storage import schema
from harness.storage.migrate import run as migrate
from harness.storage.postgres import PgRepositories
from harness.storage.scheduled_tasks import LEASE

from .test_r8_scheduled_papers import PREF, PapersModel, candidates, ids, wires
from .test_scheduled_tasks import BASE, NOW, PAPER, PEER, TestAdapter, TestPage, inputs, run_list
from .test_w4_http_ops import ACTOR, ApiPilot, backend, response_json  # noqa: F401
from .test_web_watch_delivery import Clock, LoopbackFeishu, configure

pytestmark = pytest.mark.asyncio
DELAYED = PAPER | {"delivery": {"web": True, "feishu": True, "send_local_time": "08:20"}}


async def read_run(api, rule, run_id=None):
    rows = (await run_list(api, rule["id"]))["items"]
    if run_id is None:
        row, = rows
        return row
    return next(row for row in rows if row["id"] == run_id)


async def seen(runner, rule):
    async with runner.store.store.transaction() as tx:
        return (await tx.get("scheduled_rules", rule["id"]))["seen"]


@pytest.mark.parametrize("change", ["off", "reopen", "tick_off_reopen", "no_op", "revise", "forget", "pause", "recipient"])
async def test_delayed_paper_after_settings_change_and_restart(backend, tmp_path, change):
    clock = Clock(NOW)
    with LoopbackFeishu().serve() as peer:
        pilot = ApiPilot(tmp_path, peer, backend, runtime_clock=clock)
        configure(pilot)
        await pilot.reset_database()
        async with pilot.running(schedule=False) as api:
            saved = await response_json(api.post("/memories", json=PREF))
            runner = inputs(pilot, TestPage(), PapersModel())
            wires(runner)
            rule = await response_json(api.post(BASE, json=DELAYED))
            # Independence check for an account in the same scope.
            ordinary = await response_json(api.post(BASE, headers=PEER, json=PAPER | {"use_preferences": False}))
            await runner.tick()
            original = await read_run(api, rule)
            assert original["delivery"] == {"web": "scheduled", "feishu": "pending"}
            assert not await seen(runner, rule)
            if change in {"off", "reopen", "tick_off_reopen"}:
                await response_json(api.patch("/me", json={"use_memory": False}))
                if change == "tick_off_reopen":
                    clock.advance(601)
                    await runner.tick()
                if change != "off":
                    await response_json(api.patch("/me", json={"use_memory": True}))
            elif change == "no_op":
                await response_json(api.patch("/me", json={"use_memory": True, "nickname": "Indigo"}))
            elif change == "revise":
                await response_json(api.post(f"/memories/{saved['id']}/revise",
                    json={"text": "研究方向是检索", "summary": "研究方向", "tags": []}))
            elif change == "forget":
                await response_json(api.post(f"/memories/{saved['id']}/forget"))
            elif change == "pause":
                await response_json(api.patch(f"{BASE}/{rule['id']}", json={"paused": True}))
                await response_json(api.patch(f"{BASE}/{rule['id']}", json={"paused": False}))
        if change != "tick_off_reopen":
            clock.advance(601)
        async with pilot.running(schedule=False) as api:
            runner = inputs(pilot, TestPage(), PapersModel())
            wires(runner)
            if change == "recipient":
                route = await runner.dispatcher.route_for_actor(ACTOR["scope_id"], ACTOR["actor_id"])

                async def changed_route(*args):
                    return replace(route, recipient="open_id:synthetic-new-recipient")

                runner.dispatcher.route_for_actor = changed_route
            # Two independent ticks see the same due state but must not duplicate it.
            await asyncio.gather(runner.tick(), runner.tick())
            row = await read_run(api, rule, original["id"])
            current = change in {"no_op", "recipient"}
            assert row["delivery"] == {"web": "recorded" if current else "suppressed",
                "feishu": "succeeded" if change == "no_op" else "suppressed"}
            assert len(peer.messages) == int(change == "no_op")
            assert bool(ids(row)) is current
            assert (set(await seen(runner, rule)) == set(ids(row)))
            ordinary_rows = await response_json(api.get(f"{BASE}/{ordinary['id']}/runs", headers=PEER))
            assert ordinary_rows["items"][0]["delivery"]["web"] == "recorded"
            assert len(ordinary_rows["items"][0]["sources"]) == 5
            if change == "reopen":
                fresh = await response_json(api.post(BASE, json=PAPER))
                await runner.tick()
                assert (await read_run(api, fresh))["delivery"]["web"] == "recorded"


async def test_revoke_after_web_precheck_before_commit(backend, tmp_path):
    clock = Clock(NOW)
    with LoopbackFeishu().serve() as peer:
        pilot = ApiPilot(tmp_path, peer, backend, runtime_clock=clock)
        configure(pilot)
        await pilot.reset_database()
        async with pilot.running(schedule=False) as api:
            await response_json(api.post("/memories", json=PREF))
            runner = inputs(pilot, TestPage(), PapersModel())
            wires(runner)
            rule = await response_json(api.post(BASE, json=DELAYED))
            await runner.tick()
            checked, changed = asyncio.Event(), asyncio.Event()
            original = runner.store.paper_authorized

            async def pause_after_check(*args, **kwargs):
                allowed = await original(*args, **kwargs)
                assert allowed
                checked.set()
                await changed.wait()
                return allowed

            runner.store.paper_authorized = pause_after_check
            clock.advance(601)
            publishing = asyncio.create_task(runner.store.publish_papers(clock()))
            try:
                await asyncio.wait_for(checked.wait(), 5)
                await response_json(api.patch("/me", json={"use_memory": False}))
                await response_json(api.patch("/me", json={"use_memory": True}))
            finally:
                changed.set()
                await publishing
                runner.store.paper_authorized = original
            await runner.tick()
            assert (await read_run(api, rule))["delivery"] == {"web": "suppressed", "feishu": "suppressed"}
            assert await seen(runner, rule) == []
            assert not peer.messages


@pytest.mark.parametrize("stage", ["before_start", "after_start", "unknown", "feishu_only"])
async def test_dispatch_boundary_keeps_web_receipt_and_never_reposts(backend, tmp_path, stage):
    clock = Clock(NOW)
    with LoopbackFeishu().serve() as peer:
        pilot = ApiPilot(tmp_path, peer, backend, runtime_clock=clock)
        configure(pilot)
        await pilot.reset_database()
        async with pilot.running(schedule=False) as api:
            await response_json(api.post("/memories", json=PREF))
            runner = inputs(pilot, TestPage(), PapersModel())
            wires(runner)
            web_enabled = stage != "feishu_only"
            rule = await response_json(api.post(BASE, json=DELAYED | {
                "delivery": DELAYED["delivery"] | {"web": web_enabled},
            }))
            await runner.tick()
            clock.advance(601)
            await runner.store.publish_papers(clock())
            original = await read_run(api, rule)
            expected_seen = await seen(runner, rule)
            assert len(expected_seen) == (5 if web_enabled else 0)
            send = runner.dispatcher.connector._send
            attempts = []

            async def cross_boundary(*args, before_send, **kwargs):
                attempts.append(args[0])

                async def check():
                    if stage == "before_start":
                        await response_json(api.patch("/me", json={"use_memory": False}))
                    allowed = await before_send()
                    if stage == "after_start":
                        assert allowed
                        await response_json(api.patch(f"{BASE}/{rule['id']}", json={"paused": True}))
                    return allowed

                if stage == "unknown":
                    assert await before_send()
                    clock.advance(int(LEASE.total_seconds()) + 1)
                    assert await runner.store.claim_deliveries(clock()) == []
                    return ReconcileResult(status="unknown")
                return await send(*args, before_send=check, **kwargs)

            runner.dispatcher.connector._send = cross_boundary
            await runner.tick()
            clock.advance(int(LEASE.total_seconds()) + 1)
            await runner.tick()
            row = await read_run(api, rule, original["id"])
            assert row["delivery"] == {"web": "recorded" if web_enabled else "not_requested", "feishu": {
                "before_start": "suppressed", "after_start": "succeeded",
                "unknown": "manual_confirmation_required", "feishu_only": "succeeded",
            }[stage]}
            assert len(attempts) == 1 and len(peer.messages) == int(stage in {"after_start", "feishu_only"})
            assert len(ids(row)) == 5 and set(await seen(runner, rule)) == set(ids(row))
            if web_enabled:
                assert set(expected_seen) == set(ids(row))


class VaryingRanker(TestAdapter):
    def __init__(self, mode):
        super().__init__()
        self.mode = mode

    async def complete_text(self, system, user, *, max_output_tokens):
        data = json.loads(user)
        self.calls.append(data)
        match, = data["papers"]
        if self.mode == "timeout":
            raise TimeoutError
        if self.mode == "outside":
            outside = candidates()[1]
            match = outside
        if self.mode == "irrelevant":
            return json.dumps({"picks": []})
        return json.dumps({"picks": [{"id": match["id"], "evidence": match["title"]}]})


@pytest.mark.parametrize("mode", ["valid", "outside", "timeout", "irrelevant", "reverse", "empty"])
async def test_hard_gate_is_shared_and_does_not_inject_saved_preference(backend, tmp_path, mode):
    clock = Clock(NOW)
    with LoopbackFeishu().serve() as peer:
        pilot = ApiPilot(tmp_path, peer, backend, runtime_clock=clock)
        configure(pilot)
        await pilot.reset_database()
        async with pilot.running(schedule=False) as api:
            await response_json(api.post("/memories", json=PREF))
            model = VaryingRanker(mode)
            runner = inputs(pilot, TestPage(), model)
            public_queries = wires(runner, reverse=mode == "reverse")
            instruction = "给同事查找近期论文。只选综述论文。" if mode != "empty" else "只选天体光谱论文"
            rule = await response_json(api.post(BASE, json=PAPER | {"instruction": instruction, "use_preferences": False}))
            await runner.tick()
            row = await read_run(api, rule)
            expected = [] if mode == "empty" else [candidates()[2]["id"]]
            assert ids(row) == await seen(runner, rule) == expected
            if expected:
                data, = model.calls
                assert [paper["id"] for paper in data["papers"]] == expected
                assert data["preferences"] == []
            else:
                assert not model.calls and row["status"] == "unchanged"
            assert public_queries == [("long term memory", 3, 8)]
            assert not peer.messages


async def test_candidate_constraints_across_domains_and_one_time_replacement():
    assert permits_candidate("A beginner online course on urban gardening", required=("入门",), excluded=("线下",))
    assert not permits_candidate("An advanced online course on urban gardening", required=("入门",), excluded=("线下",))
    assert not permits_candidate("A beginner course with an in-person field visit", required=("入门",), excluded=("线下",))
    assert permits_candidate("A wheelchair-accessible exhibition", required=("无障碍",))
    assert not permits_candidate("美术馆有现场展览", required=("无障碍",))
    assert not permits_candidate("The upstairs exhibition is not wheelchair accessible", required=("无障碍",))
    stored = ["我只看综述论文。"]
    current = paper_preferences(stored, instruction="这一次只选预印本论文", once=True)
    following = paper_preferences(stored, instruction="论文简报", once=False)
    assert current.exclusive == ("预印本",)
    assert following.exclusive == ("综述",)


@pytest.mark.integration
async def test_paper_epoch_migration_preserves_recorded_and_ordinary_runs(pg_dsn, tmp_path):
    clock = Clock(NOW)
    with LoopbackFeishu().serve() as peer:
        pilot = ApiPilot(tmp_path, peer, (pg_dsn, None), runtime_clock=clock)
        configure(pilot)
        await pilot.reset_database()
        async with pilot.running(schedule=False) as api:
            await response_json(api.post("/memories", json=PREF))
            runner = inputs(pilot, TestPage(), PapersModel())
            wires(runner)
            queued = await response_json(api.post(BASE, json=DELAYED))
            ordinary = await response_json(api.post(BASE, json=DELAYED | {"use_preferences": False}))
            historical = await response_json(api.post(BASE, json=PAPER))
            await runner.tick()
            active = await read_run(api, queued)
            plain = await read_run(api, ordinary)
            recorded = await read_run(api, historical)
            assert active["delivery"] == plain["delivery"] == {"web": "scheduled", "feishu": "pending"}
            assert recorded["delivery"]["web"] == "recorded" and not peer.messages

    repos = PgRepositories.from_dsn(pg_dsn)
    table = schema.scheduled_task_runs
    try:
        await migrate(repos.engine, "downgrade", "0030")
        async with repos.engine.begin() as conn:
            assert (await conn.scalar(sa.text("SELECT version_num FROM alembic_version"))) == "0030"
            fields = sa.select(table.c.web_status, table.c.feishu_status, table.c.notice_sources)
            off, feishu, sources = (await conn.execute(fields.where(table.c.id == active["id"]))).one()
            assert (off, feishu) == ("suppressed", "suppressed")
            plain_status = (await conn.execute(fields.where(table.c.id == plain["id"]))).one()
            assert plain_status[:2] == ("scheduled", "pending")
            public = (await conn.execute(fields.where(table.c.id == recorded["id"]))).one()
            assert public.web_status == "recorded"
            # Seed a legacy notice in the old schema, preserving its actual paper artifacts.
            choice = next(source["_paper"] for source in sources if "_paper" in source)
            for key in ("memory_epoch", "revisions", "route_key", "route_envelope", "source"):
                choice.pop(key)
            await conn.execute(table.update().where(table.c.id == active["id"]).values(
                web_notice=True, web_status="scheduled", feishu_status="pending", ready=True, notice_sources=sources))
        await migrate(repos.engine, "upgrade", "0031")
        async with repos.engine.connect() as conn:
            assert (await conn.scalar(sa.text("SELECT version_num FROM alembic_version"))) == "0031"
            fields = sa.select(table.c.web_status, table.c.feishu_status, table.c.ready)
            for record, expected in ((active, ("suppressed", "suppressed", False)),
                                     (plain, ("scheduled", "pending", True)),
                                     (recorded, ("recorded", "not_requested", False))):
                assert (await conn.execute(fields.where(table.c.id == record["id"]))).one() == expected
    finally:
        await migrate(repos.engine, "upgrade", "head")
        await repos.close()
