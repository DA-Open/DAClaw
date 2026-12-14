"""Offline research API, durable scheduler leases, and owner boundaries."""
import asyncio
from datetime import datetime, timedelta, timezone

import pytest

from harness.research_evaluation_runner import CARD_IDS, EvaluationFailure, EvaluationTimeout
from harness.runtime.models import ScriptedModelAdapter

from ..unit.test_repositories import repos
from .test_dialogue import clients
from .test_w6_s4b_memory import setup

pytestmark = pytest.mark.asyncio
BASE = "/research/evaluations"


class ScriptedRunner:
    def __init__(self):
        self.calls = []
        self.problem = None

    def catalog(self):
        return {
            "enabled": True, "reason": None, "mode": "offline_validation", "formal_model": "gpt-6.2-sol",
            "cards": [{"id": card, "available": card != "sheet", "reason": "缺少样例" if card == "sheet" else None}
                      for card in CARD_IDS],
        }

    async def run(self, cases, *, features=None):
        self.calls.append(cases)
        if self.problem:
            raise self.problem
        return {"official_judge": False, "model": "scripted", "denominator": len(cases),
                "cases": [{"id": card, "status": "delivered", "verified": True, "elapsed_ms": 1,
                           "model_calls": 0, "tool_actions": 1, "sha256": None,
                           "trace": ["离线验证"], "detail": "完成"} for card in cases]}


async def submit(api, key, *cases):
    return await api.post(BASE + "/runs", json={"cases": list(cases)}, headers={"Idempotency-Key": key})


def build(tmp_path, repos, **kwargs):
    system = setup(tmp_path, repos, ScriptedModelAdapter(), **kwargs)
    runner = ScriptedRunner()
    system.research_evaluations.runner = runner
    return system, runner


async def test_catalog_create_reopen_and_isolate_same_scope_peer(repos, tmp_path, monkeypatch):
    from agent.data_agent import leaderboard
    reads = []
    load = leaderboard.load_leaderboard

    def record_read(**kwargs):
        reads.append(kwargs)
        return load(**kwargs)

    monkeypatch.setattr(leaderboard, "load_leaderboard", record_read)
    system, runner = build(tmp_path, repos)
    async with system.lifespan(), clients(system) as (api, peer, stranger):
        assert (await api.get(BASE + "/catalog", headers={"Authorization": ""})).status_code == 401
        assert (await api.get(BASE + "/catalog")).json()["mode"] == "offline_validation"
        assert (await api.post(BASE + "/runs", json={"cases": ["data"]})).status_code == 400
        forged = await api.post(BASE + "/runs", headers={"Idempotency-Key": "forged"},
                                json={"cases": ["data"], "model": "gpt-6.2-sol"})
        assert forged.status_code == 400
        assert (await submit(api, "unknown", "freeform")).status_code == 400
        assert (await submit(api, "too-many", "data", "memory", "events")).status_code == 400
        assert (await submit(api, "unavailable", "sheet")).status_code == 409
        requests = await asyncio.gather(
            submit(api, "create", "memory", "data", "data"),
            submit(api, "create", "data", "memory"),
        )
        assert {response.status_code for response in requests} == {202}
        queued = requests[0].json()
        assert queued == requests[1].json() and queued["status"] == "queued"
        assert queued["cases"] == ["data", "memory"] and runner.calls == []
        assert (await submit(api, "create", "events")).status_code == 409
        path = f"{BASE}/runs/{queued['id']}"
        for other in (peer, stranger):
            assert (await other.get(BASE + "/runs")).json() == {"items": []}
            assert (await other.get(path)).status_code == 404
            assert (await other.post(path + "/cancel")).status_code == 404
            isolated = (await submit(other, "create", "events")).json()
            assert isolated["id"] != queued["id"]
            assert (await other.post(f"{BASE}/runs/{isolated['id']}/cancel")).json()["status"] == "cancelled"
        assert (await api.get("/research/runs")).json()["items"] == []
        assert (await api.get("/research/leaderboard")).status_code == 200

    reopened, resumed_runner = build(tmp_path, repos)
    async with reopened.lifespan(), clients(reopened) as (api, _, __):
        await reopened.scheduler.tick()
        assert resumed_runner.calls == [["data", "memory"]]
        receipt = (await api.get(path)).json()
        assert receipt["status"] == "completed" and receipt["result"]["model"] == "scripted"
        assert receipt["result"]["denominator"] == 2 and receipt["result"]["official_judge"] is False
        assert set(receipt) == {
            "id", "cases", "status", "created_at", "updated_at", "cancel_requested", "result", "problem",
        }
        assert (await api.get(BASE + "/runs")).json()["items"][0]["result"] is None
        assert (await api.post(path + "/cancel")).json() == receipt
        assert (await submit(api, "create", "memory", "data")).json() == receipt
        assert reads == [{"seed_if_missing": False}]


async def test_running_cancellation_holds_shared_slot_until_child_is_stopped(repos, tmp_path, monkeypatch):
    monkeypatch.setattr("harness.research_evaluations._POLL_SECONDS", 0.01)
    system, runner = build(tmp_path, repos)
    second_scheduler, second_runner = build(tmp_path, repos)
    started, stopped = asyncio.Event(), asyncio.Event()

    async def wait_for_cancel(cases, *, features=None):
        runner.calls.append(cases)
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()

    runner.run = wait_for_cancel
    async with system.lifespan(), second_scheduler.lifespan(), clients(system) as (api, _, __):
        first = (await submit(api, "first", "memory")).json()
        second = (await submit(api, "second", "data")).json()
        first_path, second_path = (f"{BASE}/runs/{row['id']}" for row in (first, second))
        catalog = second_runner.catalog
        second_runner.catalog = lambda: catalog() | {"enabled": False}
        await second_scheduler.research_evaluations.tick()
        assert second_runner.calls == [] and (await api.get(first_path)).json()["status"] == "queued"
        second_runner.catalog = catalog
        tick = asyncio.create_task(system.research_evaluations.tick())
        try:
            await asyncio.wait_for(started.wait(), 2)
            assert (await api.get(first_path)).json()["status"] == "running"
            await second_scheduler.research_evaluations.tick()
            assert second_runner.calls == [] and (await api.get(second_path)).json()["status"] == "queued"
            pending = (await api.post(first_path + "/cancel")).json()
            assert pending["status"] == "running" and pending["cancel_requested"] is True
            await asyncio.wait_for(tick, 2)
            assert stopped.is_set()
            assert (await api.get(first_path)).json()["status"] == "cancelled"
            await second_scheduler.research_evaluations.tick()
            assert second_runner.calls == [["data"]]
            assert (await api.get(second_path)).json()["status"] == "completed"
        finally:
            tick.cancel()
            await asyncio.gather(tick, return_exceptions=True)


async def test_restart_expires_claim_without_replaying_and_records_safe_failures(repos, tmp_path):
    now = datetime(2026, 12, 14, tzinfo=timezone.utc)
    system, _ = build(tmp_path, repos, clock=lambda: now)
    async with system.lifespan(), clients(system) as (api, _, __):
        accepted = (await submit(api, "interrupted", "data")).json()
        path = f"{BASE}/runs/{accepted['id']}"
        await system.research_evaluations._claim()
        assert (await api.get(path)).json()["status"] == "running"
    now += timedelta(minutes=4)
    restarted, runner = build(tmp_path, repos, clock=lambda: now)
    async with restarted.lifespan(), clients(restarted) as (api, _, __):
        await restarted.research_evaluations.tick()
        expired = (await api.get(path)).json()
        assert expired["status"] == "timed_out" and "超时" in expired["problem"]
        assert expired["result"] is None and runner.calls == []
        accepted = (await submit(api, "cancel-then-restart", "memory")).json()
        cancel_path = f"{BASE}/runs/{accepted['id']}"
        await restarted.research_evaluations._claim()
        assert (await api.post(cancel_path + "/cancel")).json()["cancel_requested"] is True

    now += timedelta(minutes=4)
    restarted, runner = build(tmp_path, repos, clock=lambda: now)
    async with restarted.lifespan(), clients(restarted) as (api, _, __):
        await restarted.research_evaluations.tick()
        cancelled = (await api.get(cancel_path)).json()
        assert cancelled["status"] == "cancelled" and cancelled["cancel_requested"] is False
        assert cancelled["result"] is None and runner.calls == []
        for status, exc in (("failed", EvaluationFailure("执行失败")), ("timed_out", EvaluationTimeout("执行超时"))):
            runner.problem = exc
            run = (await submit(api, status, "events")).json()
            await restarted.research_evaluations.tick()
            saved = (await api.get(f"{BASE}/runs/{run['id']}")).json()
            assert saved["status"] == status and saved["problem"] == str(exc) and saved["result"] is None
