"""C7 habit detection and subscription suggestions (task card line 1106-1125)."""
from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest

from harness.api import TokenAuth, create_app, token_digest
from harness.app import build_system
from harness.config import HarnessConfig
from harness.contracts import (
    Actor,
    AgentRole,
    Event,
    EventType,
    InvalidTransition,
    MemoryKind,
    MemoryRecord,
    MemoryStatus,
    RunLane,
    Subscription,
    SubscriptionStatus,
    TaskOrigin,
    TaskRequest,
    TriggerType,
)
from harness.personal.analysis_types import BaselineQuery
from harness.personal.habits import (
    HabitBaseline,
    canonical_sql,
    card_text,
    detect_habits,
    query_fingerprint,
)
from harness.personal.suggestions import subscription_id_for
from harness.runtime.models import ScriptedModelAdapter
from harness.storage.memory import InMemoryRepositories
from harness.tools.connectors.data import file_digest

from ..fakes import ACTOR, Clock
from ..unit.test_repositories import repos
from .test_dialogue import clients

UTC = timezone.utc
BASE = datetime(2026, 11, 2, 9, 0, tzinfo=UTC)
QUESTION = "3 月已完成订单的销售额和订单数是多少？"
REVENUE_SQL = "SELECT sum(amount) AS revenue, count(*) AS orders FROM orders WHERE month='2025-03'"
SINGLE_METRIC_SQL = "SELECT sum(amount) AS revenue FROM orders WHERE month='2025-03'"
PATH = "/data/sales.duckdb"
COLUMNS = ["revenue", "orders"]


def _baseline(mid, task, conversation, created, *, path=PATH, sql=REVENUE_SQL,
              columns=COLUMNS, values=(("219912.81", "169"),), row_count=1, question=QUESTION):
    return HabitBaseline(
        memory_id=mid, version=1, task_id=task, conversation_id=conversation, created_at=created,
        question=question, sources=[path],
        queries=[BaselineQuery(query_ref=f"art_{mid}", sql=sql, columns=list(columns),
                               row_count=row_count, values=[list(row) for row in values])],
        actor_id="u1")


def _rejected(fingerprint, at):
    return MemoryRecord(scope_id="s1", kind=MemoryKind.PREFERENCE, content_ref="art_x",
                        source_ref=f"habit:u1:{fingerprint}", status=MemoryStatus.CANDIDATE,
                        ended_at=at, end_reason="rejected")


def _four(days=(0, 2, 5, 10), conversations=("c1", "c2", "c3", "c1"), **kwargs):
    return [_baseline(f"m{i}", f"t{i}", conversations[i], BASE + timedelta(days=day), **kwargs)
            for i, day in enumerate(days)]


def test_fingerprint_ignores_literals():
    first = query_fingerprint([PATH], [
        "SELECT * FROM orders WHERE d > DATE '2025-03-01' AND status='open' AND n=3"])
    second = query_fingerprint([PATH], [
        "select * from orders where d > date '2025-04-05' and status = 'done' and n = 42"])
    assert first == second
    assert query_fingerprint([PATH], ["select * from orders_2 where status='open'"]) != first
    assert query_fingerprint([PATH + "2"], ["select * from orders where status='open'"]) != first
    quoted = canonical_sql('SELECT "Amount" FROM orders')
    assert '"Amount"' in quoted
    assert canonical_sql("SELECT 'Amount' FROM orders") != quoted


def test_detect_habit_h1():
    habits = detect_habits(_four(), [], [], BASE + timedelta(days=10), "s1")
    assert len(habits) == 1
    habit = habits[0]
    assert [e.created_at for e in habit.evidence] == sorted(e.created_at for e in habit.evidence)
    assert habit.watch is None
    assert habit.watch_candidates[0].numeric_columns == COLUMNS
    assert habit.baseline_ref.startswith("memory:m3@")


def test_same_conversation_is_habit_h2():
    habit, = detect_habits(_four(conversations=("c1",) * 4), [], [], BASE + timedelta(days=10), "s1")
    assert len(habit.evidence) == 4


def test_missing_conversation_is_habit():
    habit, = detect_habits(_four(conversations=(None,) * 4), [], [], BASE + timedelta(days=10), "s1")
    assert len(habit.evidence) == 4


def test_same_conversation_on_one_day_is_not_a_habit():
    burst = [_baseline(f"m{i}", f"t{i}", "c1", BASE + timedelta(hours=i)) for i in range(3)]
    assert detect_habits(burst, [], [], BASE + timedelta(hours=2), "s1") == []


def test_same_conversation_needs_a_five_day_span():
    baselines = _four(days=(0, 2, 4), conversations=("c1",) * 3)
    assert detect_habits(baselines, [], [], BASE + timedelta(days=4), "s1") == []


def test_short_burst_not_habit_h3():
    burst = [_baseline(f"m{i}", f"t{i}", f"c{i % 3}", BASE + timedelta(hours=8 * i))
             for i in range(6)]
    assert detect_habits(burst, [], [], BASE + timedelta(days=2), "s1") == []


def test_existing_subscription_blocks_h7():
    baselines = _four()
    subscription = Subscription(
        scope_id="s1", owner_id="u1", goal="盯着", subject_ref=PATH, resources=[PATH],
        event_filter={"kind": "source_changed"}, capability_ref="analysis_watch@1",
        baseline_ref=f"memory:{baselines[1].memory_id}@1",
        watch={"query_index": 0, "column": "revenue", "min_relative_change": 0.05})
    assert detect_habits(baselines, [subscription], [], BASE + timedelta(days=10), "s1") == []


def test_rejected_cooldown_h6():
    fingerprint = query_fingerprint([PATH], [REVENUE_SQL])
    recent = detect_habits(_four(), [], [_rejected(fingerprint, BASE + timedelta(days=9))],
                           BASE + timedelta(days=10), "s1")
    assert recent == []
    old = detect_habits(_four(), [], [_rejected(fingerprint, BASE - timedelta(days=21))],
                        BASE + timedelta(days=10), "s1")
    assert len(old) == 1


class World:
    """A full system with baselines written directly."""

    def __init__(self, tmp_path, *, habit_suggestions=True, repos=None):
        self.tmp_path = tmp_path
        self.clock = Clock(BASE)
        self.repos = repos if repos is not None else InMemoryRepositories()
        config = HarnessConfig(artifact_root=tmp_path / "artifacts", habit_suggestions=habit_suggestions)
        spec = {"users": {"s1": {"main": {"paths": [str(tmp_path)]},
                                 "proactive": {"paths": [str(tmp_path)]}},
                          "s2": {"main": {"paths": [str(tmp_path)]},
                                 "proactive": {"paths": [str(tmp_path)]}}}}
        self.system = build_system(config, ScriptedModelAdapter([]), repos=self.repos,
                                   policy_spec=spec, clock=self.clock)
        self.sequence = 0
        self.path = str(tmp_path / "sales.duckdb")
        (tmp_path / "sales.duckdb").write_bytes(b"v1")

    async def detect(self, day=10):
        self.clock.now = BASE + timedelta(days=day)
        return await self.system.habits.maybe_run(self.clock.now)

    async def baseline(self, at, conversation, *, question=QUESTION, sql=SINGLE_METRIC_SQL,
                       columns=("revenue",), values=(("219912.81",),), row_count=1,
                       path=None, paths=None, actor="u1", task=None):
        self.sequence += 1
        path = path or self.path
        paths = paths or [path]
        if task is None:
            task = (await self.repos.tasks.create(self.task_request(
                f"k{self.sequence}", conversation, question, at, path, actor=actor))).task
        body = {
            "task_id": task.id, "actor_id": actor, "question": question,
            "sources": [{"path": p, "sha256": file_digest(Path(p)),
                         "size_bytes": 1, "kind": "duckdb", "table": "orders", "tables": {}, "row_count": 10}
                        for p in paths],
            "queries": [{"query_ref": "art_q", "sql": sql, "columns": list(columns),
                         "row_count": row_count, "values": [list(row) for row in values]}],
        }
        saved = self.clock.now
        self.clock.now = at
        try:
            await self.system.memory.remember(
                "s1", "harness", MemoryKind.ANALYSIS, json.dumps(body, ensure_ascii=False),
                status=MemoryStatus.CONFIRMED, summary=question[:300], tags=[],
                source_ref=f"task:{task.id}", subject_ref=path, expires_at=None)
        finally:
            self.clock.now = saved
        return task

    def task_request(self, key, conversation, question, at, path, *, actor="u1"):
        from harness.contracts import Task

        return Task.new(
            TaskRequest(request_key=key, goal=question, capability_ref="data_analysis@1",
                        conversation_id=conversation, input_refs=[path]),
            Actor(scope_id=ACTOR.scope_id, actor_id=actor),
            TaskOrigin(agent_role=AgentRole.MAIN, agent_profile_ref="main@1",
                       run_lane=RunLane.FOREGROUND, trigger_type=TriggerType.USER),
            now=at)

    async def habit(self, *, conversations=("c1", "c2", "c3", "c1"), days=(0, 2, 5, 10), **kwargs):
        for index, day in enumerate(days):
            await self.baseline(BASE + timedelta(days=day), conversations[index], **kwargs)

    async def candidates(self):
        return await self.repos.memories.list(
            "s1", now=self.clock(), statuses=[MemoryStatus.CANDIDATE])


@pytest.mark.asyncio
async def test_maybe_run_once_per_day(tmp_path):
    world = World(tmp_path)
    await world.habit()
    first = await world.detect()
    second = await world.detect()
    assert len(first) == 1 and second == []
    assert len(await world.repos.suggestions.list("s1")) == 1
    assert len(await world.candidates()) == 1

    off = World(tmp_path / "off", habit_suggestions=False)
    await off.habit()
    assert await off.detect() == []


@pytest.mark.asyncio
async def test_rate_limits_h9(tmp_path):
    world = World(tmp_path)
    for index, sql in enumerate([
        "SELECT sum(amount) AS revenue, count(*) AS orders FROM orders WHERE month='2025-03'",
        "SELECT sum(amount) AS revenue, count(*) AS tickets FROM refunds WHERE month='2025-03'",
        "SELECT sum(amount) AS revenue, count(*) AS orders2 FROM invoices WHERE month='2025-03'",
    ]):
        await world.habit(days=(2, 4, 6, 10), sql=sql, question=f"问题{index}")
    assert len(await world.detect(10)) == 1
    assert len(await world.repos.suggestions.list("s1")) == 1
    assert len(await world.candidates()) == 1

    assert len(await world.detect(17)) == 1
    assert len(await world.repos.suggestions.list("s1")) == 2

    assert await world.system.habits._too_soon("s1", BASE + timedelta(days=18)) is True
    assert await world.detect(18) == []
    assert len(await world.repos.suggestions.list("s1")) == 2


@pytest.mark.asyncio
async def test_accept_creates_subscription_h4(tmp_path):
    world = World(tmp_path)
    await world.habit()
    now = BASE + timedelta(days=10)
    suggestion = (await world.detect())[0]
    subscription = await world.system.suggestions.accept("s1", Actor(scope_id="s1", actor_id="u1"), suggestion.id)

    assert subscription.capability_ref == "analysis_watch@1"
    assert subscription.baseline_ref == suggestion.body["draft"]["baseline_ref"]
    assert subscription.watch == suggestion.body["draft"]["watch"]
    assert subscription.subject_ref == world.path
    preferences = await world.repos.memories.list(
        "s1", now=world.clock(), kinds=[MemoryKind.PREFERENCE])
    assert any(record.status is MemoryStatus.CONFIRMED for record in preferences)
    assert (await world.repos.suggestions.get("s1", suggestion.id)).status == "accepted"

    tasks = await world.system.proactive.on_event(Event(
        scope_id="s1", type=EventType.EXTERNAL, source="lake", source_event_id="v2",
        subject_ref=world.path,
        payload={"kind": "source_changed", "path": world.path, "sha256": "b" * 64, "size_bytes": 2},
        occurred_at=now, received_at=now))
    assert len(tasks) == 1


@pytest.mark.asyncio
async def test_only_this_week_h5(tmp_path):
    world = World(tmp_path)
    await world.habit()
    suggestion = (await world.detect())[0]
    subscription = await world.system.suggestions.only_this_week(
        "s1", Actor(scope_id="s1", actor_id="u1"), suggestion.id)

    sunday = datetime(2026, 11, 15, 23, 59, 59, tzinfo=UTC)
    assert subscription.expires_at == sunday
    preferences = await world.repos.memories.list(
        "s1", now=world.clock(), kinds=[MemoryKind.PREFERENCE])
    assert any(record.expires_at == sunday and record.status is MemoryStatus.CONFIRMED
               for record in preferences)


@pytest.mark.asyncio
async def test_only_this_week_keeps_overrides(tmp_path):
    world = World(tmp_path)
    await world.habit(sql=REVENUE_SQL, columns=COLUMNS, values=(("219912.81", "169"),))
    suggestion = (await world.detect())[0]
    watch = {"query_index": 0, "column": "orders", "min_relative_change": 0.2}
    subscription = await world.system.suggestions.only_this_week(
        "s1", Actor(scope_id="s1", actor_id="u1"), suggestion.id,
        {"watch": watch, "schedule": "0 9 * * *"})

    assert subscription.watch == watch
    assert subscription.schedule == "0 9 * * *"
    assert subscription.expires_at == datetime(2026, 11, 15, 23, 59, 59, tzinfo=UTC)


@pytest.mark.asyncio
async def test_only_this_week_on_a_sunday_ends_that_evening(tmp_path):
    # 2026-11-15 is a Sunday: "this week" is already almost over, and the deadline
    # is still the coming Sunday 23:59:59 UTC, which is that same day.
    world = World(tmp_path)
    await world.habit()
    suggestion = (await world.detect())[0]
    world.clock.now = datetime(2026, 11, 15, 9, 0, tzinfo=UTC)

    subscription = await world.system.suggestions.only_this_week(
        "s1", Actor(scope_id="s1", actor_id="u1"), suggestion.id)

    assert subscription.expires_at == datetime(2026, 11, 15, 23, 59, 59, tzinfo=UTC)
    assert subscription.expires_at - world.clock() < timedelta(days=1)


@pytest.mark.asyncio
async def test_accept_is_claimed_once(tmp_path):
    world = World(tmp_path)
    await world.habit()
    suggestion = (await world.detect())[0]
    actor = Actor(scope_id="s1", actor_id="u1")
    await world.system.suggestions.accept("s1", actor, suggestion.id)
    with pytest.raises(InvalidTransition):
        await world.system.suggestions.accept("s1", actor, suggestion.id)
    assert len(await world.repos.subscriptions.list_for_scope("s1")) == 1


@pytest.mark.asyncio
async def test_dismiss_rejects_candidate(tmp_path):
    world = World(tmp_path)
    await world.habit()
    suggestion = (await world.detect())[0]
    actor = Actor(scope_id="s1", actor_id="u1")
    dismissed = await world.system.suggestions.dismiss("s1", actor, suggestion.id)
    assert dismissed.status == "dismissed"
    candidate = await world.repos.memories.get("s1", suggestion.memory_id)
    assert candidate.end_reason == "rejected"
    from harness.contracts import InvalidTransition

    with pytest.raises(InvalidTransition):
        await world.system.suggestions.dismiss("s1", actor, suggestion.id)


@pytest.mark.asyncio
async def test_accept_validation_failure_keeps_pending(tmp_path):
    world = World(tmp_path)
    await world.habit()
    suggestion = (await world.detect())[0]
    with pytest.raises(ValueError):
        await world.system.suggestions.accept(
            "s1", Actor(scope_id="s1", actor_id="u1"), suggestion.id,
            {"watch": {"query_index": 0, "column": "nope", "min_relative_change": 0.05}})
    assert (await world.repos.suggestions.get("s1", suggestion.id)).status == "pending"
    assert await world.repos.subscriptions.list_for_scope("s1") == []


@pytest.mark.asyncio
async def test_expire_stale(tmp_path):
    world = World(tmp_path)
    await world.habit()
    suggestion = (await world.detect())[0]
    expired = await world.system.suggestions.expire_stale(BASE + timedelta(days=25))
    assert [row.status for row in expired] == ["expired"]
    candidate = await world.repos.memories.get("s1", suggestion.memory_id)
    assert candidate.end_reason == "rejected"


@pytest.mark.asyncio
async def test_main_pointer_on_repeat_question_h8(tmp_path):
    world = World(tmp_path)
    await world.habit()
    suggestion = (await world.detect())[0]
    now = BASE + timedelta(days=11)
    await world.baseline(now, "c9")

    related = (await world.repos.tasks.create(world.task_request(
        "repeat", "c9", QUESTION, now, world.path))).task
    materials = await world.system.delivery.materials(related)
    assert [m.ref_ids for m in materials] == [[suggestion.id]]
    assert materials[0].importance == "low"
    assert materials[0].topic.startswith("订阅建议：")

    assert (await world.system.suggestions.mention("s1", suggestion.id))["notice"] == "reserved"
    assert (await world.system.suggestions.mention("s1", suggestion.id))["notice"] == "already_reserved"

    unrelated = (await world.repos.tasks.create(world.task_request(
        "other", "c8", "别的数据问题", now, world.path))).task
    assert await world.system.delivery.materials(unrelated) == []


@pytest.mark.asyncio
async def test_scheduled_analysis_watch_digest(tmp_path):
    world = World(tmp_path)
    await world.habit()
    suggestion = (await world.detect())[0]
    subscription = await world.system.suggestions.accept(
        "s1", Actor(scope_id="s1", actor_id="u1"), suggestion.id,
        {"schedule": "0 9 * * *"})
    assert subscription.schedule == "0 9 * * *"

    async def digest_events():
        return [event for event in await world.repos.events.list("s1")
                if event.source == "scheduler" and event.payload.get("kind") == "source_changed"]

    world.clock.now = datetime(2026, 11, 22, 9, 0, 1, tzinfo=UTC)
    await world.system.scheduler.tick()
    assert await digest_events() == []

    (tmp_path / "sales.duckdb").write_bytes(b"v2")
    world.clock.now = datetime(2026, 11, 23, 9, 0, 1, tzinfo=UTC)
    await world.system.scheduler.tick()
    events = await digest_events()
    assert len(events) == 1 and events[0].payload["kind"] == "source_changed"
    assert events[0].payload["subscription_id"] == subscription.id
    decisions = await world.repos.subscriptions.decisions("s1", subscription.id)
    assert any(row.decision == "admit" and row.task_id for row in decisions)

    # The same due is evaluated once: an off-schedule edit must not fire again.
    (tmp_path / "sales.duckdb").write_bytes(b"v3")
    world.clock.now = datetime(2026, 11, 23, 14, 0, 1, tzinfo=UTC)
    await world.system.scheduler.tick()
    assert len(await digest_events()) == 1


@pytest.mark.asyncio
async def test_digest_checks_every_file_of_the_baseline(tmp_path):
    world = World(tmp_path)
    other = tmp_path / "refunds.duckdb"
    other.write_bytes(b"r1")
    await world.habit(paths=[world.path, str(other)])
    suggestion = (await world.detect())[0]
    subscription = await world.system.suggestions.accept(
        "s1", Actor(scope_id="s1", actor_id="u1"), suggestion.id,
        {"schedule": "0 9 * * *"})
    assert subscription.resources == [world.path, str(other)]

    async def digest_events():
        return [event for event in await world.repos.events.list("s1")
                if event.source == "scheduler" and event.payload.get("kind") == "source_changed"]

    (tmp_path / "sales.duckdb").write_bytes(b"v2")
    world.clock.now = datetime(2026, 11, 12, 9, 0, 1, tzinfo=UTC)
    await world.system.scheduler.tick()
    assert [event.payload["path"] for event in await digest_events()] == [world.path]

    # The second file changing later is still noticed.
    other.write_bytes(b"r2")
    world.clock.now = datetime(2026, 11, 13, 9, 0, 1, tzinfo=UTC)
    await world.system.scheduler.tick()
    assert [event.payload["path"] for event in await digest_events()] == [world.path, str(other)]


@pytest.mark.asyncio
async def test_other_user_in_the_same_scope_cannot_decide(tmp_path):
    world = World(tmp_path)
    await world.habit()
    suggestion = (await world.detect())[0]
    tokens = [
        {"sha256": token_digest("a"), "scope_id": "s1", "actor_id": "u1"},
        {"sha256": token_digest("b"), "scope_id": "s1", "actor_id": "u2"},
    ]
    app = create_app(world.system, TokenAuth(tokens), poll_interval_sec=0.01, keepalive_sec=0.05)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://harness") as client:
        mine, other = {"Authorization": "Bearer a"}, {"Authorization": "Bearer b"}
        assert len((await client.get("/suggestions", headers=mine)).json()) == 1
        assert (await client.get("/suggestions", headers=other)).json() == []
        assert (await client.post(f"/suggestions/{suggestion.id}/accept", json={}, headers=other)).status_code == 403
        assert (await client.post(f"/suggestions/{suggestion.id}/dismiss", headers=other)).status_code == 403
        assert (await client.post(f"/suggestions/{suggestion.id}/accept", json={}, headers=mine)).status_code == 200


@pytest.mark.asyncio
async def test_suggestions_scope_isolated(tmp_path):
    world = World(tmp_path)
    await world.habit()
    suggestion = (await world.detect())[0]
    tokens = [
        {"sha256": token_digest("a"), "scope_id": "s1", "actor_id": "u1"},
        {"sha256": token_digest("b"), "scope_id": "s2", "actor_id": "u2"},
    ]
    app = create_app(world.system, TokenAuth(tokens), poll_interval_sec=0.01, keepalive_sec=0.05)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://harness") as client:
        one = {"Authorization": "Bearer a"}
        two = {"Authorization": "Bearer b"}
        assert len((await client.get("/suggestions", headers=one)).json()) == 1
        assert (await client.get("/suggestions", headers=two)).json() == []
        assert (await client.post(f"/suggestions/{suggestion.id}/accept", json={}, headers=two)).status_code == 404
        assert (await client.post(f"/suggestions/{suggestion.id}/dismiss", headers=two)).status_code == 404

        bad = await client.post(f"/suggestions/{suggestion.id}/accept",
                                json={"watch": {"query_index": 0, "column": "nope", "min_relative_change": 0.05}},
                                headers=one)
        assert bad.status_code == 400
        assert (await client.post(f"/suggestions/{suggestion.id}/accept", json={}, headers=one)).status_code == 200
        assert (await client.post(f"/suggestions/{suggestion.id}/dismiss", headers=one)).status_code == 409


def test_card_text_templates():
    habit = detect_habits(_four(), [], [], BASE + timedelta(days=10), "s1")[0]
    assert "选一个指标" in card_text(habit)
    unique = detect_habits(_four(columns=["revenue"], values=(("219912.81",),)), [], [], BASE + timedelta(days=10), "s1")[0]
    assert "revenue" in card_text(unique) and "5%" in card_text(unique)
    plain = detect_habits(_four(row_count=2), [], [], BASE + timedelta(days=10), "s1")[0]
    assert plain.watch is None and "当前不可直接监控" in card_text(plain)


OWNER = Actor(scope_id="s1", actor_id="u1")


async def _suggestion(world):
    await world.habit()
    return (await world.detect())[0]


async def assert_accept_excludes_a_failing_request(world, peer, monkeypatch):
    suggestion = await _suggestion(world)
    peer.clock.now = world.clock()
    controller = world.system.proactive
    create = controller.create_subscription
    claimed, resume = asyncio.Event(), asyncio.Event()

    async def pause_before_create(sub):
        claimed.set()
        await resume.wait()
        return await create(sub)

    monkeypatch.setattr(controller, "create_subscription", pause_before_create)
    auth = TokenAuth([{"sha256": token_digest("owner"), "scope_id": "s1", "actor_id": "u1"}])
    accept_url = f"/suggestions/{suggestion.id}/accept"
    dismiss_url = f"/suggestions/{suggestion.id}/dismiss"
    invalid_watch = {"query_index": 0, "column": "missing", "min_relative_change": 0.05}
    async with (
        httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(world.system, auth)),
                          base_url="http://harness", headers={"Authorization": "Bearer owner"}) as first,
        httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(peer.system, auth)),
                          base_url="http://harness", headers={"Authorization": "Bearer owner"}) as second,
    ):
        accepting = asyncio.create_task(first.post(accept_url, json={}))
        try:
            await asyncio.wait_for(claimed.wait(), timeout=5)
            assert (await peer.repos.suggestions.get("s1", suggestion.id)).status == "accepting"
            invalid = await asyncio.wait_for(second.post(accept_url, json={"watch": invalid_watch}), timeout=5)
            dismiss = await asyncio.wait_for(second.post(dismiss_url), timeout=5)
        finally:
            resume.set()
            accepted = await asyncio.wait_for(accepting, timeout=5)

    card = await world.repos.suggestions.get("s1", suggestion.id)
    subscriptions = await world.repos.subscriptions.list_for_scope("s1")
    assert [(sub.id, sub.status) for sub in subscriptions] == [
        (subscription_id_for(suggestion.id), SubscriptionStatus.ACTIVE)]
    assert (accepted.status_code, invalid.status_code, dismiss.status_code, card.status) == (
        200, 409, 409, "accepted")


@pytest.mark.asyncio
async def test_concurrent_invalid_accept_cannot_release_another_request(tmp_path, monkeypatch):
    world = World(tmp_path)
    peer = World(tmp_path, repos=world.repos)
    await assert_accept_excludes_a_failing_request(world, peer, monkeypatch)


@pytest.mark.asyncio
async def test_accept_interrupted_before_the_subscription_goes_back_to_pending(tmp_path):
    world = World(tmp_path)
    suggestion = await _suggestion(world)
    controller = world.system.suggestions.controller
    real, calls = controller.create_subscription, []

    async def interrupted(sub):
        calls.append(sub.id)
        raise asyncio.CancelledError()

    controller.create_subscription = interrupted
    with pytest.raises(asyncio.CancelledError):
        await world.system.suggestions.accept("s1", OWNER, suggestion.id)
    assert (await world.repos.suggestions.get("s1", suggestion.id)).status == "pending"
    assert await world.repos.subscriptions.list_for_scope("s1") == []

    controller.create_subscription = real
    created = await world.system.suggestions.accept("s1", OWNER, suggestion.id)
    assert created.id == subscription_id_for(suggestion.id)
    assert (await world.repos.suggestions.get("s1", suggestion.id)).status == "accepted"


@pytest.mark.asyncio
async def test_accept_interrupted_after_the_subscription_resumes(tmp_path):
    world = World(tmp_path)
    suggestion = await _suggestion(world)
    controller = world.system.suggestions.controller
    real, calls = controller.create_subscription, []

    async def stored_then_cancelled(sub):
        calls.append(sub.id)
        await real(sub)
        raise asyncio.CancelledError()

    controller.create_subscription = stored_then_cancelled
    with pytest.raises(asyncio.CancelledError):
        await world.system.suggestions.accept("s1", OWNER, suggestion.id)
    stored = await world.repos.suggestions.get("s1", suggestion.id)
    assert stored.status == "accepting"

    controller.create_subscription = real
    created = await world.system.suggestions.accept("s1", OWNER, suggestion.id)
    assert len(calls) == 1 and created.id == subscription_id_for(suggestion.id)
    assert (await world.repos.suggestions.get("s1", suggestion.id)).status == "accepted"
    assert len(await world.repos.subscriptions.list_for_scope("s1")) == 1


@pytest.mark.asyncio
async def test_whoever_changes_the_state_first_keeps_the_candidate(tmp_path):
    world = World(tmp_path)
    accepted = await _suggestion(world)
    await world.system.suggestions.accept("s1", OWNER, accepted.id)
    with pytest.raises(InvalidTransition):
        await world.system.suggestions.dismiss("s1", OWNER, accepted.id)
    confirmed = await world.repos.memories.list("s1", now=world.clock(), statuses=[MemoryStatus.CONFIRMED])
    # Confirming supersedes the candidate with a confirmed preference that keeps its origin.
    assert any(record.kind is MemoryKind.PREFERENCE for record in confirmed)
    assert await world.system.suggestions.accessible("s1", accepted.id, actor_id="u1") is False

    other = World(tmp_path / "dismissed")
    dismissed = await _suggestion(other)
    await other.system.suggestions.dismiss("s1", OWNER, dismissed.id)
    with pytest.raises(InvalidTransition):
        await other.system.suggestions.accept("s1", OWNER, dismissed.id)
    assert await other.repos.subscriptions.list_for_scope("s1") == []
    rejected = await other.repos.memories.list(
        "s1", now=other.clock(), statuses=[MemoryStatus.CANDIDATE], include_ended=True,
        end_reasons=["rejected"])
    assert [record.id for record in rejected] == [dismissed.memory_id]


@pytest.mark.asyncio
async def test_expiry_leaves_a_suggestion_being_accepted_alone(tmp_path):
    world = World(tmp_path)
    suggestion = await _suggestion(world)
    await world.repos.suggestions.claim("s1", suggestion.id, world.clock())
    stale = world.clock() + timedelta(days=20)
    assert await world.system.suggestions.expire_stale(stale) == []
    assert (await world.repos.suggestions.get("s1", suggestion.id)).status == "accepting"


@pytest.mark.asyncio
async def test_habits_never_mix_two_people_in_a_shared_scope(tmp_path):
    world = World(tmp_path)
    for index, day in enumerate((0, 2)):
        await world.baseline(BASE + timedelta(days=day), f"c{index}")
    for index, day in enumerate((3, 5)):
        await world.baseline(BASE + timedelta(days=day), f"c{index + 2}", actor="u2")
    assert await world.system.habits._candidates("s1", BASE + timedelta(days=10)) == []

    # Two questions from u1 and four from u2: only u2 has a habit, built from u2's questions alone.
    await world.habit(actor="u2", days=(6, 8, 9, 10), conversations=("c5", "c6", "c7", "c5"))
    found = await world.system.habits._candidates("s1", BASE + timedelta(days=10))
    assert [h.actor_id for h in found] == ["u2"]
    assert len(found[0].evidence) == 6


@pytest.mark.asyncio
async def test_suggestion_pointer_and_tools_stay_with_the_owner(tmp_path):
    world = World(tmp_path)
    suggestion = await _suggestion(world)
    stranger = await world.baseline(BASE + timedelta(days=11), "c9", actor="u2")
    assert await world.system.delivery._suggestion_pointer(stranger, []) is None
    mine = await world.baseline(BASE + timedelta(days=12), "c10")
    pointer = await world.system.delivery._suggestion_pointer(mine, [])
    assert pointer is not None and pointer.ref_ids == [suggestion.id]

    with pytest.raises(PermissionError):
        await world.system.suggestions.read("s1", suggestion.id, actor=Actor(scope_id="s1", actor_id="u2"))
    with pytest.raises(PermissionError):
        await world.system.suggestions.mention("s1", suggestion.id, actor=Actor(scope_id="s1", actor_id="u2"))
    assert await world.system.suggestions.accessible("s1", suggestion.id, actor_id="u2") is False


@pytest.mark.asyncio
async def test_pause_and_project_deletion_hide_suggestions_and_block_accept(repos, tmp_path):
    world = World(tmp_path, repos=repos)
    async with world.system.lifespan(), clients(world.system) as (api, same, _):
        project = (await api.post("/projects", json={"name": "Habit source"})).json()["id"]
        conversations = [(await api.post("/conversations", json={"project_id": project})).json()["id"] for _ in range(3)]
        for day, cid in zip((0, 2, 5, 10), [*conversations, conversations[0]], strict=True):
            at = BASE + timedelta(days=day)
            world.clock.now = at
            response = await api.post(f"/conversations/{cid}/messages", headers={"Idempotency-Key": f"practice-{day}"},
                                      json={"text": QUESTION})
            assert response.status_code == 202
            task = await repos.tasks.get(ACTOR.scope_id, response.json()["task_id"])
            await world.baseline(at, cid, task=task)
        await repos.events.set_pause("global", True, world.clock())
        assert not await world.detect()
        await repos.events.set_pause("global", False, world.clock())
        assert (await api.put("/me/proactive-pause", json={"paused": True})).status_code == 200
        assert not await world.system.habits._candidates("s1", world.clock())
        await api.put("/me/proactive-pause", json={"paused": False})
        suggestion, = await world.detect()
        endpoint = f"/suggestions/{suggestion.id}/accept"
        assert [row["id"] for row in (await api.get("/suggestions")).json()] == [suggestion.id]
        assert (await same.get("/suggestions")).json() == []
        assert (await same.get(f"/memories/{suggestion.memory_id}")).status_code == 404
        assert (await same.post(endpoint, json={})).status_code == 403
        await api.put("/me/proactive-pause", json={"paused": True})
        assert (await api.get("/suggestions")).json() == []
        assert (await api.post(endpoint, json={})).status_code == 404
        await api.put("/me/proactive-pause", json={"paused": False})
        assert (await api.delete(f"/projects/{project}")).status_code == 200
        assert (await api.get("/suggestions")).json() == []
        assert (await api.post(endpoint, json={})).status_code == 404
        assert not await repos.subscriptions.list_for_scope(ACTOR.scope_id)


async def _digest_events(world, due):
    return [event for event in await world.repos.events.list("s1")
            if event.source == "scheduler" and event.occurred_at == due]


@pytest.mark.asyncio
async def test_off_schedule_edit_waits_for_the_next_due(tmp_path):
    world = World(tmp_path)
    suggestion = await _suggestion(world)
    await world.system.suggestions.accept("s1", OWNER, suggestion.id, {"schedule": "0 9 * * *"})
    nine = datetime(2026, 11, 22, 9, 0, tzinfo=UTC)
    world.clock.now = nine + timedelta(seconds=1)
    await world.system.scheduler.tick()
    (tmp_path / "sales.duckdb").write_bytes(b"v2")
    world.clock.now = nine + timedelta(hours=5, seconds=1)
    await world.system.scheduler.tick()
    assert await _digest_events(world, nine) == []
    next_nine = nine + timedelta(days=1)
    world.clock.now = next_nine + timedelta(seconds=1)
    await world.system.scheduler.tick()
    assert len(await _digest_events(world, next_nine)) == 1


@pytest.mark.asyncio
async def test_an_interrupted_digest_marker_is_not_replayed_as_a_business_event(tmp_path):
    world = World(tmp_path)
    await world.repos.events.append(Event(
        scope_id="s1", type=EventType.EXTERNAL, source="scheduler-digest",
        source_event_id="sub_x:2026-11-22T09:00:00+00:00", payload={"subscription_id": "sub_x"},
        occurred_at=BASE, received_at=BASE))
    assert await world.repos.subscriptions.pending_events() == []
    await world.system.scheduler.tick()


@pytest.mark.asyncio
async def test_a_reverted_file_does_not_hide_the_files_after_it(tmp_path):
    world = World(tmp_path)
    other = tmp_path / "refunds.duckdb"
    other.write_bytes(b"r1")
    await world.habit(paths=[world.path, str(other)])
    await world.system.suggestions.accept("s1", OWNER, (await world.detect())[0].id,
                                          {"schedule": "0 9 * * *"})
    sales, refunds = tmp_path / "sales.duckdb", other

    async def tick(day):
        due = datetime(2026, 11, 13 + day, 9, 0, tzinfo=UTC)
        world.clock.now = due + timedelta(seconds=1)
        await world.system.scheduler.tick()
        return [event.payload["path"] for event in await _digest_events(world, due)]

    sales.write_bytes(b"v2")
    assert await tick(0) == [world.path]
    refunds.write_bytes(b"r2")
    assert await tick(1) == [str(other)]
    # Put the first file back to its baseline version and change the second one.
    sales.write_bytes(b"v1")
    refunds.write_bytes(b"r3")
    assert await tick(2) == [world.path, str(other)]
    # From now on the reverted file is known unchanged and is skipped for good.
    refunds.write_bytes(b"r4")
    assert await tick(3) == [str(other)]


@pytest.mark.asyncio
async def test_suggestions_api_reports_exact_deadline_and_does_not_create_at_cutoff(tmp_path):
    world = World(tmp_path)
    await world.habit()
    suggestion, = await world.detect()
    token = {"sha256": token_digest("weekly-owner"), "scope_id": "s1", "actor_id": "u1"}
    app = create_app(world.system, TokenAuth([token]))
    headers = {"Authorization": "Bearer weekly-owner"}
    accept_url = f"/suggestions/{suggestion.id}/accept"
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://harness", headers=headers) as api:
        world.clock.now = datetime(2026, 11, 15, 23, 59, 59, tzinfo=UTC)
        pending = (await api.get("/suggestions", params={"status": "pending"})).json()
        assert pending[0]["this_week_expires_at"] is None
        assert (await api.post(accept_url, json={"only_this_week": True})).status_code == 400
        assert not await world.repos.subscriptions.list_for_scope("s1")
        world.clock.now += timedelta(seconds=1)
        pending = (await api.get("/suggestions", params={"status": "pending"})).json()
        expiry = pending[0]["this_week_expires_at"]
        row = await api.post(accept_url, json={"only_this_week": True})
        assert row.status_code == 200, row.text
        assert datetime.fromisoformat(row.json()["subscription"]["expires_at"]) == datetime.fromisoformat(expiry)
        assert (await api.post(accept_url, json={"only_this_week": True})).status_code == 409
        assert len(await world.repos.subscriptions.list_for_scope("s1")) == 1
