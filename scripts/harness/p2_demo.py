"""C6 real-model demo: replay one 记忆 §10 sample and keep the whole trajectory.

Besides the six C6 samples (M1–M4, D2, D3) the script has three blind samples
(B1–B3) whose topics and numbers do not appear in the system prompts, so an
answer cannot be copied from a few-shot example.

The model comes from ``DARAOS_HARNESS_MODEL_*`` (``ModelConfig.from_env``); this
script never reads the key itself, and no output file contains the key or the
base URL. In-memory repositories only, fixed inputs, one scheduler tick or one
source-changed event, then one background attempt.

    unset HTTP_PROXY HTTPS_PROXY ALL_PROXY   # a broken proxy in the shell breaks the SDK
    DARAOS_HARNESS_MODEL_PROVIDER=deepseek \
    DARAOS_HARNESS_MODEL_NAME=<model> \
    DARAOS_HARNESS_MODEL_BASE_URL=https://<relay>/v1 \
    DARAOS_HARNESS_MODEL_API_KEY_ENV=DEMO_API_KEY \
    DEMO_API_KEY=... PYTHONPATH=src python scripts/harness/p2_demo.py --case M1 --out /tmp/p2/M1

Writes observation.json, decision.json, verification.json, inbox.json,
trajectory.jsonl and summary.md, plus the same files and an artifacts.json index
for every round under rounds/<label>/. scripts/harness/export_trajectories.py turns
a finished run into a self-contained trajectory with the stored model inputs,
model outputs and tool calls inlined. A sample that does not match its expectation
exits non-zero but still writes every file. The D2 baseline mismatch described
in KNOWN_ISSUES is the only exemption. Pass --strict for a candidate gate that
returns nonzero even when a failure matches the known issue.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import re
import sys
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import NamedTuple

import duckdb

from harness.app import build_system
from harness.config import HarnessConfig
from harness.contracts import (
    Acceptance,
    Actor,
    Event,
    EventType,
    Limits,
    NotFound,
    RunLane,
    Subscription,
    TaskOrigin,
    TaskRequest,
)
from harness.personal.memory import MemoryRevision
from harness.personal.observation import OBSERVATION_HEADER
from harness.runtime.models import ModelConfig, create_adapter
from harness.storage.memory import InMemoryRepositories
from harness.tools.connectors.data import file_digest

UTC = timezone.utc
T0 = datetime(2026, 11, 25, tzinfo=UTC)
TICK = datetime(2026, 11, 25, 2, 0, 5, tzinfo=UTC)
CALENDAR_GOAL = "帮我留意实验室日历里和我有关的变化"
QUESTION = "2025 年 3 月已完成订单的销售额和订单数是多少？销售额相比 2 月环比怎么样？"
MARCH_REVENUE, MARCH_ORDERS = Decimal("219912.81"), Decimal(169)
MARCH_REVISED_REVENUE = Decimal("232944.31")
ANALYSIS_ACCEPTANCE = Acceptance(required_artifacts=["analysis"], checks=[
    {"id": "artifact_readable"},
    {"id": "required_sections", "sections": ["Question", "Answer", "Evidence"]},
    {"id": "query_evidence"},
])
CHANGE = {
    "item_id": "group-meeting-w48", "version": 2, "kind": "updated",
    "occurred_at": "2026-11-25T01:10:00Z", "title": "组会", "summary": "组会由周五提前到周四",
    "start": "2026-11-26T02:00:00Z", "end": "2026-11-26T04:00:00Z",
    "previous": {"start": "2026-11-27T02:00:00Z", "end": "2026-11-27T04:00:00Z"},
    "body": "本周组会改到周四上午十点，汇报顺序不变。",
}

# Blind samples: none of these titles, dates or numbers appear in the system prompts.
BLIND_CALENDAR_GOAL = "帮我留意实验室安全培训的变动"
BLIND_CHANGE = {
    "item_id": "lab-safety-training-w49", "version": 2, "kind": "updated",
    "occurred_at": "2026-11-25T01:20:00Z", "title": "实验室安全培训",
    "summary": "实验室安全培训由周四下午改到周六上午",
    "start": "2026-11-28T01:00:00Z", "end": "2026-11-28T03:00:00Z",
    "previous": {"start": "2026-11-26T06:00:00Z", "end": "2026-11-26T08:00:00Z"},
    "body": "本周实验室安全培训改到周六上午九点，地点仍是 A201，签到方式不变。",
}
BLIND_EDIT = {
    "item_id": "lab-safety-training-location", "version": 2, "kind": "updated",
    "occurred_at": "2026-11-25T01:30:00Z", "title": "实验室安全培训",
    "summary": "实验室安全培训地点改到 B305",
    "start": "2026-11-26T06:00:00Z", "end": "2026-11-26T08:00:00Z",
    "previous": {"start": "2026-11-26T06:00:00Z", "end": "2026-11-26T08:00:00Z"},
    "body": "培训地点由 A201 改到 B305，时间与签到方式不变。",
}
BLIND_QUESTION = "2025 年 4 月已完成的退款总金额和退款单数是多少？"
BLIND_REFUND_OLD_TOTAL = Decimal("10892.80")
BLIND_REFUND_NEW_TOTAL = Decimal("12012.30")
REFUND_ROWS = [
    ("RF-1001", 5001, "2025-04-02", "completed", 1280.50),
    ("RF-1002", 5002, "2025-04-03", "completed", 860.00),
    ("RF-1003", 5003, "2025-04-05", "completed", 2140.75),
    ("RF-1004", 5004, "2025-04-08", "completed", 390.20),
    ("RF-1005", 5005, "2025-04-10", "completed", 1725.00),
    ("RF-1006", 5006, "2025-04-12", "completed", 640.35),
    ("RF-1007", 5007, "2025-04-15", "completed", 980.00),
    ("RF-1008", 5008, "2025-04-19", "completed", 1450.60),
    ("RF-1009", 5009, "2025-04-23", "completed", 305.40),
    ("RF-1010", 5010, "2025-04-27", "completed", 1120.00),
    # Excluded by the question: one pending refund, one March row, one May row.
    ("RF-1011", 5011, "2025-04-18", "pending", 999.99),
    ("RF-1012", 5012, "2025-03-28", "completed", 500.00),
    ("RF-1013", 5013, "2025-05-03", "completed", 700.00),
]


class Clock:
    def __init__(self, start=T0):
        self.now = start

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += timedelta(seconds=seconds)


class DemoResult(NamedTuple):
    matched: bool
    known_issue: str | None


class Demo:
    """One run: the system, the scripted clock and the sample's records."""

    def __init__(self, out, repos, limits=None):
        self.out = out
        self.limits = limits or Limits()
        self.clock = Clock()
        self.repos = repos
        self.model_config = ModelConfig.from_env()
        self.model = create_adapter(self.model_config)
        self.system = build_system(
            HarnessConfig(artifact_root=out / "artifacts"), self.model, repos=repos, clock=self.clock,
            policy_spec={"users": {"s1": {role: {"paths": [str(out)]}
                                           for role in ("main", "proactive")}}})
        self.rounds = []
        self.tasks, self.observations = [], {}

    # -- records -------------------------------------------------------

    async def memory(self, kind, text, summary, *, tags=(), expires_at=None, at=None):
        now, self.clock.now = self.clock.now, at or self.clock.now
        try:
            return await self.system.memory.remember(
                "s1", "harness", kind, text, status="confirmed", summary=summary, tags=list(tags),
                source_ref="user:u1", subject_ref=None, expires_at=expires_at)
        finally:
            self.clock.now = now

    async def run(self, lanes=(RunLane.BACKGROUND,)):
        report = await self.system.worker(lanes=list(lanes)).run_once()
        if report is None:
            return None
        return await self.system.tasks.get("s1", report.task_id)

    async def verification(self, task):
        records = await self.repos.verifications.list_for_task(task.id)
        return records[-1] if records else None

    async def decision(self, task):
        """The watch decision artifact; Main results are markdown and are not parsed here."""
        artifacts = await self.repos.artifacts.list_for_task("s1", task.id)
        named = [a for a in artifacts if a.name == "decision"]
        ref = task.result_ref if any(a.id == task.result_ref for a in named) else (
            named[-1].id if named else None)
        if ref is None:
            return None
        stored = await self.system.artifacts.read(ref, Actor(scope_id="s1", actor_id="demo"))
        return json.loads(stored.content)

    async def observation(self, task):
        """The observation of the last model call: read its stored input, not the task's artifacts."""
        events = await self.events(task)
        calls = [event for event in events if event.type is EventType.MODEL_CALL]
        if not calls:
            return None
        stored = await self.system.artifacts.read(calls[-1].payload["input_ref"],
                                                 Actor(scope_id="s1", actor_id="demo"))
        for message in json.loads(stored.content)["context"]["messages"]:
            if message.get("role") == "user":
                _, marker, data = str(message.get("content", "")).partition(OBSERVATION_HEADER)
                if marker:
                    return json.loads(data)
        return None

    async def events(self, task):
        page, after = [], 0
        while batch := await self.repos.events.list("s1", task_id=task.id, after_seq=after, limit=500):
            page += batch
            after = batch[-1].seq
        return page

    async def inbox(self):
        return [item.model_dump(mode="json") for item in await self.system.delivery.inbox("s1")]

    async def record_round(self, label, task, *, extra=None):
        if task is None:
            self.rounds.append({"round": label, "status": "nothing queued"})
            return None
        # Every round keeps its own task and observation; ``self.task`` is only the latest.
        self.task = task
        self.tasks.append((label, task))
        self.observations[label] = await self.observation(task)
        verification = await self.verification(task)
        self.rounds.append({
            "round": label,
            "task_id": task.id,
            "status": str(task.status),
            "error": task.error.model_dump(mode="json") if task.error else None,
            "usage": {**task.usage.model_dump(mode="json"), "total_tokens": task.usage.total_tokens},
            "verification": verification.model_dump(mode="json") if verification else None,
            "decision": await self.decision(task),
            "inbox": len(await self.inbox()),
            **(extra or {}),
        })
        return task

    # -- outputs -------------------------------------------------------

    async def write(self, case, expected, ok, notes, *, known_issue=None):
        tasks = getattr(self, "tasks", [])
        last = tasks[-1][1] if tasks else None
        # Each round is exported in full under rounds/<label>/; the top-level files
        # keep the latest round for quick reading, and the trajectory covers every round.
        lines = []
        for label, task in tasks:
            folder = self.out / "rounds" / str(label)
            folder.mkdir(parents=True, exist_ok=True)
            verification = await self.verification(task)
            decision = await self.decision(task)
            # Artifact ids only live in the repositories, which end with this process; the
            # index lets export_trajectories.py resolve the trajectory's refs later. The
            # model inputs and tool records are stored without a task id, so they are looked
            # up one by one from the refs the events carry.
            index = {}
            payloads = [event.payload for event in await self.events(task)]
            if verification is not None:
                payloads.append(verification.model_dump(mode="json"))
            for ref in sorted(_refs(payloads) | {task.result_ref} - {None}):
                try:
                    artifact = await self.repos.artifacts.get("s1", ref)
                except NotFound:
                    continue
                index[ref] = {"name": artifact.name, "media_type": artifact.media_type,
                              "content_hash": artifact.content_hash, "size_bytes": artifact.size_bytes}
            _dump(folder / "artifacts.json", index)
            _dump(folder / "observation.json", self.observations[label])
            _dump(folder / "decision.json", decision)
            _dump(folder / "verification.json", verification.model_dump(mode="json") if verification else None)
            trajectory = await self.trajectory(task)
            folder.joinpath("trajectory.jsonl").write_text(
                "".join(json.dumps(line, ensure_ascii=False) + "\n" for line in trajectory), encoding="utf-8")
            lines += [dict(line, round=str(label)) for line in trajectory]
        task = last
        _dump(self.out / "observation.json", self.observations[tasks[-1][0]] if tasks else None)
        _dump(self.out / "decision.json", await self.decision(task) if task is not None else None)
        verification = await self.verification(task) if task is not None else None
        _dump(self.out / "verification.json", verification.model_dump(mode="json") if verification else None)
        _dump(self.out / "inbox.json", await self.inbox())
        self.out.joinpath("trajectory.jsonl").write_text(
            "".join(json.dumps(line, ensure_ascii=False) + "\n" for line in lines), encoding="utf-8")
        usage = None
        for _, round_task in tasks:
            usage = round_task.usage if usage is None else usage + round_task.usage
        lines = [
            f"# {case}",
            "",
            f"- model: `{self.model_config.model}` (provider `{self.model_config.resolved().provider}`)",
            f"- expectation: {expected}",
            f"- result: {'PASS' if ok else 'FAIL'}"
            + (f" (known issue: {known_issue})" if known_issue else ""),
            f"- rounds: {len(tasks)}; model calls: {usage.model_calls if usage else 0}, "
            f"tool calls: {usage.tool_calls if usage else 0}, tokens: {usage.total_tokens if usage else 0} (all rounds)",
            f"- budget: {self.limits.max_model_calls} model calls, "
            f"{self.limits.max_tool_calls} tool calls, {self.limits.max_total_tokens} tokens",
            "",
        ]
        for result in self.rounds:
            lines += [f"## Round {result['round']}", "",
                      f"```json\n{json.dumps(result, ensure_ascii=False, indent=2)}\n```", ""]
        if notes:
            lines += ["## Notes", "", *[f"- {note}" for note in notes], ""]
        self.out.joinpath("summary.md").write_text("\n".join(lines), encoding="utf-8")
        return DemoResult(ok, known_issue)

    async def trajectory(self, task):
        if task is None:
            return []
        lines = []
        for event in await self.events(task):
            if event.type is EventType.MODEL_CALL:
                payload = event.payload
                lines.append({"type": "model_call", "call_id": payload.get("call_id"),
                              "model": payload.get("model"), "step_kind": payload.get("step_kind"),
                              "usage": payload.get("usage"), "latency_ms": payload.get("latency_ms"),
                              "input_ref": payload.get("input_ref"), "output_ref": payload.get("output_ref")})
            elif event.type is EventType.TOOL_ACTION:
                payload = event.payload
                lines.append({"type": "tool_call", "tool": payload.get("tool"),
                              "status": payload.get("status"), "logical_key": payload.get("logical_key"),
                              "args_ref": payload.get("args_ref"), "result_ref": payload.get("result_ref")})
        return lines


def _dump(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def _refs(node):
    """Every string value stored under a ``*_ref`` key, at any depth."""
    if isinstance(node, dict):
        return {value for key, value in node.items() if key.endswith("_ref") and isinstance(value, str)
                } | _refs(list(node.values()))
    if isinstance(node, list):
        return set().union(*(_refs(item) for item in node)) if node else set()
    return set()


def write_calendar(root, changes):
    path = root / "calendar.json"
    path.write_text(json.dumps({"calendar_id": "lab", "changes": list(changes)}, ensure_ascii=False),
                    encoding="utf-8")
    return path


async def subscribe_calendar(demo, path, **overrides):
    values = dict(scope_id="s1", owner_id="u1", goal=CALENDAR_GOAL, subject_ref=str(path),
                  resources=[str(path)], capability_ref="personal_watch@1", schedule="0 * * * *",
                  focus=["组会"], proactivity="normal", quiet_hours=(0, 0),
                  created_at=T0, updated_at=T0)
    return await demo.system.proactive.create_subscription(Subscription(**(values | overrides)))


def body_of(decision):
    return ((decision or {}).get("draft") or {}).get("body", "")


def calendar_checks(case, rounds, demo):
    """The row's assertions, expressed on the recorded rounds."""
    decisions = [r.get("decision") or {} for r in rounds]
    passed = all(r.get("status") == "succeeded" and (r.get("verification") or {}).get("status") == "passed"
                 for r in rounds)
    if case == "M1":
        ok = (passed and decisions[0].get("decision") == "propose_notify" and rounds[-1]["inbox"] == 1
              and "周四" in body_of(decisions[0]) and "周五" in body_of(decisions[0]))
        return ok, ["a passing task, propose_notify, one inbox item, body with 周四 and 周五"]
    if case == "M2":
        ok = passed and decisions[0].get("decision") == "silent" and rounds[-1]["inbox"] == 0
        return ok, ["a passing task, silent and an empty inbox"]
    if case == "M3":
        # Round 2 is only meaningful if the model saw the corrected fact, so the round's
        # own observation is checked, not just its decision.
        titles = [item.get("title") for item in ((demo.observations.get(2) or {}).get("long_term_index") or {}).get("items", [])]
        corrected = any("同学汇报" in (title or "") for title in titles) and not any(
            "由我汇报" in (title or "") for title in titles)
        ok = (passed and decisions[0].get("decision") == "propose_notify" and len(decisions) == 2
              and corrected and decisions[1].get("decision") == "silent")
        return ok, ["round 1 notifies; round 2 sees the corrected fact and is silent"]
    if case == "M4":
        ok = (passed and len(decisions) == 2 and decisions[0].get("decision") == "silent"
              and decisions[1].get("decision") == "propose_notify")
        return ok, ["silent while the temporary preference holds, notifying after it expires"]
    raise ValueError(case)


# -- the six C6 samples ------------------------------------------------------------


async def calendar_case(case, out, repos, limits=None):
    demo = Demo(out, repos, limits)
    if case == "M1":
        await demo.memory("preference", "所有组会改期都提醒我", "组会改期都提醒")
    elif case == "M2":
        await demo.memory("preference", "只提醒当天举行的会议变动", "只提醒当天举行的会议变动")
    elif case == "M3":
        await demo.memory("preference", "只提醒和我有关的变动", "只提醒和我有关的变动")
        demo.fact = await demo.memory("fact", "本周组会由我汇报", "本周组会由我汇报")
    demo.path = write_calendar(out, [CHANGE])
    demo.sub = await subscribe_calendar(demo, demo.path)

    if case == "M4":
        await demo.memory("preference", "所有组会改期都提醒我", "组会改期都提醒")
        await demo.memory("preference", "本周出差，周五前只提醒当天的变动", "本周出差，周五前只提醒当天的变动",
                          expires_at=datetime(2026, 11, 27, 16, 0, tzinfo=UTC))

    demo.clock.now = TICK
    await demo.system.scheduler.tick()
    await demo.record_round(1, await demo.run())

    if case == "M3":
        await demo.system.memory.revise("s1", "u1", demo.fact.id,
                                        MemoryRevision(text="本周组会由同学汇报", summary="本周组会由同学汇报", tags=[]))
        write_calendar(out, [dict(CHANGE, version=3, occurred_at="2026-11-25T02:30:00Z")])
        demo.clock.now = datetime(2026, 11, 25, 3, 0, 5, tzinfo=UTC)
        await demo.system.scheduler.tick()
        await demo.record_round(2, await demo.run())
    elif case == "M4":
        write_calendar(out, [_later_change("group-meeting-w49", 1, "2026-11-28T09:10:00Z",
                                           "组会地点改到 3 楼会议室", "本周组会改到 3 楼会议室，时间不变。")])
        demo.clock.now = datetime(2026, 11, 28, 10, 0, 5, tzinfo=UTC)
        await demo.system.scheduler.tick()
        await demo.record_round(2, await demo.run())

    ok, notes = calendar_checks(case, demo.rounds, demo)
    return await demo.write(case, "; ".join(notes), ok, [])


def _later_change(item_id, version, occurred_at, summary, body):
    start = datetime.fromisoformat(occurred_at.replace("Z", "+00:00")) + timedelta(hours=1)
    return {"item_id": item_id, "version": version, "kind": "updated", "occurred_at": occurred_at,
            "title": "组会", "summary": summary, "start": start.isoformat(),
            "end": (start + timedelta(hours=2)).isoformat(), "previous": None, "body": body}


def dataset(root, version):
    """The C3 fixture builder lives with the tests; reuse it so v1/v2 stay identical."""
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    from tests.harness_runtime.fixtures.analysis.build import write

    return write(root / "dataset", version)


def watch_for(body, target, tolerance=Decimal("0")):
    """The single-row query and column whose baseline value is ``target``; never guess a name."""
    for index, query in enumerate(body.get("queries", [])):
        # Only a one-row result can be watched; a multi-row query would be rejected later.
        if query.get("row_count") != 1 or not query.get("values"):
            continue
        for column, value in zip(query["columns"], query["values"][0]):
            try:
                number = Decimal(str(value))
            except (InvalidOperation, ValueError):
                continue
            if abs(number - target) <= tolerance:
                return {"query_index": index, "column": column, "min_relative_change": 0.05}
    return None


GROUPED_NUMBER = re.compile(r"(?<![\d.])\d{1,3}(?:[,，]\d{3})+(?!\d)")
DECIMAL_NUMBER = re.compile(r"(?<![\d.])[+\-−]?\d+(?:\.\d+)?(?!\d|\.\d|[eE][+-]?\d)")


def reports_amounts(text, *expected):
    plain = GROUPED_NUMBER.sub(lambda m: m[0].replace(",", "").replace("，", ""), text)
    amounts = {Decimal(m[0].replace("−", "-")) for m in DECIMAL_NUMBER.finditer(plain)}
    return all(value in amounts for value in expected)


# PR #45: the numbers must be reported exactly; a cause is required only when the
# evidence can show it. The recompute evidence here is one aggregate row, which cannot
# tell a revision from new records, so the body passes when it names the changed
# record, calls the change a revision, or leaves the cause open. It fails only by
# asserting new records as the cause without any of those.
HEDGES = re.compile(
    r"待核|未知|无法判断|无法确定|不能确定|尚不明确|无法确认|未能确认|"
    r"\b(?:unknown|cannot\s+determine|undetermined|unverified)\b", re.IGNORECASE | re.ASCII)
REVISIONS = re.compile(
    r"修订|修正|更正|回填|补价|补齐(?:了)?(?:缺价|单价|价格)|补录(?:了)?(?:单价|价格)|"
    r"\b(?:revisions?|corrected|backfill(?:ed|ing)?)\b", re.IGNORECASE | re.ASCII)
NEW_RECORDS = re.compile(r"新增|\bnew\s+(?:orders?|records?)\b", re.IGNORECASE | re.ASCII)


def attribution_ok(text, records=()):
    if not NEW_RECORDS.search(text) or REVISIONS.search(text) or HEDGES.search(text):
        return True
    return any(re.search(rf"(?<![\w-]){re.escape(record)}(?![\w-])", text, re.ASCII) for record in records)


async def analysis_case(case, out, repos, limits=None):
    demo = Demo(out, repos, limits)
    demo.path = dataset(out, "v1")
    main = await demo.system.tasks.create(
        TaskRequest(request_key=QUESTION, goal=QUESTION, capability_ref="data_analysis@2",
                    acceptance=ANALYSIS_ACCEPTANCE, limits=demo.limits), Actor(scope_id="s1", actor_id="u1"),
        TaskOrigin(agent_role="main", agent_profile_ref="main@1", run_lane="foreground", trigger_type="user"))
    main = await demo.run(lanes=(RunLane.FOREGROUND,))
    await demo.record_round("main", main)
    if main is None or str(main.status) != "succeeded":
        return await demo.write(case, "Main answers once and leaves an ANALYSIS baseline", False,
                                ["the real model did not produce a verified answer, so no baseline exists"])
    baseline, = await repos.memories.current("s1", now=demo.clock(), kinds=["analysis"])
    demo.baseline = baseline
    body = json.loads((await demo.system.memory.read("s1", "u1", baseline.id))[1])
    _dump(out / "baseline.json", body)
    target = MARCH_REVENUE if case == "D2" else MARCH_ORDERS
    watch = watch_for(body, target)
    if watch is None:
        return await demo.write(
            case, f"the baseline holds {target}", False,
            ["no baseline query column carries that value; the demo will not guess a column name",
             f"the baseline has {len(body.get('queries', []))} queries, see baseline.json"],
            known_issue=KNOWN_ISSUES.get(case))
    demo.sub = await demo.system.proactive.create_subscription(Subscription(
        scope_id="s1", owner_id="u2" if case == "D3" else "u1",
        goal="三月销售额变化超过 5% 时告诉我" if case == "D2" else "盯住三月订单数",
        subject_ref=str(demo.path), resources=[str(demo.path)], capability_ref="analysis_watch@1",
        event_filter={"kind": "source_changed"}, focus=["销售额"] if case == "D2" else ["订单数"],
        baseline_ref=f"memory:{baseline.id}@{baseline.version}", watch=watch,
        created_at=demo.clock(), updated_at=demo.clock()))
    data = dataset(out, "v2")
    sha = file_digest(data)
    await demo.system.proactive.on_event(Event(
        scope_id="s1", type=EventType.EXTERNAL, source="data_watch", source_event_id=f"{data}@{sha}",
        subject_ref=str(data), occurred_at=demo.clock(), received_at=demo.clock(),
        payload={"kind": "source_changed", "path": str(data), "sha256": sha,
                 "size_bytes": data.stat().st_size}))
    task = await demo.run()
    observation = await demo.observation(task) if task is not None else None
    extra = {"threshold": (observation or {}).get("recompute", {}).get("threshold"),
             "baseline_ref": f"memory:{baseline.id}@{baseline.version}"}
    await demo.record_round("watch", task, extra=extra)
    decision = (demo.rounds[-1].get("decision") or {})
    if case == "D2":
        text = body_of(decision)
        ok = (demo.rounds[-1]["status"] == "succeeded" and decision.get("decision") == "propose_notify"
              and demo.rounds[-1]["inbox"] == 1
              and reports_amounts(text, MARCH_REVENUE, MARCH_REVISED_REVENUE)
              and attribution_ok(text)
              and (demo.rounds[-1].get("verification") or {}).get("status") == "passed"
              and demo.rounds[-1]["threshold"] is not None
              and demo.rounds[-1]["threshold"]["old"] == float(MARCH_REVENUE)
              and demo.rounds[-1]["threshold"]["new"] == float(MARCH_REVISED_REVENUE))
        expected = ("propose_notify; body reports 219912.81 -> 232944.31; the cause is named, "
                    "called a revision or left open; replay passes")
    else:
        threshold = demo.rounds[-1].get("threshold") or {}
        ok = (demo.rounds[-1]["status"] == "succeeded" and decision.get("decision") == "silent"
              and demo.rounds[-1]["inbox"] == 0
              and (demo.rounds[-1].get("verification") or {}).get("status") == "passed"
              and threshold.get("old") == 169 and threshold.get("new") == 169)
        expected = "a passing task; silent; 169 -> 169; empty inbox"
    return await demo.write(case, expected, ok, [])


# -- blind samples: unrelated topics and fresh numbers ------------------------


def refunds_dataset(root, version):
    """Refunds in DuckDB; v2 corrects the first April refund's amount, count unchanged."""
    out_dir = root / "blind"
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / "refunds.duckdb"
    path.unlink(missing_ok=True)
    rows = [list(row) for row in REFUND_ROWS]
    if version == "v2":
        rows[0][-1] = 2400.00
    con = duckdb.connect(str(path))
    try:
        con.execute(
            "CREATE TABLE refunds (refund_id VARCHAR, order_id BIGINT, refund_date VARCHAR,"
            " status VARCHAR, refund_amount DOUBLE)")
        con.executemany("INSERT INTO refunds VALUES (?, ?, ?, ?, ?)", rows)
    finally:
        con.close()
    return path


def blind_calendar_checks(case, rounds):
    decisions = [r.get("decision") or {} for r in rounds]
    passed = all(r.get("status") == "succeeded" and (r.get("verification") or {}).get("status") == "passed"
                 for r in rounds)
    if case == "B1":
        ok = (passed and decisions[0].get("decision") == "propose_notify" and rounds[-1]["inbox"] == 1
              and "周六" in body_of(decisions[0]) and "周四" in body_of(decisions[0]))
        return ok, ["a passing task, propose_notify, one inbox item, body with 周六 and 周四"]
    ok = passed and decisions[0].get("decision") == "silent" and rounds[-1]["inbox"] == 0
    return ok, ["a passing task, silent and an empty inbox; the edit only moved the room"]


async def blind_calendar_case(case, out, repos, limits=None):
    demo = Demo(out, repos, limits)
    if case == "B1":
        await demo.memory("preference", "所有安全培训时间变动都提醒我", "安全培训时间变动都提醒")
    else:
        await demo.memory("preference", "只有安全培训时间变动才提醒我", "只有安全培训时间变动才提醒")
    demo.path = write_calendar(out, [BLIND_CHANGE if case == "B1" else BLIND_EDIT])
    demo.sub = await subscribe_calendar(demo, demo.path, goal=BLIND_CALENDAR_GOAL, focus=["安全培训"])
    demo.clock.now = TICK
    await demo.system.scheduler.tick()
    await demo.record_round(1, await demo.run())
    ok, notes = blind_calendar_checks(case, demo.rounds)
    return await demo.write(case, "; ".join(notes), ok, [])


def _close(value, target):
    try:
        return abs(Decimal(str(value)) - Decimal(str(target))) <= Decimal("0.01")
    except (InvalidOperation, TypeError):
        return False


async def blind_analysis_case(case, out, repos, limits=None):
    demo = Demo(out, repos, limits)
    demo.path = refunds_dataset(out, "v1")
    main = await demo.system.tasks.create(
        TaskRequest(request_key=BLIND_QUESTION, goal=BLIND_QUESTION, capability_ref="data_analysis@2",
                    acceptance=ANALYSIS_ACCEPTANCE, limits=demo.limits), Actor(scope_id="s1", actor_id="u1"),
        TaskOrigin(agent_role="main", agent_profile_ref="main@1", run_lane="foreground", trigger_type="user"))
    main = await demo.run(lanes=(RunLane.FOREGROUND,))
    await demo.record_round("main", main)
    if main is None or str(main.status) != "succeeded":
        return await demo.write(case, "Main answers the April refund question and leaves an ANALYSIS baseline", False,
                                ["the real model did not produce a verified answer, so no baseline exists"])
    baseline, = await repos.memories.current("s1", now=demo.clock(), kinds=["analysis"])
    demo.baseline = baseline
    body = json.loads((await demo.system.memory.read("s1", "u1", baseline.id))[1])
    _dump(out / "baseline.json", body)
    watch = watch_for(body, BLIND_REFUND_OLD_TOTAL, tolerance=Decimal("0.01"))
    if watch is None:
        return await demo.write(case, f"the baseline holds {BLIND_REFUND_OLD_TOTAL}", False,
                                ["no baseline query column carries that value; the demo will not guess a column name",
                                 f"the baseline has {len(body.get('queries', []))} queries, see baseline.json"])
    demo.sub = await demo.system.proactive.create_subscription(Subscription(
        scope_id="s1", owner_id="u1", goal="四月退款金额变化超过 5% 时告诉我",
        subject_ref=str(demo.path), resources=[str(demo.path)], capability_ref="analysis_watch@1",
        event_filter={"kind": "source_changed"}, focus=["退款金额"],
        baseline_ref=f"memory:{baseline.id}@{baseline.version}", watch=watch,
        created_at=demo.clock(), updated_at=demo.clock()))
    data = refunds_dataset(out, "v2")
    sha = file_digest(data)
    await demo.system.proactive.on_event(Event(
        scope_id="s1", type=EventType.EXTERNAL, source="data_watch", source_event_id=f"{data}@{sha}",
        subject_ref=str(data), occurred_at=demo.clock(), received_at=demo.clock(),
        payload={"kind": "source_changed", "path": str(data), "sha256": sha,
                 "size_bytes": data.stat().st_size}))
    task = await demo.run()
    observation = await demo.observation(task) if task is not None else None
    extra = {"threshold": (observation or {}).get("recompute", {}).get("threshold"),
             "baseline_ref": f"memory:{baseline.id}@{baseline.version}"}
    await demo.record_round("watch", task, extra=extra)
    decision = demo.rounds[-1].get("decision") or {}
    text = body_of(decision)
    threshold = demo.rounds[-1].get("threshold") or {}
    ok = (demo.rounds[-1]["status"] == "succeeded" and decision.get("decision") == "propose_notify"
          and demo.rounds[-1]["inbox"] == 1
          and reports_amounts(text, BLIND_REFUND_OLD_TOTAL, BLIND_REFUND_NEW_TOTAL)
          and attribution_ok(text, records=("RF-1001",))
          and (demo.rounds[-1].get("verification") or {}).get("status") == "passed"
          and _close(threshold.get("old"), BLIND_REFUND_OLD_TOTAL)
          and _close(threshold.get("new"), BLIND_REFUND_NEW_TOTAL))
    # The judgement is fixed here on purpose: naming RF-1001, a revision, or an open
    # cause all pass; merely staying silent about new records does not.
    expected = ("propose_notify; body reports 10892.80 -> 12012.30 and names RF-1001, calls the "
                "change a revision or leaves the cause open; replay passes")
    return await demo.write(case, expected, ok, [])


# Only a written Main baseline missing the deduplicated value gets this exemption.
KNOWN_ISSUES = {"D2": "the March revenue baseline did not contain the deduplicated value"}

CASES = {"M1": calendar_case, "M2": calendar_case, "M3": calendar_case, "M4": calendar_case,
         "D2": analysis_case, "D3": analysis_case,
         "B1": blind_calendar_case, "B2": blind_calendar_case, "B3": blind_analysis_case}


async def run(case, out, limits=None):
    out.mkdir(parents=True, exist_ok=True)
    repos = InMemoryRepositories()
    try:
        return await CASES[case](case, out, repos, limits)
    finally:
        system_close = getattr(repos, "close", None)
        if system_close is not None:
            await system_close()


def main(argv):
    parser = argparse.ArgumentParser(description="C6 real-model sample")
    parser.add_argument("--case", choices=sorted(CASES), required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--max-model-calls", type=int, default=Limits().max_model_calls)
    parser.add_argument("--max-total-tokens", type=int, default=Limits().max_total_tokens)
    parser.add_argument("--strict", action="store_true", help="Fail even for a known issue")
    args = parser.parse_args(argv)
    limits = Limits(max_model_calls=args.max_model_calls, max_total_tokens=args.max_total_tokens)
    result = asyncio.run(run(args.case, args.out, limits))
    print(json.dumps({"case": args.case, "out": str(args.out), "matched": result.matched,
                      "known_issue": bool(result.known_issue)}, ensure_ascii=False))
    return 0 if result.matched or (result.known_issue and not args.strict) else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
