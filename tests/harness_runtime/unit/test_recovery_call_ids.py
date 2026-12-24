"""Restart the Runner between ledger updates, trajectory writes and events."""
import asyncio

import pytest

from harness.contracts import (
    Acceptance, ErrorCode, Event, EventType, Limits, NotFound, StaleLease, TaskStatus, Usage, UsageKind,
    VerificationStatus,
)
from harness.runtime import messages as msg
from harness.runtime.models import result_step
from ..fakes import MAIN_PROFILE, TTL, claimed_task
from .test_model_adapters import bundle
from .test_model_usage_settlement import adapter, counts, reply
from .test_p1_resume import Setup
from .test_repositories import T0, claimed, repos
from .test_runner import Harness

pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize("point,after_write,limit", [
    ("context_built", False, 2),  # release before either event exists
    ("model_input", False, 1),
    ("model_input", True, 2),
    ("model_output", False, 2),
    ("model_output", True, 2),
    ("model_call", False, 2),
    ("model_call", True, 2),
    ("model_output", False, 1),  # no more dispatches allowed
])
async def test_restart_at_write_boundary(monkeypatch, point, after_write, limit):
    model, requests = adapter("chat", reply("chat", counts("chat", 31)), reply("chat", counts("chat", 43)))
    h = Harness([], model=model, limits=Limits(max_model_calls=limit, timeout_sec=20000),
                measure_model_calls=True, verify=VerificationStatus.PASSED)
    h.task, h.execution = await claimed_task(h.repos, limits=h.limits, acceptance=Acceptance())
    context = bundle([msg.system("Report a value."), msg.user("Synthetic observation")],
                     tools=()).model_copy(update={"task_id": h.task.id})
    method = "_event" if point in ("context_built", "model_call") else "_store_json"
    original = getattr(h.runner, method)

    async def interrupt(*args):
        if args[-2] == point:
            if after_write:
                await original(*args)
            raise asyncio.CancelledError()
        return await original(*args)

    with monkeypatch.context() as m:
        m.setattr(h.runner, method, interrupt)
        with pytest.raises(asyncio.CancelledError):
            await h.runner.run(context, MAIN_PROFILE, h.execution)
    charged = point in ("model_output", "model_call")
    first = Usage(model_calls=1, input_tokens=31, output_tokens=3)
    assert await h.usage() == (first if charged else Usage())
    assert len(requests) == int(charged)
    assert not await h.repos.usage.open_reservations(h.task.id)
    h.clock.advance(TTL + 1)
    assert await h.repos.tasks.reclaim_expired(h.clock(), 3) == 1
    lease = await h.repos.tasks.claim("w2", [h.task.run_lane], TTL, h.clock())
    assert lease
    outcome = await h.runner.run(context, MAIN_PROFILE, h.execution.model_copy(update={"lease": lease}))
    saved = await h.repos.tasks.commit(lease, outcome, h.clock())
    built = [e.payload["call_id"] for e in await h.events(EventType.CONTEXT_BUILT)]
    calls = [e.payload["call_id"] for e in await h.events(EventType.MODEL_CALL)]
    one, two = [f"{h.task.id}.step-{i}" for i in (1, 2)]
    assert not await h.repos.usage.open_reservations(h.task.id)
    if charged and limit == 1:
        assert saved.status == TaskStatus.FAILED and saved.error.code == ErrorCode.BUDGET_EXHAUSTED
        assert len(requests) == 1 and saved.usage == first and built == [one] and not calls
        return
    assert saved.status == TaskStatus.SUCCEEDED
    assert len(requests) == 1 + int(charged)
    assert saved.usage == (first + Usage(model_calls=1, input_tokens=43, output_tokens=3) if charged else first)
    assert built == ([two] if point == "context_built" else [one, two])
    assert calls == ([one, two] if point == "model_call" and after_write else [two])


async def test_reclaim_unobserved_fit_before_context(tmp_path):
    s = await Setup(tmp_path).start()
    call_id = f"{s.task.id}.step-1.fit"
    reserved = Usage(model_calls=1, input_tokens=192, output_tokens=256)
    # Simulate process death after reserve(), without a finally block or event.
    row = await s.repos.usage.reserve(s.task.id, s.execution.lease.attempt_id, call_id,
                                      UsageKind.MODEL, reserved, s.clock())
    assert row.granted
    await s.recover()
    s.model._script = [result_step("Done", {"draft": "result"})]
    saved = await s.finish()
    assert saved.usage.model_calls == 2 and saved.usage.input_tokens > reserved.input_tokens
    events = await s.repos.events.list("s1", task_id=s.task.id)
    assert [e.payload["call_id"] for e in events if e.type == EventType.MODEL_CALL] == [f"{s.task.id}.step-2"]


async def test_replay_then_lost_output_does_not_repeat_tool(tmp_path, monkeypatch):
    s = await Setup(tmp_path).start()
    done = result_step("Done", {"draft": "result"})
    s.model._script = [s.read_step(), done, done]
    invoke = s.gateway.invoke
    write = s.runner._store_json

    async def after_read(*args):
        await invoke(*args)
        raise asyncio.CancelledError()

    async def after_output(task, name, value):
        ref = await write(task, name, value)
        if name == "model_output":
            raise asyncio.CancelledError()
        return ref

    for target, name, failure in [(s.gateway, "invoke", after_read), (s.runner, "_store_json", after_output)]:
        with monkeypatch.context() as m:
            m.setattr(target, name, failure)
            with pytest.raises(asyncio.CancelledError):
                await s.run()
        await s.recover()
    saved = await s.finish()
    assert [c.logical_key for c in s.connector.calls] == ["step-1.0"]
    assert saved.usage.model_calls == len(s.model.calls) == 3 and saved.usage.tool_calls == 1
    events = await s.repos.events.list("s1", task_id=s.task.id)
    assert [e.payload["call_id"] for e in events if e.type == EventType.MODEL_CALL] == [
        f"{s.task.id}.step-1", f"{s.task.id}.step-3"]


async def test_sparse_events_across_pages_and_legacy_count(tmp_path):
    s = await Setup(tmp_path).start()

    async def append(kind, call_id):
        await s.repos.events.append(Event(scope_id="s1", task_id=s.task.id, type=kind,
                                          payload={"call_id": call_id}, occurred_at=s.clock()))

    for _ in range(2):
        await append(EventType.MODEL_CALL, "legacy")
    assert await s.runner._steps_so_far(s.task) == 2
    for _ in range(500):
        await append(EventType.CONTEXT_BUILT, f"{s.task.id}.step-3")
    await append(EventType.CONTEXT_BUILT, f"{s.task.id}.step-12.fit")
    await append(EventType.CONTEXT_BUILT, "elsewhere.step-999")
    await append(EventType.MODEL_CALL, f"{s.task.id}.step-7")
    assert await s.runner._steps_so_far(s.task) == 12


async def test_replaced_worker_cannot_claim_the_new_call_id(tmp_path, monkeypatch):
    s = await Setup(tmp_path).start()
    done = result_step("Done", {"draft": "result"})
    s.model._script = [done, done]
    reserve = s.repos.usage.reserve

    async def switch_worker(*args, **kwargs):
        # Old Runner has already checked its lease and chosen step 1.
        monkeypatch.setattr(s.repos.usage, "reserve", reserve)
        await s.recover()
        await s.run()
        return await reserve(*args, **kwargs)

    monkeypatch.setattr(s.repos.usage, "reserve", switch_worker)
    with pytest.raises(StaleLease):
        await s.run()
    task = await s.repos.tasks.get(s.task.scope_id, s.task.id)
    assert len(s.model.calls) == task.usage.model_calls == 1


@pytest.mark.parametrize("renewed", [True, False])
async def test_slow_input_write_checks_current_lease_before_dispatch(tmp_path, monkeypatch, renewed):
    s = await Setup(tmp_path).start()
    done = result_step("Done", {"draft": "result"})
    s.model._script = [done, done]
    store = s.runner._store_json

    async def write_and_wait(*args):
        ref = await store(*args)
        if args[-2] == "model_input":
            monkeypatch.setattr(s.runner, "_store_json", store)
            if renewed:
                s.clock.advance(TTL - 1)
                await s.repos.tasks.heartbeat(s.execution.lease, TTL, s.clock())
                s.clock.advance(2)
            else:
                await s.recover()
                await s.finish()
        return ref

    monkeypatch.setattr(s.runner, "_store_json", write_and_wait)
    if renewed:
        await s.finish()
    else:
        with pytest.raises(StaleLease):
            await s.run()
    assert len(s.model.calls) == 1
    assert not await s.repos.usage.open_reservations(s.task.id)


async def test_refusal_without_events_does_not_poison_next_attempt(tmp_path):
    s = await Setup(tmp_path).start()
    task = s.task
    key = f"{task.id}.step-1"
    refused = await s.repos.usage.reserve(task.id, s.execution.lease.attempt_id, key, UsageKind.MODEL,
                                         Usage(model_calls=1, input_tokens=task.limits.max_total_tokens + 1), s.clock())
    assert not refused.granted
    await s.recover()
    s.model._script = [result_step("Done", {"draft": "result"})]
    saved = await s.finish()
    assert len(s.model.calls) == saved.usage.model_calls == 1
    assert s.model.max_tokens_seen == [s.model.max_output_tokens]
    events = await s.repos.events.list(task.scope_id, task_id=task.id)
    assert [e.payload["call_id"] for e in events if e.type == EventType.MODEL_CALL] == [f"{task.id}.step-2"]


async def test_ledger_read_is_scoped_and_ignores_tools(repos):
    task, lease = await claimed(repos, limits=Limits(max_model_calls=2))
    usage = repos.usage
    with pytest.raises(NotFound):
        await usage.model_call_ids("other", task.id)
    assert await usage.model_call_ids(task.scope_id, task.id) == []
    await usage.reserve(task.id, lease.attempt_id, "tool", UsageKind.TOOL, Usage(tool_calls=1), T0)
    await usage.release("tool", T0)
    charge = Usage(model_calls=1)
    for key in ("released", "settled", "open", "refused"):
        row = await usage.reserve(task.id, lease.attempt_id, key, UsageKind.MODEL, charge, T0)
        assert row.granted == (key != "refused")
        if key == "released":
            await usage.release(key, T0)
        if key == "settled":
            await usage.settle(key, charge, T0)
    with pytest.raises(StaleLease):
        await usage.reserve(task.id, "stale", "settled", UsageKind.MODEL, charge, T0)
    assert sorted(await usage.model_call_ids(task.scope_id, task.id)) == ["open", "refused", "released", "settled"]


async def test_restart_after_two_interrupted_fit_calls(tmp_path, monkeypatch):
    s = await Setup(tmp_path).start(Limits(max_total_tokens=6000, timeout_sec=20000))
    s.model.max_output_tokens = 8192
    done = result_step("Done", {"draft": "result"})
    s.model._script = [done, done]
    store = s.runner._store_json
    for point in ("model_input", "model_output"):
        async def fail(task, kind, payload):
            if kind == point:
                raise asyncio.CancelledError()
            return await store(task, kind, payload)

        with monkeypatch.context() as m:
            m.setattr(s.runner, "_store_json", fail)
            with pytest.raises(asyncio.CancelledError):
                await s.run()
        await s.recover()
    saved = await s.finish()
    events = await s.repos.events.list("s1", task_id=s.task.id)
    ids = [e.payload["call_id"] for e in events if e.type == EventType.CONTEXT_BUILT]
    assert ids == [f"{s.task.id}.step-{i}.fit" for i in (1, 2, 3)]
    assert len(s.model.calls) == saved.usage.model_calls == 2
    assert s.model.max_tokens_seen[1] < s.model.max_tokens_seen[0] < 6000
    assert not await s.repos.usage.open_reservations(s.task.id)
