"""C7 habit detection over ANALYSIS baselines: fingerprint and the seven rules."""
from __future__ import annotations

import hashlib
import logging
import re
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta

from pydantic import BaseModel, Field

from ..contracts import (Actor, HarnessError, MemoryKind, MemoryStatus, NotFound, SubscriptionStatus,
                         canonical_json, utcnow)
from ..storage.runtime_controls import GLOBAL, pause_keys
from .analysis_types import BaselineBody, BaselineQuery, WatchCandidate, watch_candidates
from .memory import ALL_RECORDS, MemoryService

log = logging.getLogger(__name__)
WINDOW, COOLDOWN, DEFAULT_CHANGE = timedelta(days=14), timedelta(days=30), 0.05
_COMMENT = re.compile(r"--[^\n]*|/\*.*?\*/", re.S)
_NUMBER = re.compile(r"\b\d+(?:\.\d+)?\b")
_SPACES = re.compile(r"\s*([(),;=<>!+*/%-])\s*")


def _plain(text: str) -> str:
    return _SPACES.sub(r"\1", " ".join(_NUMBER.sub("?", text.lower()).split()))


def canonical_sql(sql: str) -> str:
    """Drop literals/comments/case; keep table and column names (even quoted)."""
    sql, parts, buf, i = _COMMENT.sub(" ", sql), [], [], 0
    while i < len(sql):
        char = sql[i]
        if char in "'\"":
            parts.append(_plain("".join(buf)))
            buf, j = [], i + 1
            while j < len(sql):
                if sql[j] == char:
                    if j + 1 < len(sql) and sql[j + 1] == char:
                        j += 2
                        continue
                    j += 1
                    break
                j += 1
            parts.append("?" if char == "'" else sql[i:j])
            i = j
        else:
            buf.append(char)
            i += 1
    parts.append(_plain("".join(buf)))
    return " ".join(" ".join(parts).split())


def query_fingerprint(sources: list[str], queries: list[str]) -> str:
    payload = {"paths": sorted(set(sources)), "sql": sorted({canonical_sql(q) for q in queries})}
    return hashlib.sha256(canonical_json(payload).encode()).hexdigest()[:16]


class HabitEvidence(BaseModel):
    task_id: str
    created_at: datetime
    question: str = Field(max_length=80)


class Habit(BaseModel):
    scope_id: str
    actor_id: str
    fingerprint: str
    question: str
    evidence: list[HabitEvidence]
    baseline_ref: str
    baseline_memory_id: str
    peak_hour: int = Field(ge=0, le=23)
    interval_days: float
    watch: dict | None = None
    watch_candidates: list[WatchCandidate] = Field(default_factory=list)


@dataclass(frozen=True)
class HabitBaseline:
    memory_id: str
    version: int
    task_id: str
    conversation_id: str | None
    created_at: datetime
    question: str
    sources: list[str]
    queries: list[BaselineQuery]
    actor_id: str


def unique_watch(candidates: list[WatchCandidate]) -> dict | None:
    pairs = [(candidate.query_index, column) for candidate in candidates for column in candidate.numeric_columns]
    if len(pairs) != 1:
        return None
    index, column = pairs[0]
    return {"query_index": index, "column": column, "min_relative_change": DEFAULT_CHANGE}


def detect_habits(baselines, subscriptions, rejected, now: datetime, scope: str) -> list[Habit]:
    covered = {sub.baseline_ref.removeprefix("memory:").partition("@")[0] for sub in subscriptions
               if sub.scope_id == scope and sub.status is SubscriptionStatus.ACTIVE
               and (sub.expires_at is None or sub.expires_at > now)
               and sub.capability_ref == "analysis_watch@1" and sub.baseline_ref}
    rejected_at: dict[tuple[str, str], datetime] = {}
    for record in rejected:
        actor_id, _, fingerprint = record.source_ref.removeprefix("habit:").partition(":")
        if record.source_ref.startswith("habit:") and fingerprint and record.ended_at:
            rejected_at[(actor_id, fingerprint)] = record.ended_at
    # A scope can be shared: one person's questions never count as another's habit.
    groups: dict[tuple[str, str], list[HabitBaseline]] = defaultdict(list)
    for baseline in baselines:
        if now - WINDOW <= baseline.created_at <= now:
            groups[(baseline.actor_id, query_fingerprint(
                baseline.sources, [q.sql for q in baseline.queries]))].append(baseline)
    habits = []
    for (actor_id, fingerprint), items in groups.items():
        items.sort(key=lambda b: b.created_at)
        latest, first = items[-1], items[0]
        if (len(items) < 3 or len({b.created_at.date() for b in items}) < 3
                or latest.created_at - first.created_at < timedelta(days=5)
                or any(b.memory_id in covered for b in items)
                or ((actor_id, fingerprint) in rejected_at
                    and now - rejected_at[(actor_id, fingerprint)] < COOLDOWN)):
            continue
        hours = Counter(b.created_at.hour for b in items)
        candidates = watch_candidates(latest.queries)
        habits.append(Habit(
            scope_id=scope, actor_id=actor_id, fingerprint=fingerprint,
            question=latest.question,
            evidence=[HabitEvidence(task_id=b.task_id, created_at=b.created_at, question=b.question[:80])
                      for b in items],
            baseline_ref=f"memory:{latest.memory_id}@{latest.version}",
            baseline_memory_id=latest.memory_id,
            peak_hour=max(sorted(hours), key=lambda hour: hours[hour]),
            interval_days=round((latest.created_at - first.created_at).total_seconds() / 86400
                                / (len(items) - 1), 1),
            watch=unique_watch(candidates), watch_candidates=candidates))
    habits.sort(key=lambda h: (-len(h.evidence), -h.evidence[-1].created_at.timestamp()))
    return habits


def card_text(habit: Habit) -> str:
    dates = "、".join(e.created_at.strftime("%m-%d") for e in habit.evidence)
    first = (f"你最近 14 天问了 {len(habit.evidence)} 次「{habit.question[:40]}」"
             f"（{dates}，大多在 {habit.peak_hour}:00 前后）。")
    if habit.watch is None:
        if not any(query.monitorable for query in habit.watch_candidates):
            return first + "\n这个分析的查询当前不可直接监控。"
        return first + "\n要不要我帮你盯着？可以选一个指标和阈值，数据有变化时提醒你。"
    pct = int(round(habit.watch["min_relative_change"] * 100))
    return (first + f"\n要不要我帮你盯着？数据有变化、而且{habit.watch['column']}变动超过 {pct}% 时，"
            "在待看区提醒你；没有变化就不打扰。")


def candidate_summary(habit: Habit) -> str:
    return f"似乎每 {max(1, round(habit.interval_days))} 天关注一次：{habit.question[:40]}"


class HabitDetector:
    """Loads baselines per scope, applies the rate limits and writes candidates."""

    def __init__(self, repos, memory: MemoryService, suggestions, config, *, scopes=None, clock=utcnow):
        self.repos, self.memory, self.suggestions, self.config = repos, memory, suggestions, config
        self._scopes, self.clock, self._day = scopes or (lambda: ()), clock, None

    async def maybe_run(self, now: datetime | None = None) -> list:
        now = now or self.clock()
        if not self.config.habit_suggestions:
            return []
        if GLOBAL in await self.repos.events.pauses():
            return []
        pilot = self.config.pilot_clock
        pilot_now = pilot.read() if pilot else None
        created = []
        if self._day != now.date():
            self._day = now.date()
            # Expiry still runs on a day that already produced a suggestion.
            await self.suggestions.expire_stale(now, pilot_now=pilot_now)
            created.extend(await self._regular_scan(now))
        if pilot_now is not None:
            # A tick can precede the worker's baseline commit on the same simulated day.
            made = await self._scan_scope(pilot.scope_id, pilot_now, pilot_only=True)
            if made is not None:
                created.append(made)
        return created

    def _includes(self, scope, actor_id, pilot_only):
        pilot = self.config.pilot_clock
        return bool(pilot and pilot.matches(scope, actor_id)) == pilot_only

    async def _regular_scan(self, now):
        if self.config.pilot_clock:
            latest = max((row.created_at for row in await self.repos.suggestions.list_all()
                          if self._includes(row.scope_id, row.actor_id, False)), default=None)
        else:
            latest = await self.repos.suggestions.latest_created_at()
        if latest is not None and latest.date() == now.date():
            return []
        scopes = set(self._scopes()) | {sub.scope_id for sub in await self.repos.subscriptions.list_all()}
        created = []
        for scope in sorted(scopes):
            made = await self._scan_scope(scope, now)
            if made is not None:
                created.append(made)
        return created

    async def _scan_scope(self, scope, now, *, pilot_only=False):
        try:
            if not await self._too_soon(scope, now, pilot_only=pilot_only):
                habits = await self._candidates(scope, now, pilot_only=pilot_only)
                if habits:
                    return await self._suggest(habits[0], now)
        except (HarnessError, ValueError) as exc:
            log.warning("habit detection for scope %s skipped: %s", scope, exc)
        return None

    async def _candidates(self, scope: str, now: datetime, *, pilot_only=False) -> list[Habit]:
        pauses = await self.repos.events.pauses()
        if pauses.intersection(pause_keys(scope)):
            return []
        records = await self.memory.memories.list(
            scope, now=now, kinds=[MemoryKind.ANALYSIS], include_ended=True, limit=ALL_RECORDS)
        baselines = []
        for record in records:
            if now - WINDOW <= record.created_at <= now:
                _, text = await self.memory.read(scope, "harness", record.id)
                body = BaselineBody.model_validate_json(text)
                # A mixed analysis may be about the fit, even if just one SQL metric remains.
                if body.science_outputs or not self._includes(scope, body.actor_id, pilot_only):
                    continue
                actor = Actor(scope_id=scope, actor_id=body.actor_id)
                if (pauses.intersection(pause_keys(scope, actor_id=body.actor_id))
                        or not await self.suggestions.baseline_allowed(actor, record)):
                    continue
                try:
                    task = await self.repos.tasks.get(scope, body.task_id)
                except NotFound:
                    task = None
                baselines.append(HabitBaseline(
                    memory_id=record.id, version=record.version, task_id=body.task_id,
                    conversation_id=body.conversation_id or (task.conversation_id if task else None),
                    created_at=task.created_at if task else record.created_at, question=body.question,
                    sources=[source.path for source in body.sources], queries=body.queries,
                    actor_id=body.actor_id))
        rejected = await self.memory.memories.list(scope, now=now, statuses=[MemoryStatus.CANDIDATE],
                                                   include_ended=True, end_reasons=["rejected"],
                                                   limit=ALL_RECORDS)
        habits = detect_habits(baselines, await self.repos.subscriptions.list_for_scope(scope),
                               rejected, now, scope)
        pending = {(s.actor_id, s.fingerprint) for s in
                   await self.repos.suggestions.list(scope, statuses=["pending", "accepting"])}
        return [habit for habit in habits if (habit.actor_id, habit.fingerprint) not in pending]

    async def _too_soon(self, scope: str, now: datetime, *, pilot_only=False) -> bool:
        rows = [row for row in await self.repos.suggestions.list(scope) if self._includes(scope, row.actor_id, pilot_only)]
        dismissed = [row.decided_at for row in rows if row.status == "dismissed"
                     and row.decided_at and now - row.decided_at <= COOLDOWN]
        return (any(now - row.created_at < timedelta(days=7) for row in rows)
                or sum(row.status == "pending" for row in rows) >= 2
                or (len(dismissed) >= 3 and now < max(dismissed) + timedelta(days=14)))

    async def _suggest(self, habit: Habit, now: datetime):
        actor = Actor(scope_id=habit.scope_id, actor_id=habit.actor_id)
        if (await self.repos.events.pauses()).intersection(pause_keys(actor.scope_id, actor_id=actor.actor_id)):
            return None
        record = await self.repos.memories.get(actor.scope_id, habit.baseline_memory_id)
        if not await self.suggestions.baseline_allowed(actor, record):
            return None
        text = card_text(habit)
        candidate = await self.memory.propose(
            habit.scope_id, MemoryKind.PREFERENCE, text, summary=candidate_summary(habit),
            tags=["habit", habit.fingerprint, f"actor:{habit.actor_id}"], actor_id=habit.actor_id,
            source_ref=f"habit:{habit.actor_id}:{habit.fingerprint}")
        return None if candidate is None else await self.suggestions.add(
            habit.scope_id, habit, candidate.id, text, now)


__all__ = ["Habit", "HabitBaseline", "HabitDetector", "HabitEvidence", "canonical_sql",
           "card_text", "candidate_summary", "detect_habits", "query_fingerprint", "unique_watch"]
