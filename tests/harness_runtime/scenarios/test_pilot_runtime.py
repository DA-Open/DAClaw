import asyncio
from datetime import timedelta

import pytest

from harness.config import ModelCallLimits
from harness.contracts import Actor, Limits, RunLane, TaskOrigin, TaskRequest, Usage, UsageKind, utcnow
from harness.runtime.models import ScriptedModelAdapter, tool_step
from harness.storage.runtime_controls import GLOBAL
from ..fakes import ACTOR
from ..unit.test_repositories import repos
from ..watch_kit import analysis_case
from .test_proactive import system

pytestmark = pytest.mark.asyncio

SLOW = "SELECT sum(hash(i)) FROM range(10000000000) AS numbers(i)"


async def create(s, key, actor=ACTOR, **request):
    return await s.tasks.create(TaskRequest(request_key=key, goal=key, capability_ref="data_analysis@2", **request), actor,
        TaskOrigin(agent_role="main", agent_profile_ref="main@1", run_lane="foreground", trigger_type="user"))


async def observe_process(monkeypatch, nth):
    spawn = asyncio.create_subprocess_exec
    started = asyncio.Event()
    processes = []

    async def capture(*args, **kwargs):
        process = await spawn(*args, **kwargs)
        if args[-1] == "harness.tools.connectors.data_sql":
            processes.append(process)
            if len(processes) == nth:
                started.set()
        return process

    monkeypatch.setattr(asyncio, "create_subprocess_exec", capture)
    return started, processes


@pytest.mark.parametrize("interrupt", ["cancel", "deadline"])
async def test_main_sql_yields_lease_and_reaps_native_query(repos, tmp_path, monkeypatch, interrupt):
    path = tmp_path / "dataset.csv"
    path.write_text("units\n2\n3\n", encoding="utf-8")
    model = ScriptedModelAdapter([tool_step(("data.connect", {"path": str(path)})), tool_step(("data.query", {"sql": SLOW}))])
    s = system(tmp_path, repos, model=model, lease_ttl_sec=1, heartbeat_interval_sec=0.2)
    task = await create(s, interrupt, input_refs=[f"file:{path}"], limits=Limits(timeout_sec=6 if interrupt == "deadline" else 20))
    started, children = await observe_process(monkeypatch, 2)
    running = asyncio.create_task(s.worker().run_once())
    try:
        try:
            await asyncio.wait_for(started.wait(), 10)
        except TimeoutError:
            pytest.fail(f"query process did not start, tool replies: {[m.get('content') for step in model.calls for m in step.messages if m.get('role') == 'tool']}")
        await asyncio.sleep(1.2)
        current = await s.tasks.get(task.scope_id, task.id)
        attempt = await repos.tasks.get_attempt(task.scope_id, current.current_attempt_id)
        assert attempt.heartbeat_at > attempt.started_at + timedelta(seconds=1)
        assert await s.scheduler.tick() == 0
        if interrupt == "cancel":
            await s.tasks.request_cancel(task.scope_id, task.id, "test cancelled SQL")
        report = await asyncio.wait_for(running, 8)
    finally:
        if not running.done():
            running.cancel()
            await asyncio.gather(running, return_exceptions=True)
    assert children[1].returncode is not None
    assert report.committed and not report.lease_lost
    assert report.status == ("cancelled" if interrupt == "cancel" else "failed")


async def test_proactive_recompute_can_be_cancelled_before_model_call(repos, tmp_path, monkeypatch):
    from harness.personal import recompute

    case = await analysis_case(tmp_path, repos)
    real_query = recompute.query_readonly

    async def longer(sources, _statements, **kwargs):
        return await real_query(sources, [SLOW], **kwargs)

    monkeypatch.setattr(recompute, "query_readonly", longer)
    started, children = await observe_process(monkeypatch, 1)
    running = asyncio.create_task(case.system.worker(lanes=[RunLane.BACKGROUND]).run_once())
    try:
        await asyncio.wait_for(started.wait(), 5)
        await case.system.tasks.request_cancel(case.task.scope_id, case.task.id, "test cancelled recompute")
        report = await asyncio.wait_for(running, 5)
    finally:
        if not running.done():
            running.cancel()
            await asyncio.gather(running, return_exceptions=True)
    assert children[0].returncode is not None
    assert report.status == "cancelled"
    assert (await case.system.tasks.get(case.task.scope_id, case.task.id)).usage.model_calls == 0


async def test_shared_model_limits_reserve_across_workers(repos, tmp_path):
    s = system(tmp_path, repos)
    a = await create(s, "first")
    b = await create(s, "second", Actor(scope_id="s2", actor_id="u2"))
    by_id = {}
    for worker in ("first", "second"):
        lease = await s.tasks.claim(worker, [RunLane.FOREGROUND])
        by_id[lease.task_id] = lease
    limits = ModelCallLimits(max_concurrent_calls=1, scope_daily_tokens=100, global_daily_tokens=150)
    amount = Usage(model_calls=1, input_tokens=100)

    async def reserve(task, suffix):
        return await repos.usage.reserve(task.id, by_id[task.id].attempt_id, task.id + suffix,
            UsageKind.MODEL, amount, utcnow(), model_limits=limits)

    one, two = await asyncio.gather(reserve(a, ":one"), reserve(b, ":one"))
    assert one.granted != two.granted
    winner, loser = (a, b) if one.granted else (b, a)
    assert "global_model_concurrency" in (two if one.granted else one).exceeded
    await repos.usage.settle(winner.id + ":one", amount, utcnow())
    assert (await reserve(loser, ":two")).exceeded == ["global_daily_tokens"]
    assert "scope_daily_tokens" in (await reserve(winner, ":two")).exceeded


async def test_global_pause_stops_next_call_and_settles_inflight(repos, tmp_path):
    started, resume = asyncio.Event(), asyncio.Event()

    class Model:
        model = "pause-fixture"

        async def next_step(self, context, *, max_output_tokens):
            assert not started.is_set(), "a second model call started while paused"
            started.set()
            await resume.wait()
            return tool_step(("artifacts.write", {"name": "draft", "content": "not executed while paused"}))

    s = system(tmp_path, repos, model=Model())
    first = await create(s, "inflight")
    running = asyncio.create_task(s.worker().run_once())
    try:
        await asyncio.wait_for(started.wait(), 5)
        await repos.events.set_pause(GLOBAL, True, utcnow())
        second = await create(s, "queued")
        assert await s.worker().run_once() is None
    finally:
        resume.set()
        report = await running
    assert report.status == "failed"
    task = await s.tasks.get(first.scope_id, first.id)
    assert task.usage.model_calls == 1 and task.usage.tool_calls == 0
    assert task.error.code == "budget_exhausted"
    assert not await repos.usage.open_reservations(first.id)
    await repos.events.set_pause(GLOBAL, False, utcnow())
    assert (await s.tasks.claim("resumed", [RunLane.FOREGROUND])).task_id == second.id
