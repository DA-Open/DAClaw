"""C6 real-model demo: replay one 记忆 §10 sample and keep the whole trajectory.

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
trajectory.jsonl and summary.md. A sample that does not match its expectation
exits non-zero but still writes every file.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path

from harness.app import build_system
from harness.config import HarnessConfig
from harness.contracts import (
    Acceptance,
    Actor,
    Event,
    EventType,
    Limits,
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


class Clock:
    def __init__(self, start=T0):
        self.now = start

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += timedelta(seconds=seconds)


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
        self.task = task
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

    async def write(self, case, expected, ok, notes):
        task = getattr(self, "task", None)
        observation = await self.observation(task) if task is not None else None
        decision = await self.decision(task) if task is not None else None
        verification = await self.verification(task) if task is not None else None
        _dump(self.out / "observation.json", observation)
        _dump(self.out / "decision.json", decision)
        _dump(self.out / "verification.json", verification.model_dump(mode="json") if verification else None)
        _dump(self.out / "inbox.json", await self.inbox())
        self.out.joinpath("trajectory.jsonl").write_text(
            "".join(json.dumps(line, ensure_ascii=False) + "\n" for line in await self.trajectory(task)),
            encoding="utf-8")
        usage = task.usage if task is not None else None
        lines = [
            f"# {case}",
            "",
            f"- model: `{self.model_config.model}` (provider `{self.model_config.resolved().provider}`)",
            f"- expectation: {expected}",
            f"- result: {'PASS' if ok else 'FAIL'}",
            f"- model calls: {usage.model_calls if usage else 0}, tool calls: {usage.tool_calls if usage else 0}",
            f"- tokens: {usage.total_tokens if usage else 0}",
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


def calendar_checks(case, rounds):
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
        ok = (passed and decisions[0].get("decision") == "propose_notify" and len(decisions) == 2
              and decisions[1].get("decision") == "silent")
        return ok, ["round 1 notifies, round 2 after the correction is silent"]
    if case == "M4":
        ok = (passed and len(decisions) == 2 and decisions[0].get("decision") == "silent"
              and decisions[1].get("decision") == "propose_notify")
        return ok, ["silent while the temporary preference holds, notifying after it expires"]
    raise ValueError(case)


# -- the six samples ---------------------------------------------------------------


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

    ok, notes = calendar_checks(case, demo.rounds)
    await demo.write(case, "; ".join(notes), ok, [])
    return ok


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


def watch_for(body, target):
    """The query index and column whose baseline value is ``target``; never guess a name."""
    for index, query in enumerate(body.get("queries", [])):
        if not query.get("values"):
            continue
        for column, value in zip(query["columns"], query["values"][0]):
            try:
                number = Decimal(str(value))
            except (InvalidOperation, ValueError):
                continue
            if number == target:
                return {"query_index": index, "column": column, "min_relative_change": 0.05}
    return None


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
        await demo.write(case, "Main answers once and leaves an ANALYSIS baseline", False,
                         ["the real model did not produce a verified answer, so no baseline exists"])
        return False
    baseline, = await repos.memories.current("s1", now=demo.clock(), kinds=["analysis"])
    demo.baseline = baseline
    body = json.loads((await demo.system.memory.read("s1", "u1", baseline.id))[1])
    _dump(out / "baseline.json", body)
    target = MARCH_REVENUE if case == "D2" else MARCH_ORDERS
    watch = watch_for(body, target)
    if watch is None:
        await demo.write(case, f"the baseline holds {target}", False,
                         ["no baseline query column carries that value; the demo will not guess a column name",
                          f"the baseline has {len(body.get('queries', []))} queries, see baseline.json"])
        return False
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
              and "219912.81" in text and "232944.31" in text
              and ("修订" in text or "补" in text) and "新增订单" not in text
              and (demo.rounds[-1].get("verification") or {}).get("status") == "passed"
              and demo.rounds[-1]["threshold"] is not None
              and demo.rounds[-1]["threshold"]["old"] == 219912.81
              and demo.rounds[-1]["threshold"]["new"] == 232944.31)
        expected = "propose_notify; body cites 219912.81 and 232944.31 as a price revision; replay passes"
    else:
        threshold = demo.rounds[-1].get("threshold") or {}
        ok = (demo.rounds[-1]["status"] == "succeeded" and decision.get("decision") == "silent"
              and demo.rounds[-1]["inbox"] == 0
              and (demo.rounds[-1].get("verification") or {}).get("status") == "passed"
              and threshold.get("old") == 169 and threshold.get("new") == 169)
        expected = "a passing task; silent; 169 -> 169; empty inbox"
    await demo.write(case, expected, ok, [])
    return ok


CASES = {"M1": calendar_case, "M2": calendar_case, "M3": calendar_case, "M4": calendar_case,
         "D2": analysis_case, "D3": analysis_case}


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
    args = parser.parse_args(argv)
    limits = Limits(max_model_calls=args.max_model_calls, max_total_tokens=args.max_total_tokens)
    ok = asyncio.run(run(args.case, args.out, limits))
    print(json.dumps({"case": args.case, "out": str(args.out), "matched": ok}, ensure_ascii=False))
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
