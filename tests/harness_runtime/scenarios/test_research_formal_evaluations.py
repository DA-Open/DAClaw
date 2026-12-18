"""Exercise formal admission and durable scheduling without invoking a paid model."""
import asyncio
from datetime import datetime, timedelta, timezone
import json

import pytest

from harness.research_evaluations import _FORMAL_TABLE

from ..unit.test_repositories import repos
from ..unit.test_research_evaluation_formal import install_formal
from .test_dialogue import ACTOR, clients
from .test_research_evaluations import BASE, build, submit

pytestmark = pytest.mark.asyncio
FORMAL = BASE + "/formal"
TASKS = {"appworld": "82e2fac_1", "sheet": "Template/11_02"}


class FormalRunner:
    def __init__(self, *, cap=2):
        self.enabled, self.actors, self.cap = True, {ACTOR.account_id}, cap
        self.calls = []

    def configured(self):
        return self.enabled

    def authorized(self, actor):
        return self.enabled and actor.account_id in self.actors

    def limit(self):
        return self.cap

    def catalog(self, actor):
        enabled = self.authorized(actor)
        return {
            "mode": "formal", "enabled": enabled, "reason": None if enabled else "此账号未启用正式评测。",
            "model": "gpt-6.2-sol", "max_model_calls": 2,
            "cards": [{"id": case, "task": task, "available": enabled, "reason": None} for case, task in TASKS.items()],
        }

    async def run(self, suite, actor, *, features=None):
        self.calls.append((suite, actor.account_id))
        return "completed", None, {
            "suite": suite, "task": TASKS[suite], "model": "gpt-6.2-sol", "denominator": 1,
            "model_calls": 1, "elapsed_seconds": 1, "submission_sha256": "a" * 64,
            "grading": "failed", "judge": "scripted judge fixture", "official_environment": False,
            "recalc_method": None,
        }


def wired(tmp_path, repos, *, cap=2, **kwargs):
    system, offline = build(tmp_path, repos, **kwargs)
    runner = FormalRunner(cap=cap)
    system.research_evaluations.formal = runner
    return system, offline, runner


async def request(api, key, suite="appworld", **overrides):
    body = {"suite": suite, "confirm_paid": True} | overrides
    return await api.post(FORMAL + "/runs", headers={"Idempotency-Key": key}, json=body)


async def test_catalog_reflects_paid_limit_without_disclosing_peer_activity(repos, tmp_path):
    system, _, runner = wired(tmp_path, repos)
    runner.cap = 1
    async with system.lifespan(), clients(system) as (api, peer, _):
        before = (await api.get(FORMAL + "/catalog")).json()
        assert before["run_limit"] == before["runs_remaining"] == 1
        first = (await request(api, "only")).raise_for_status().json()
        after = (await api.get(FORMAL + "/catalog")).json()
        assert after["runs_remaining"] == 0 and not after["enabled"]
        assert all(not card["available"] for card in after["cards"])
        assert (await request(api, "only")).json()["id"] == first["id"]
        assert "runs_remaining" not in (await peer.get(FORMAL + "/catalog")).json()


async def test_explicit_optin_and_legacy_modes_are_separate(repos, tmp_path):
    system, offline, runner = wired(tmp_path, repos)
    runner.enabled = False
    async with system.lifespan(), clients(system) as (api, peer, foreign):
        assert (await api.get(FORMAL + "/catalog", headers={"Authorization": ""})).status_code == 401
        assert not (await api.get(FORMAL + "/catalog")).json()["enabled"]
        assert (await request(api, "disabled")).status_code == 403
        runner.enabled = True
        assert (await api.get(FORMAL + "/catalog")).json()["max_model_calls"] == 2
        assert (await api.post(FORMAL + "/runs", json={"suite": "appworld", "confirm_paid": True})).status_code == 400
        assert (await api.post(FORMAL + "/runs", headers={"Idempotency-Key": "missing-consent"},
                               json={"suite": "appworld"})).status_code == 400
        for value in (False, 1, "true", None):
            assert (await request(api, "invalid-consent", confirm_paid=value)).status_code == 400
        for field, value in (("model", "gpt-6.2-sol"), ("key_env", "OPENAI_OFFICIAL_KEY"),
                             ("root", "anything"), ("cases", ["sheet"])):
            assert (await request(api, "extra-field", **{field: value})).status_code == 400
        assert (await request(api, "multiple", suite=["appworld", "sheet"])).status_code == 400
        for other in (peer, foreign):
            assert not (await other.get(FORMAL + "/catalog")).json()["enabled"]
            assert (await request(other, "foreign")).status_code == 403
        assert (await api.post(BASE + "/runs", headers={"Idempotency-Key": "legacy"},
                               json={"cases": ["sheet"], "confirm_paid": True})).status_code == 400
        assert runner.calls == [] and (await api.get(FORMAL + "/runs")).json()["items"] == []

        legacy = (await submit(api, "shared-key", "replan")).json()
        await system.research_evaluations.tick()
        assert offline.calls == [["replan"]] and runner.calls == []
        paid = await request(api, "shared-key", "sheet")
        assert paid.status_code == 202
        formal = paid.json()
        assert formal["id"] != legacy["id"] and formal["suite"] == "sheet" and formal["result"] is None
        path = f"{FORMAL}/runs/{formal['id']}"
        assert (await request(api, "shared-key", "sheet")).json() == formal
        assert (await request(api, "shared-key", "appworld")).status_code == 409
        assert (await api.get(f"{BASE}/runs/{formal['id']}")).status_code == 404
        assert (await api.get(f"{FORMAL}/runs/{legacy['id']}")).status_code == 404
        assert (await api.post(f"{BASE}/runs/{formal['id']}/cancel")).status_code == 404
        for other in (peer, foreign):
            assert (await other.get(path)).status_code == 404
            assert (await other.post(path + "/cancel")).status_code == 404
            assert (await other.get(FORMAL + "/runs")).json()["items"] == []
        await system.scheduler.tick()
        receipt = (await api.get(path)).json()
        assert receipt["status"] == "completed" and receipt["result"]["grading"] == "failed"
        assert receipt["result"]["task"] == "Template/11_02" and receipt["result"]["denominator"] == 1
        assert (await api.get(FORMAL + "/runs")).json()["items"][0]["result"] is None
        assert [item["id"] for item in (await api.get(BASE + "/runs")).json()["items"]] == [legacy["id"]]
        assert runner.calls == [("sheet", ACTOR.account_id)]

    reopened, _, _ = wired(tmp_path, repos)
    async with reopened.lifespan(), clients(reopened) as (api, _, __):
        assert (await api.get(path)).json() == receipt


async def test_parallel_requests_cannot_overspend_the_last_formal_slot(repos, tmp_path):
    system, _, runner = wired(tmp_path, repos, cap=1)
    async with system.lifespan(), clients(system) as (api, _, __):
        keys = [f"purchase-{index}" for index in range(6)]
        responses = await asyncio.gather(*(request(api, key) for key in keys))
        assert sorted(item.status_code for item in responses) == [202, 409, 409, 409, 409, 409]
        winner = next(index for index, item in enumerate(responses) if item.status_code == 202)
        accepted = responses[winner].json()
        assert (await request(api, keys[winner])).json() == accepted
        path = f"{FORMAL}/runs/{accepted['id']}"
        assert (await api.post(path + "/cancel")).json()["status"] == "cancelled"
        assert (await request(api, "new-after-cancel")).status_code == 409
        await system.research_evaluations.tick()
        assert runner.calls == []


async def test_formal_api_runs_fixed_process_contract_and_projects_the_grade(repos, tmp_path, install_formal):
    runner, root, env = install_formal
    env["DARA_EVAL_FORMAL_ACTORS"] = json.dumps([ACTOR.model_dump()])
    system, offline = build(tmp_path, repos)
    system.research_evaluations.formal = runner
    async with system.lifespan(), clients(system) as (api, _, __):
        accepted = (await request(api, "simulated-subprocess", "sheet")).json()
        assert accepted["status"] == "queued" and not (root / "runs").exists()
        await system.research_evaluations.tick()
        record = (await api.get(f"{FORMAL}/runs/{accepted['id']}")).json()
        assert record["status"] == "completed", record
        assert record["result"]["grading"] == "passed", record
        assert record["result"]["task"] == "Template/11_02" and record["result"]["model_calls"] == 1
        assert len(list((root / "runs").glob("formal-*/grade.json"))) == 1
        assert "synthetic" not in str(record) and "raw grader details" not in str(record)
        assert offline.calls == []


async def test_legacy_queue_and_unconfigured_scheduler_cannot_claim_a_formal_run(repos, tmp_path):
    system, _, formal = wired(tmp_path, repos)
    follower, offline, disabled = wired(tmp_path, repos)
    disabled.enabled = False
    async with system.lifespan(), follower.lifespan(), clients(system) as (api, _, __):
        accepted = (await request(api, "formal-only")).json()
        path = f"{FORMAL}/runs/{accepted['id']}"
        async with system.research_evaluations.store.transaction() as tx:
            assert await tx.rows("research_evaluation_runs", {"status": "queued"}) == []
        assert await follower.research_evaluations._claim() is None
        await follower.research_evaluations.tick()
        assert (await api.get(path)).json()["status"] == "queued"
        await submit(api, "leave-formal-alone", "memory")
        await follower.research_evaluations.tick()
        assert offline.calls == [["memory"]] and disabled.calls == [] and formal.calls == []
        assert (await api.get(path)).json()["status"] == "queued"


async def test_revoked_and_stale_confirmations_never_launch(repos, tmp_path):
    now = datetime(2026, 12, 14, tzinfo=timezone.utc)
    system, _, runner = wired(tmp_path, repos, clock=lambda: now)
    async with system.lifespan(), clients(system) as (api, _, __):
        first = (await request(api, "revoked")).json()
        runner.actors.clear()
        await system.research_evaluations.tick()
        assert (await api.get(f"{FORMAL}/runs/{first['id']}")).json()["status"] == "failed"
        assert runner.calls == []
        runner.actors.add(ACTOR.account_id)
        second = (await request(api, "old-request")).json()
        now += timedelta(minutes=11)

    reopened, _, new_runner = wired(tmp_path, repos, clock=lambda: now)
    async with reopened.lifespan(), clients(reopened) as (api, _, __):
        await reopened.research_evaluations.tick()
        stale = (await api.get(f"{FORMAL}/runs/{second['id']}")).json()
        assert stale["status"] == "failed" and "过期" in stale["problem"] and stale["result"] is None
        assert (await request(api, "old-request")).json() == stale
        assert new_runner.calls == []


async def test_shutdown_keeps_formal_lease_and_never_replays_the_run(repos, tmp_path):
    now = datetime(2026, 12, 14, tzinfo=timezone.utc)
    system, _, runner = wired(tmp_path, repos, clock=lambda: now)
    async with system.lifespan(), clients(system) as (api, _, __):
        queued = (await request(api, "interrupted")).json()
        path = f"{FORMAL}/runs/{queued['id']}"
        await system.research_evaluations._claim((_FORMAL_TABLE,))
        assert (await api.get(path)).json()["status"] == "running"
        assert runner.calls == []

    now += timedelta(seconds=181)
    recovered, offline, runner = wired(tmp_path, repos, clock=lambda: now)
    async with recovered.lifespan(), clients(recovered) as (api, _, __):
        offline_run = (await submit(api, "offline-waiting", "memory")).json()
        await recovered.research_evaluations.tick()
        assert (await api.get(path)).json()["status"] == "running"
        assert offline.calls == [] and runner.calls == []
        now += timedelta(seconds=360)
        await recovered.research_evaluations.tick()
        assert (await api.get(path)).json()["status"] == "timed_out"
        assert offline.calls == [["memory"]] and runner.calls == []
        assert (await api.get(f"{BASE}/runs/{offline_run['id']}")).json()["status"] == "completed"


async def test_cancelled_formal_process_releases_shared_slot_only_after_cleanup(repos, tmp_path, monkeypatch):
    monkeypatch.setattr("harness.research_evaluations._POLL_SECONDS", 0.01)
    system, _, runner = wired(tmp_path, repos)
    follower, offline, _ = wired(tmp_path, repos)
    started, stopping, release = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def running(suite, actor, *, features=None):
        runner.calls.append((suite, actor.account_id))
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            stopping.set()
            await release.wait()

    runner.run = running
    async with system.lifespan(), follower.lifespan(), clients(system) as (api, _, __):
        formal = (await request(api, "running")).json()
        path = f"{FORMAL}/runs/{formal['id']}"
        await submit(api, "behind", "replan")
        tick = asyncio.create_task(system.research_evaluations.tick())
        try:
            await asyncio.wait_for(started.wait(), 2)
            assert (await api.post(path + "/cancel")).json()["cancel_requested"] is True
            await asyncio.wait_for(stopping.wait(), 2)
            await follower.research_evaluations.tick()
            assert offline.calls == [] and (await api.get(path)).json()["status"] == "running"
            release.set()
            await asyncio.wait_for(tick, 2)
            assert (await api.get(path)).json()["status"] == "cancelled"
            await follower.research_evaluations.tick()
            assert offline.calls == [["replan"]]
        finally:
            tick.cancel()
            release.set()
            await asyncio.gather(tick, return_exceptions=True)
