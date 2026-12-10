"""C6 acceptance: the M1-M7 and D1-D8 samples of 记忆 §10, replayed with a scripted model.

This is the pipeline layer of C6: the scripted model writes correct SQL and decisions, so a
pass shows that observation, recompute, decision checks, verification and delivery work end to
end. It says nothing about whether a real model deduplicates or explains a change correctly;
that model layer is measured by scripts/harness/p2_demo.py, and the two layers are reported
separately in docs/plans/p2-acceptance.md. D2 in particular passes here while the real model
fails it, because the real model's baseline does not deduplicate the order items.

Every sample builds its own repositories and changes only the input its row names.
Calendar inputs: subscription at 2026-11-25T00:00Z, first tick at 02:00:05Z, one
group-meeting change from Friday to Thursday, one episode from 11-24.
Data inputs: the C3 v1/v2 order files, Main answers on data_analysis@2 with three
queries (February revenue, March revenue, March orders).
"""
import hashlib
import json
import re
from collections import deque
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import duckdb
import httpx
import pytest

from harness.api import TokenAuth, create_app
from harness.app import build_system
from harness.config import HarnessConfig
from harness.contracts import (
    Acceptance,
    Actor,
    Event,
    EventType,
    ExecutionContext,
    RunLane,
    Subscription,
    TaskOrigin,
    TaskOutcome,
    TaskRequest,
    ToolCall,
)
from harness.personal.baseline import BaselineWriter
from harness.runtime.models import ScriptedModelAdapter, result_step, tool_step
from harness.storage.memory import InMemoryRepositories
from harness.tools.connectors.data import file_digest
from ..fakes import Clock
from ..fixtures.analysis.build import write
from ..unit.test_repositories import repos  # shared memory/PostgreSQL fixture
from ..watch_kit import observation
from .test_personal_window import FIXTURE

pytestmark = pytest.mark.asyncio

UTC = timezone.utc
SUBSCRIBED = datetime(2026, 11, 25, tzinfo=UTC)
FIRST_TICK = datetime(2026, 11, 25, 2, 0, 5, tzinfo=UTC)
EPISODE_AT = datetime(2026, 11, 24, 2, 0, 5, tzinfo=UTC)
ACTOR = Actor(scope_id="s1", actor_id="u1")
CALENDAR_GOAL = "帮我留意实验室日历里和我有关的变化"
CHANGE = json.loads(FIXTURE.read_text(encoding="utf-8"))["changes"][0]
QUESTION = "2025 年 3 月已完成订单的销售额和订单数是多少？销售额相比 2 月环比怎么样？"
MARCH_REVENUE, MARCH_ORDERS = Decimal("219912.81"), Decimal(169)
# data_analysis@2 has no default acceptance; the pack's verifiers are named explicitly.
ANALYSIS_ACCEPTANCE = Acceptance(required_artifacts=["analysis"], checks=[
    {"id": "artifact_readable"},
    {"id": "required_sections", "sections": ["Question", "Answer", "Evidence"]},
    {"id": "query_evidence"}])
REVENUE_SQL = """
WITH dedup AS (
  SELECT * FROM {items} oi
  WHERE order_item_id = (SELECT min(order_item_id) FROM {items} x
                         WHERE x.order_id = oi.order_id AND x.product_id = oi.product_id)
)
SELECT round(sum(quantity * unit_price), 2) AS revenue
FROM dedup JOIN {orders} o USING (order_id)
WHERE o.status='completed' AND o.order_date LIKE '{month}'
"""
COUNT_SQL = "SELECT count(*) AS orders FROM {orders} WHERE status='completed' AND order_date LIKE '{month}'"


# -- one scripted system ---------------------------------------------------------


class Scripted:
    """A full system whose model answers each task from a queue keyed by the task goal."""

    def __init__(self, tmp_path, repos):
        self.clock = Clock(SUBSCRIBED)
        self.repos = repos
        self.scripts = {}
        self.observations, self.decisions = [], []
        self.model = ScriptedModelAdapter([self.next_step], repeat_last=True)
        self.system = build_system(
            HarnessConfig(artifact_root=tmp_path / "artifacts", background_scope_limit=4), self.model,
            repos=repos, clock=self.clock,
            policy_spec={"users": {"s1": {role: {"paths": [str(tmp_path)]}
                                           for role in ("main", "proactive")}}})

    def next_step(self, context):
        step = self.scripts[context.goal].popleft()
        return step(context) if callable(step) else step

    def enqueue(self, goal, *steps):
        self.scripts.setdefault(goal, deque()).extend(steps)

    def at(self, moment):
        self.clock.now = moment

    async def tick(self):
        return await self.system.scheduler.tick()

    async def run(self, lanes=(RunLane.BACKGROUND,)):
        report = await self.system.worker(lanes=list(lanes)).run_once()
        return await self.system.tasks.get("s1", report.task_id)

    async def checks(self, task):
        records = await self.repos.verifications.list_for_task(task.id)
        return {check.id: check for result in records for check in result.checks}

    async def task_of(self, sub):
        """The newest admitted task of a subscription."""
        records = [r for r in await self.repos.subscriptions.decisions("s1", sub.id) if r.task_id]
        return await self.system.tasks.get("s1", records[-1].task_id)

    async def label_of(self, task_id):
        record = next(r for r in await self.repos.subscriptions.decisions("s1", (
            await self.system.tasks.get("s1", task_id)).subscription_id) if r.task_id == task_id)
        return (record.backfill_label, record.label_source)


def client(c, actor="u1"):
    tokens = [("owner", "u1"), ("peer", "u2")]
    auth = TokenAuth([{"sha256": hashlib.sha256(t.encode()).hexdigest(), "scope_id": "s1", "actor_id": a}
                      for t, a in tokens])
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(c.system, auth)), base_url="http://test",
                             headers={"Authorization": f"Bearer {dict((a, t) for t, a in tokens)[actor]}"})


async def inbox(c):
    async with client(c) as api:
        response = await api.get("/inbox")
    response.raise_for_status()
    return response.json()


async def put_memory(c, body, *, at=None):
    """Store one memory through the user API; ``at`` backdates it."""
    now, c.clock.now = c.clock.now, at or c.clock.now
    try:
        async with client(c) as api:
            response = await api.post("/memories", json=body)
        assert response.status_code == 201, response.text
        record = response.json()
    finally:
        c.clock.now = now
    return f"memory:{record['id']}@{record['version']}"


async def post(c, url, body=None):
    async with client(c) as api:
        response = await api.post(url, json=body)
    assert response.status_code == 200, response.text
    return response.json()


async def main_materials(c, goal):
    main = await c.system.tasks.create(
        TaskRequest(request_key=goal, goal=goal, capability_ref="data_analysis@2"), ACTOR,
        TaskOrigin(agent_role="main", agent_profile_ref="main@1", run_lane="foreground", trigger_type="user"))
    return await c.system.delivery.materials(main)


async def notice_count(c):
    if isinstance(c.repos, InMemoryRepositories):
        return len(c.repos.delivery._s.notices)
    async with c.repos.engine.connect() as conn:
        return (await conn.exec_driver_sql("SELECT count(*) FROM delivery_counters")).scalar_one()


def tool_texts(ctx):
    return [m["content"] for m in ctx.messages if m.get("role") == "tool"]


def submit_watch(ctx):
    output = next(t for t in reversed(tool_texts(ctx)) if "wrote artifact" in t)
    return result_step("Completed the watch", {"decision": output.split(" as ")[1].split()[0]})


# -- calendar samples ------------------------------------------------------------


def later_change(item_id, version, occurred_at, summary, body):
    start = datetime.fromisoformat(occurred_at.replace("Z", "+00:00")) + timedelta(hours=1)
    return {"item_id": item_id, "version": version, "kind": "updated", "occurred_at": occurred_at,
            "title": "组会", "summary": summary, "start": start.isoformat(), "end": (start + timedelta(hours=2)).isoformat(),
            "previous": None, "body": body}


def write_calendar(tmp_path, changes):
    path = tmp_path / "calendar.json"
    path.write_text(json.dumps({"calendar_id": "lab", "changes": list(changes)}, ensure_ascii=False), encoding="utf-8")
    return path


async def calendar_case(tmp_path, repos, changes=(CHANGE,)):
    c = Scripted(tmp_path, repos)
    c.path = write_calendar(tmp_path, changes)
    c.sub = await c.system.proactive.create_subscription(Subscription(
        scope_id="s1", owner_id="u1", goal=CALENDAR_GOAL, subject_ref=str(c.path), resources=[str(c.path)],
        capability_ref="personal_watch@1", schedule="0 * * * *", focus=["组会"], proactivity="normal",
        quiet_hours=(0, 0), created_at=SUBSCRIBED, updated_at=SUBSCRIBED))
    # Episodes are harness-written (the user API stores preferences and facts only).
    c.clock.now = EPISODE_AT
    try:
        c.episode = await c.system.memory.remember(
            "s1", "harness", "episode", "周二无日历变化", status="confirmed", summary="周二无日历变化",
            tags=["watch", c.sub.id], source_ref="task:previous-window", subject_ref=None, expires_at=None)
    finally:
        c.clock.now = FIRST_TICK
    await c.tick()
    c.record, = await c.repos.subscriptions.decisions("s1", c.sub.id)
    assert c.record.decision == "admit", c.record
    return c


async def rerun_window(c):
    """Admit the latest window again, as a retry of a failed watch would."""
    window = [r for r in await c.repos.subscriptions.decisions("s1", c.sub.id)
              if r.input_snapshot.get("kind") == "personal_window"][-1].input_snapshot
    until = datetime.fromisoformat(window["until"]) + timedelta(seconds=30)
    event = Event(scope_id="s1", type=EventType.EXTERNAL, source="scheduler", source_event_id=f"{c.sub.id}:{until.isoformat()}",
                  subject_ref=str(c.path), occurred_at=until, received_at=c.clock(),
                  payload={"kind": "personal_window", "subscription_id": c.sub.id,
                           "since": window["since"], "until": until.isoformat()})
    return await c.system.proactive.on_event(event)


def calendar_decision(c, cite=lambda obs: [], *, silent=False, title="组会时间有变", body=None, proposals=()):
    def write(ctx):
        obs = observation(ctx)
        c.observations.append(obs)
        refs = [obs["changes"][0]["ref"], *cite(obs)]
        text = body or obs["changes"][0]["summary"]
        decision = dict(
            schema_version="1", decision="silent" if silent else "propose_notify",
            rationale="The change is checked against the stored preference.",
            evidence_refs=refs, draft=None if silent else {"title": title, "body": text},
            valid_until=None if silent else (c.clock() + timedelta(days=1)).isoformat(),
            observation_digest=f"Reviewed {obs['changes'][0]['item_id']}@{obs['changes'][0]['version']}.",
            memory_proposals=[dict(p, evidence_refs=list(refs)) for p in proposals])
        c.decisions.append(decision)
        return tool_step(("artifacts.write", {"name": "decision", "media_type": "application/json",
                                              "content": json.dumps(decision, ensure_ascii=False)}))

    c.enqueue(CALENDAR_GOAL, write, submit_watch)


def searched(ctx, summary):
    items, _ = json.JSONDecoder().raw_decode(tool_texts(ctx)[-1].split("\n", 1)[1])
    return next(item["ref"] for item in items if item["summary"] == summary)


async def read_decision(c, item):
    return (await c.system.delivery.read("s1", item["id"]))["decision"]


async def test_m1_preference_decides_to_notify(tmp_path, repos):
    c = await calendar_case(tmp_path, repos)
    preference = await put_memory(c, dict(kind="preference", text="所有组会改期都提醒我", summary="组会改期都提醒"))
    calendar_decision(c, lambda obs: [preference])
    task = await c.run()
    assert task.status == "succeeded", task.error
    item, = await inbox(c)
    decision = await read_decision(c, item)
    assert decision["evidence_refs"] == [f"event:{c.record.input_snapshot['changes'][0].removeprefix('event:')}", preference]
    assert "周四" in decision["draft"]["body"] and "周五" in decision["draft"]["body"]
    assert c.observations[0]["recent_days"][0]["text"] == "周二无日历变化"


async def test_m2_preference_decides_to_stay_silent(tmp_path, repos):
    c = await calendar_case(tmp_path, repos)
    preference = await put_memory(c, dict(kind="preference", text="只提醒当天举行的会议变动", summary="只提醒当天举行的会议变动"))
    calendar_decision(c, lambda obs: [preference], silent=True)
    task = await c.run()
    assert task.status == "succeeded", task.error
    assert await inbox(c) == []
    item, = await repos.delivery.list("s1")
    assert item.mode == "silent"
    refs = c.decisions[0]["evidence_refs"]
    assert refs[0].startswith("event:") and refs[1] == preference
    current = await repos.memories.get("s1", preference.removeprefix("memory:").split("@")[0])
    assert refs[1] == f"memory:{current.id}@{current.version}"
    assert await main_materials(c, "帮我看看组会") == []


class ReadFact:
    """``memory.read`` of the fact that ``memory.search`` just returned."""

    def __init__(self, summary):
        self.summary, self.ref = summary, None

    def __call__(self, ctx):
        self.ref = searched(ctx, self.summary)
        return tool_step(("memory.read", {"ref": self.ref}))


async def test_m3_fact_is_corrected(tmp_path, repos):
    c = await calendar_case(tmp_path, repos)
    await put_memory(c, dict(kind="preference", text="只提醒和我有关的变动", summary="只提醒和我有关的变动"))
    fact_v1 = await put_memory(c, dict(kind="fact", text="本周组会由我汇报", summary="本周组会由我汇报"))
    read = ReadFact("本周组会由我汇报")
    c.enqueue(CALENDAR_GOAL, tool_step(("memory.search", {"query": "组会 汇报"})), read)
    calendar_decision(c, lambda obs: [read.ref])
    first = await c.run()
    assert first.status == "succeeded", first.error
    assert (await c.checks(first))["decision_evidence"].status == "passed"
    assert read.ref == fact_v1 and fact_v1 in c.decisions[0]["evidence_refs"]
    assert len(await inbox(c)) == 1

    # Round two: the user corrects the fact through the API and the calendar gets a new version.
    await post(c, f"/memories/{fact_v1.removeprefix('memory:').split('@')[0]}/revise",
               dict(text="本周组会由同学汇报", summary="本周组会由同学汇报", tags=[]))
    write_calendar(tmp_path, [dict(CHANGE, version=3, occurred_at="2026-11-25T02:30:00Z")])
    c.at(datetime(2026, 11, 25, 3, 0, 5, tzinfo=UTC))
    await c.tick()
    stale = await c.task_of(c.sub)
    assert stale.id != first.id
    calendar_decision(c, lambda obs: [fact_v1])  # the model did not notice the correction
    assert (await c.run()).status == "failed"
    assert (await c.checks(stale))["decision_evidence"].status == "failed"
    assert await inbox(c) == []  # the first reminder is superseded by version 3

    # The window is run again: this time the model searches, reads v2 and stays silent.
    await rerun_window(c)
    retried = await c.task_of(c.sub)
    assert retried.id != stale.id
    read = ReadFact("本周组会由同学汇报")
    c.enqueue(CALENDAR_GOAL, tool_step(("memory.search", {"query": "组会 汇报"})), read)
    calendar_decision(c, lambda obs: [read.ref], silent=True)
    task = await c.run()
    assert task.status == "succeeded", task.error
    assert read.ref != fact_v1 and c.decisions[-1]["decision"] == "silent"
    assert await inbox(c) == []


async def test_m5_citing_without_reading_fails(tmp_path, repos):
    c = await calendar_case(tmp_path, repos)
    await put_memory(c, dict(kind="preference", text="只提醒和我有关的变动", summary="只提醒和我有关的变动"))
    await put_memory(c, dict(kind="fact", text="本周组会由我汇报", summary="本周组会由我汇报"))
    calendar_decision(c, lambda obs: [next(i["ref"] for i in obs["long_term_index"]["items"]
                                           if i["title"].startswith("本周组会由我汇报"))])
    task = await c.run()
    assert task.status == "failed", task
    assert (await c.checks(task))["decision_evidence"].status == "failed"
    assert await inbox(c) == []


async def test_m4_temporary_preference(tmp_path, repos):
    c = await calendar_case(tmp_path, repos)
    await put_memory(c, dict(kind="preference", text="所有组会改期都提醒我", summary="组会改期都提醒"))
    temporary = await put_memory(c, dict(kind="preference", text="本周出差，周五前只提醒当天的变动",
                                         summary="本周出差，周五前只提醒当天的变动",
                                         expires_at="2026-11-27T16:00:00Z"))
    calendar_decision(c, lambda obs: [temporary], silent=True)
    assert (await c.run()).status == "succeeded"
    assert await inbox(c) == []
    assert [p["ref"] for p in c.observations[0]["preferences"]["temporary"]] == [temporary]

    write_calendar(tmp_path, [later_change("group-meeting-w49", 1, "2026-11-28T09:10:00Z", "组会地点改到 3 楼会议室",
                                           "本周组会改到 3 楼会议室，时间不变。")])
    c.at(datetime(2026, 11, 28, 10, 0, 5, tzinfo=UTC))
    await c.tick()
    calendar_decision(c, lambda obs: [])
    assert (await c.run()).status == "succeeded"
    assert all(p["ref"] != temporary for p in c.observations[-1]["preferences"]["temporary"])
    assert [p["ref"] for p in c.observations[-1]["preferences"]["stable"]] != []
    item, = await inbox(c)
    assert item["topic"] == "组会时间有变"


async def test_m6_forget_and_dedup(tmp_path, repos):
    c = await calendar_case(tmp_path, repos)
    preference = await put_memory(c, dict(kind="preference", text="所有组会改期都提醒我", summary="组会改期都提醒"))
    proposal = dict(kind="preference", summary="组会改期提前一天提醒", text="希望在组会改期时提前一天知道。")
    calendar_decision(c, lambda obs: [preference], proposals=[proposal])
    assert (await c.run()).status == "succeeded"
    before, = await inbox(c)
    candidates = await c.repos.memories.list("s1", now=c.clock(), statuses=["candidate"])
    assert [r.summary for r in candidates] == [proposal["summary"]]

    # The same period runs again: nothing new is admitted, so still one reminder.
    c.at(FIRST_TICK + timedelta(minutes=1))
    await c.tick()
    assert len(await c.repos.subscriptions.decisions("s1", c.sub.id)) == 1
    assert [i["id"] for i in await inbox(c)] == [before["id"]]

    # The user forgets the preference; the next change is watched without it.
    await post(c, f"/memories/{preference.removeprefix('memory:').split('@')[0]}/forget")
    write_calendar(tmp_path, [later_change("group-meeting-w49", 1, "2026-11-25T03:10:00Z", "组会地点改到 3 楼会议室",
                                           "下周组会改到 3 楼会议室，时间不变。")])
    c.at(datetime(2026, 11, 25, 4, 0, 5, tzinfo=UTC))
    await c.tick()
    calendar_decision(c, lambda obs: [], silent=True, proposals=[proposal])
    assert (await c.run()).status == "succeeded"
    prefs = c.observations[-1]["preferences"]
    assert all(p["ref"] != preference for p in [*prefs["stable"], *prefs["temporary"]])
    assert {r.summary for r in await c.repos.memories.list("s1", now=c.clock(), statuses=["candidate"])} == {
        proposal["summary"]}

    candidate = next(r for r in await c.repos.memories.list("s1", now=c.clock(), statuses=["candidate"]))
    await post(c, f"/memories/{candidate.id}/reject")
    write_calendar(tmp_path, [later_change("group-meeting-w50", 1, "2026-11-25T05:10:00Z", "组会改到线上",
                                           "下周组会改为线上。")])
    c.at(datetime(2026, 11, 25, 6, 0, 5, tzinfo=UTC))
    await c.tick()
    calendar_decision(c, lambda obs: [], silent=True, proposals=[proposal])
    assert (await c.run()).status == "succeeded"
    assert await c.repos.memories.list("s1", now=c.clock(), statuses=["candidate"]) == []
    assert [i["id"] for i in await inbox(c)] == [before["id"]]


async def test_m7_pinned_and_truncation(tmp_path, repos):
    c = await calendar_case(tmp_path, repos)
    oldest = await put_memory(c, dict(kind="preference", text="组会改期要提前说", summary="组会改期要提前说"),
                              at=FIRST_TICK - timedelta(days=10))
    newer = [await put_memory(c, dict(kind="preference", text=f"偏好 {i}", summary=f"偏好 {i}"),
                              at=FIRST_TICK - timedelta(days=9) + timedelta(minutes=i)) for i in range(11)]
    pinned = await put_memory(c, dict(kind="preference", text="深夜别打扰", summary="深夜别打扰", tags=["pinned"]))
    lease = await c.system.tasks.claim("m7", [RunLane.BACKGROUND])
    task = await c.system.tasks.get("s1", lease.task_id)
    bundle = await c.system.builder.build(task, c.system.agents.resolve_ref(task.agent_profile_ref), lease)
    prefs = observation(bundle)["preferences"]
    assert len(prefs["stable"]) == 10
    assert prefs["stable"][0]["ref"] == pinned and prefs["stable"][0]["pinned"]
    assert oldest in [p["ref"] for p in prefs["stable"]]
    # 13 stable preferences: 10 are shown in full, the other 3 keep their reference and title.
    assert prefs["stable_more"] == [{"ref": newer[i], "summary": f"偏好 {i}"} for i in (2, 1, 0)]


# -- data samples ----------------------------------------------------------------


def query_results(ctx):
    out = []
    for text in tool_texts(ctx):
        if "query_ref: " not in text:
            continue
        ref = next(line.split(": ", 1)[1].strip() for line in text.splitlines() if line.startswith("query_ref: "))
        rows = [line for line in text.splitlines() if line.startswith("| ") and not line.startswith("| ---")]
        cells = [line.split("|")[1:-1] for line in rows]
        out.append((ref, [cell.strip() for cell in cells[1]] if len(cells) > 1 else []))
    return out


def analysis_script(path, question):
    def views(ctx):
        text = next(t for t in tool_texts(ctx) if "\nTable " in t)
        primary = re.search(r"^Table (\S+) \(", text, re.M).group(1)
        return primary, re.search(r"Also registered from this file: (\S+)", text).group(1)

    def revenue(month):
        return lambda ctx: tool_step(("data.query", {"sql": REVENUE_SQL.format(items=views(ctx)[0], orders=views(ctx)[1], month=month)}))

    def count(ctx):
        return tool_step(("data.query", {"sql": COUNT_SQL.format(orders=views(ctx)[1], month="2025-03%")}))

    def write_report(ctx):
        (feb, feb_value), (march, march_value), (orders, orders_value) = query_results(ctx)
        report = (f"# 三月销售回顾\n\n## Question\n{question}\n\n## Answer\n"
                  f"2025 年 3 月已完成订单的销售额为 {march_value[0]}，共 {orders_value[0]} 单；"
                  f"2 月销售额为 {feb_value[0]}。\n\n## Evidence\n"
                  + "".join(f"- query_ref: {ref}\n" for ref in (feb, march, orders)))
        return tool_step(("artifacts.write", {"name": "analysis", "content": report}))

    def submit(ctx):
        refs = [ref for ref, _ in query_results(ctx)]
        return result_step("回答完成", {"analysis": written(ctx)}, refs)

    return [lambda ctx: tool_step(("data.connect", {"path": str(path)})), revenue("2025-02%"), revenue("2025-03%"),
            count, write_report, submit]


def written(ctx):
    return next(t for t in reversed(tool_texts(ctx)) if "wrote artifact" in t).split(" as ")[1].split()[0]


async def baseline_body(c):
    _, text = await c.system.memory.read("s1", "u1", c.baseline.id)
    return json.loads(text)


def watch_for(body, target):
    for index, query in enumerate(body["queries"]):
        for column, value in zip(query["columns"], query["values"][0]):
            if Decimal(str(value)) == target:
                return {"query_index": index, "column": column, "min_relative_change": 0.05}
    raise AssertionError(f"{target} is not in the baseline")


async def analysis_case(tmp_path, repos):
    c = Scripted(tmp_path, repos)
    c.path = write(tmp_path / "dataset", "v1")
    c.enqueue(QUESTION, *analysis_script(c.path, QUESTION))
    c.main = await c.system.tasks.create(
        TaskRequest(request_key=QUESTION, goal=QUESTION, capability_ref="data_analysis@2",
                                    acceptance=ANALYSIS_ACCEPTANCE), ACTOR,
        TaskOrigin(agent_role="main", agent_profile_ref="main@1", run_lane="foreground", trigger_type="user"))
    c.main = await c.run(lanes=(RunLane.FOREGROUND,))
    assert c.main.status == "succeeded", c.main.error
    c.baseline, = await repos.memories.current("s1", now=c.clock(), kinds=["analysis"])
    return c


async def subscribe_analysis(c, target, goal, *, owner="u1", focus=()):
    sub = await c.system.proactive.create_subscription(Subscription(
        scope_id="s1", owner_id=owner, goal=goal, subject_ref=str(c.path), resources=[str(c.path)],
        capability_ref="analysis_watch@1", focus=list(focus), event_filter={"kind": "source_changed"},
        baseline_ref=f"memory:{c.baseline.id}@{c.baseline.version}", watch=watch_for(await baseline_body(c), target),
        created_at=c.clock(), updated_at=c.clock()))
    return sub


def source_changed(c, *, key=None):
    sha = file_digest(c.path)
    return Event(scope_id="s1", type=EventType.EXTERNAL, source="data_watch", source_event_id=key or f"{c.path}@{sha}",
                 subject_ref=str(c.path), occurred_at=c.clock(), received_at=c.clock(),
                 payload={"kind": "source_changed", "path": str(c.path), "sha256": sha, "size_bytes": c.path.stat().st_size})


def analysis_decision(c, goal, *, silent=False, body=None):
    def write(ctx):
        obs = observation(ctx)
        c.observations.append(obs)
        result = obs["recompute"]
        refs, claims = [obs["trigger"]["ref"]], []
        if result["error"]:
            title, text = "监测复算失败", result["error"][:800]
        else:
            threshold = result["threshold"]
            ref = result["queries"][threshold["query_index"]]["query_ref"]
            refs.append(ref)
            claims.append({"query_ref": ref, "column": threshold["column"], "old": threshold["old"],
                           "new": threshold["new"], "delta": threshold["delta"]})
            title = "三月销售额修订"
            text = body or (f"上个月补齐了缺价订单的单价，这是修订而不是新增销售："
                            f"3 月销售额由 {threshold['old']:.2f} 修订为 {threshold['new']:.2f}。")
        decision = dict(
            schema_version="1", decision="silent" if silent else "propose_notify",
            rationale="The recomputed value is compared with the baseline.",
            evidence_refs=refs, draft=None if silent else {"title": title, "body": text},
            valid_until=None if silent else (c.clock() + timedelta(hours=1)).isoformat(),
            observation_digest=f"Recomputed {result['new_sha256'][:12]}.", memory_proposals=[])
        if not result["error"]:
            decision["claims"] = claims
        c.decisions.append(decision)
        return tool_step(("artifacts.write", {"name": "decision", "media_type": "application/json",
                                              "content": json.dumps(decision, ensure_ascii=False)}))

    c.enqueue(goal, write, submit_watch)


async def replace_with_v2(c):
    write(c.path.parent, "v2")


async def item_of(c, sub):
    return next(i for i in await c.repos.delivery.list("s1") if i.subscription_id == sub.id)


async def test_d1_main_leaves_one_baseline(tmp_path, repos):
    c = Scripted(tmp_path, repos)
    c.path = write(tmp_path / "dataset", "v1")

    async def usage(task_id):
        actions = await repos.actions.list_for_task(task_id)
        return len(c.model.calls), sum(a.tool == "data.query" for a in actions)

    writer = next(h for h in c.system.tasks._after_commit if isinstance(h, BaselineWriter))
    seen = []
    original = writer.write

    async def measured(task, outcome):
        before = await usage(task.id)
        await original(task, outcome)
        seen.append((before, await usage(task.id)))

    writer.write = measured
    c.enqueue(QUESTION, *analysis_script(c.path, QUESTION))
    c.main = await c.system.tasks.create(
        TaskRequest(request_key=QUESTION, goal=QUESTION, capability_ref="data_analysis@2",
                                    acceptance=ANALYSIS_ACCEPTANCE), ACTOR,
        TaskOrigin(agent_role="main", agent_profile_ref="main@1", run_lane="foreground", trigger_type="user"))
    c.main = await c.run(lanes=(RunLane.FOREGROUND,))
    assert c.main.status == "succeeded", c.main.error
    assert seen == [((6, 3), (6, 3))], seen
    records = await repos.memories.current("s1", now=c.clock(), kinds=["analysis"])
    record, = records
    body = json.loads((await c.system.memory.read("s1", "u1", record.id))[1])
    body_sha = file_digest(c.path)
    assert body["question"] == QUESTION and body["task_id"] == c.main.id
    assert body["sources"][0]["sha256"] == body_sha and body["sources"][0]["path"] == str(c.path)
    assert body["sources"][0]["tables"] == {"order_items": "orders", "orders": "orders_orders"}
    # The connector normalises whitespace; the statements are otherwise the model's, with the fixture views.
    assert [q["sql"] for q in body["queries"]] == [REVENUE_SQL.format(items="orders", orders="orders_orders", month=m).strip()
                                                  for m in ("2025-02%", "2025-03%")] + [COUNT_SQL.format(orders="orders_orders", month="2025-03%").strip()]
    assert body["queries"][1]["values"] == [["219912.81"]] and body["queries"][2]["values"] == [["169"]]
    verification, = await repos.verifications.list_for_task(c.main.id)
    await c.system.tasks._after_commit_hooks(c.main, TaskOutcome(
        status="succeeded", result_ref=c.main.result_ref, verification_ref=verification.id))
    assert await repos.memories.current("s1", now=c.clock(), kinds=["analysis"]) == records


async def d2_flow(tmp_path, repos):
    c = await analysis_case(tmp_path, repos)
    c.sub = await subscribe_analysis(c, MARCH_REVENUE, "三月销售额变化超过 5% 时告诉我", focus=["销售额"])
    await replace_with_v2(c)
    assert len(await c.system.proactive.on_event(source_changed(c))) == 1
    analysis_decision(c, c.sub.goal)
    task = await c.run()
    assert task.status == "succeeded", task.error
    assert (await c.checks(task))["recompute_replay"].status == "passed"
    threshold = c.observations[0]["recompute"]["threshold"]
    assert (threshold["old"], threshold["new"], threshold["delta"]) == (219912.81, 232944.31, pytest.approx(13031.5))
    assert threshold["relative_change"] == pytest.approx(0.0593, abs=5e-4)
    item, = await inbox(c)
    body = (await read_decision(c, item))["draft"]["body"]
    assert "219912.81" in body and "232944.31" in body
    # PR #45: one aggregate row cannot tell a revision from new records, so a cause is
    # not demanded; the same judgement as scripts/harness/p2_demo.py (attribution_ok).
    assert "修订" in body or "补" in body or "新增订单" not in body
    return c, item


async def test_d2_revision_over_threshold_notifies(tmp_path, repos):
    """Pipeline acceptance only: the deduplicating SQL above is scripted, not written by a model."""
    await d2_flow(tmp_path, repos)


async def test_d3_same_data_stays_silent(tmp_path, repos):
    c = await analysis_case(tmp_path, repos)
    sub = await subscribe_analysis(c, MARCH_ORDERS, "盯住三月订单数", owner="u2")
    await replace_with_v2(c)
    assert len(await c.system.proactive.on_event(source_changed(c))) == 1
    analysis_decision(c, sub.goal, silent=True)
    task = await c.run()
    assert task.status == "succeeded", task.error
    threshold = c.observations[0]["recompute"]["threshold"]
    assert (threshold["old"], threshold["new"], threshold["exceeds_threshold"]) == (169, 169, False)
    assert await inbox(c) == []
    assert await main_materials(c, "三月订单数是多少") == []


async def test_d4_same_digest_is_skipped(tmp_path, repos):
    c = await analysis_case(tmp_path, repos)
    c.sub = await subscribe_analysis(c, MARCH_REVENUE, "三月销售额变化超过 5% 时告诉我")
    await replace_with_v2(c)
    assert len(await c.system.proactive.on_event(source_changed(c))) == 1
    # A redelivery carries the same digest; its event id differs so admission runs again.
    sha = file_digest(c.path)
    assert await c.system.proactive.on_event(source_changed(c, key=f"{c.path}@{sha}#again")) == []
    last = (await c.repos.subscriptions.decisions("s1", c.sub.id))[-1]
    assert (last.decision, last.reason) == ("skip", "unchanged_source")
    assert sum(bool(r.task_id) for r in await c.repos.subscriptions.decisions("s1", c.sub.id)) == 1


async def test_d5_reading_and_mentioning_are_separate(tmp_path, repos):
    c, item = await d2_flow(tmp_path, repos)
    main = await c.system.tasks.create(
        TaskRequest(request_key="d5", goal="三月销售额是多少", capability_ref="data_analysis@2", conversation_id="d5"), ACTOR,
        TaskOrigin(agent_role="main", agent_profile_ref="main@1", run_lane="foreground", trigger_type="user"))
    lease = await c.system.tasks.claim("d5-main", [RunLane.FOREGROUND])
    assert lease.task_id == main.id
    bundle = await c.system.builder.build(main, c.system.agents.resolve_ref(main.agent_profile_ref), lease)
    pointer, = bundle.injected_materials
    assert pointer.ref_ids == [item["id"]]
    ctx = ExecutionContext(lease=lease, actor=ACTOR, agent_role=main.agent_role, run_lane=main.run_lane)
    for index in range(2):
        read = await c.system.gateway.invoke(ctx, ToolCall(
            tool="background_results.read", args={"id": item["id"]}, logical_key=f"read-{index}"))
        assert read.status == "succeeded", read
        assert json.loads(read.summary)["decision"] == c.decisions[-1]
    assert (await c.repos.delivery.get("s1", item["id"])).mode == "notify"
    assert await notice_count(c) == 0
    mentions = [json.loads((await c.system.gateway.invoke(ctx, ToolCall(
        tool="background_results.mention", args={"id": item["id"]}, logical_key=f"mention-{index}"))).summary)["notice"]
        for index in range(2)]
    assert mentions == ["reserved", "already_reserved"]
    assert await notice_count(c) == 1


@pytest.mark.parametrize("access", ["same_scope_peer", "paused_owner"])
async def test_private_background_result_isolation(tmp_path, repos, access):
    from harness.contracts import AuthorizedCall, NotFound
    from harness.storage.runtime_controls import actor_pause_key

    c, item = await d2_flow(tmp_path, repos)
    actor = ACTOR if access == "paused_owner" else Actor(scope_id=ACTOR.scope_id, actor_id="u2")
    main = await c.system.tasks.create(
        TaskRequest(request_key="private-result", goal=c.main.goal, capability_ref="data_analysis@2",
                    input_refs=[item["subject_ref"]]), actor,
        TaskOrigin(agent_role="main", agent_profile_ref="main@1", run_lane="foreground", trigger_type="user"))
    lease = await c.system.tasks.claim("private-main", [RunLane.FOREGROUND])
    assert lease.task_id == main.id
    ctx = ExecutionContext(lease=lease, actor=actor, agent_role=main.agent_role, run_lane=main.run_lane)
    if access == "paused_owner":
        assert [p.ref_ids for p in await c.system.delivery.materials(main)] == [[item["id"]]]
        await repos.events.set_pause(actor_pause_key(actor.scope_id, actor.actor_id), True, c.clock())
    assert not await c.system.delivery.materials(main)
    for name, args in (("read", {"explicit": True}), ("mention", {})):
        tool = "background_results." + name
        args = {"id": item["id"], **args}
        connector = c.system.gateway._connectors[tool]
        direct = AuthorizedCall(action_id=tool, task_id=main.id, attempt_id=lease.attempt_id,
                                scope_id=actor.scope_id, actor_id=ACTOR.actor_id,
                                tool=tool, args=args, logical_key=tool)
        with pytest.raises(NotFound):
            await connector.execute(direct)
        outcome = await c.system.gateway.invoke(ctx, ToolCall(tool=tool, args=args, logical_key=tool))
        assert outcome.status == "denied"
    assert not (await repos.delivery.get(actor.scope_id, item["id"])).notice_reserved


async def test_d6_label_sources(tmp_path, repos):
    c = await analysis_case(tmp_path, repos)
    first = await subscribe_analysis(c, MARCH_REVENUE, "三月销售额变化超过 5% 时告诉我")
    silent = await subscribe_analysis(c, MARCH_ORDERS, "盯住三月订单数", owner="u2")
    other = await subscribe_analysis(c, MARCH_REVENUE, "我也想看三月销售额", owner="u2")
    await replace_with_v2(c)
    assert len(await c.system.proactive.on_event(source_changed(c))) == 3
    analysis_decision(c, first.goal)
    analysis_decision(c, silent.goal, silent=True)
    analysis_decision(c, other.goal)
    for _ in range(3):
        task = await c.run()
        assert task.status == "succeeded", task.error
    assert len(await inbox(c)) == 2
    first_item, other_item = await item_of(c, first), await item_of(c, other)
    silent_task = await c.task_of(silent)
    assert (await c.label_of(first_item.task_id))[0] is None and await notice_count(c) == 0

    async def ack(item, body, *, status_code=200):
        async with client(c) as api:
            response = await api.post(f"/inbox/{item.id}/ack", json=body)
        assert response.status_code == status_code, response.text

    await ack(first_item, {"status": "ignored"})
    assert await c.label_of(first_item.task_id) == ("not_useful", "behavior")
    await ack(other_item, {"status": "read", "label": "useful"})
    assert await c.label_of(other_item.task_id) == ("useful", "explicit")
    counted = await notice_count(c)
    await post(c, f"/subscriptions/{silent.id}/decisions/{silent_task.id}/label", {"label": "not_useful"})
    assert await c.label_of(silent_task.id) == ("not_useful", "explicit")
    assert await notice_count(c) == counted == 2
    # A forward status change never replaces an explicit rating.
    await ack(other_item, {"status": "ignored"})
    await ack(other_item, {"status": "handled", "label": "harmful"}, status_code=409)
    assert await c.label_of(other_item.task_id) == ("useful", "explicit")
    assert (await c.repos.delivery.get("s1", other_item.id)).status == "ignored"


async def test_d7_revoked_before_delivery(tmp_path, repos, monkeypatch):
    c = await analysis_case(tmp_path, repos)
    c.sub = await subscribe_analysis(c, MARCH_REVENUE, "三月销售额变化超过 5% 时告诉我")
    await replace_with_v2(c)
    assert len(await c.system.proactive.on_event(source_changed(c))) == 1
    analysis_decision(c, c.sub.goal)
    verify = c.system.verifier.verify

    async def revoke_then_verify(candidate, task):
        # The recompute is done and the decision is written; the user revokes before the result is accepted.
        await c.system.proactive.revoke("s1", c.sub.id)
        return await verify(candidate, task)

    monkeypatch.setattr(c.system.verifier, "verify", revoke_then_verify)
    task = await c.run()
    assert c.decisions[-1]["decision"] == "propose_notify"
    assert task.status == "cancelled", task
    assert await inbox(c) == [] and await c.repos.delivery.list("s1") == []
    assert await notice_count(c) == 0


async def test_d8_recompute_failure_is_not_silent(tmp_path, repos):
    c = await analysis_case(tmp_path, repos)
    c.sub = await subscribe_analysis(c, MARCH_REVENUE, "三月销售额变化超过 5% 时告诉我")
    await replace_with_v2(c)
    with duckdb.connect(str(c.path)) as con:
        con.execute("ALTER TABLE order_items DROP COLUMN unit_price")
    assert len(await c.system.proactive.on_event(source_changed(c))) == 1
    analysis_decision(c, c.sub.goal)
    task = await c.run()
    assert task.status == "succeeded", task.error
    assert (await c.checks(task))["recompute_replay"].status == "passed"
    item, = await inbox(c)
    assert item["topic"] == "监测复算失败"
    body = (await read_decision(c, item))["draft"]["body"]
    assert "unit_price" in body
