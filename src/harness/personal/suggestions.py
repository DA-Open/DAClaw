"""C7 suggestion cards and the trusted accept/dismiss flow."""
from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

from pydantic import BaseModel, Field

from ..config import PilotClock
from ..contracts import (Actor, HarnessError, InvalidTransition, MemoryKind, NotFound, Subscription, new_id,
                         utcnow)
from ..storage.memory_store import is_current
from ..storage.runtime_controls import pause_keys
from .analysis_types import watch_candidates
from .habits import Habit, unique_watch
from .memory import MemoryRevision, MemoryService

log = logging.getLogger(__name__)
# ``accepting`` is the short window between claiming a suggestion and creating
# its subscription; a retry resumes from it instead of failing.
SuggestionStatus = Literal["pending", "accepting", "accepted", "dismissed", "expired"]
OPEN_STATUSES = ("pending", "accepting")


def subscription_id_for(suggestion_id: str) -> str:
    """One suggestion can create at most one subscription, whatever happens in between."""
    return f"sub_sug_{suggestion_id.removeprefix('sug_')}"


class Suggestion(BaseModel):
    id: str = Field(default_factory=lambda: new_id("sug"))
    scope_id: str
    actor_id: str
    memory_id: str
    fingerprint: str
    status: SuggestionStatus = "pending"
    body: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime = Field(default_factory=utcnow)
    decided_at: datetime | None = None


class SuggestionService:
    def __init__(self, repos, memory: MemoryService, *, controller: Callable[[], Any],
                 clock: Callable[[], datetime] = utcnow, pilot_clock: PilotClock | None = None):
        self.repos, self.memory, self._controller, self.clock = repos, memory, controller, clock
        self._pilot_clock = pilot_clock
        self.delivery = None

    async def baseline_allowed(self, actor, record):
        from ..delivery.service import source_task_id

        if record.kind != MemoryKind.ANALYSIS or not record.source_ref.startswith("task:"):
            return False
        try:
            task = await self.repos.tasks.get(actor.scope_id, source_task_id(record.source_ref))
        except NotFound:
            return False
        return task.actor_id == actor.actor_id and (
            self.delivery is None or await self.delivery.memory_permitted(record, actor=actor))

    async def visible(self, row, actor, *, pauses=None):
        if actor.scope_id != row.scope_id or actor.actor_id != row.actor_id:
            return False
        if pauses is None:
            pauses = await self.repos.events.pauses()
        if pauses.intersection(pause_keys(row.scope_id, actor_id=row.actor_id)):
            return False
        ref = (row.body.get("draft") or {}).get("baseline_ref")
        if not isinstance(ref, str) or not ref.startswith("memory:"):
            return False
        key, _, version = ref.removeprefix("memory:").partition("@")
        try:
            record = await self.repos.memories.get(row.scope_id, key)
        except NotFound:
            return False
        if (str(record.version) != version or not is_current(record, self.clock())
                or not await self.baseline_allowed(actor, record)):
            return False
        for evidence in row.body.get("evidence", []):
            evidence_task = evidence.get("task_id")
            if evidence_task and self.delivery is not None:
                try:
                    task = await self.repos.tasks.get(actor.scope_id, evidence_task)
                except NotFound:
                    return False
                if task.actor_id != actor.actor_id or not await self.delivery.task_permitted(task):
                    return False
        return True

    @property
    def controller(self):
        return self._controller()

    async def add(self, scope_id: str, habit: Habit, memory_id: str, text: str,
                  now: datetime | None = None) -> Suggestion:
        return await self.repos.suggestions.add(Suggestion(
            scope_id=scope_id, actor_id=habit.actor_id, memory_id=memory_id,
            fingerprint=habit.fingerprint, created_at=now or self.clock(),
            body={"text": text,
                  "evidence": [e.model_dump(mode="json") for e in habit.evidence],
                  "draft": {"baseline_ref": habit.baseline_ref, "watch": habit.watch,
                            "schedule": None, "goal": f"留意「{habit.question[:60]}」的变化"},
                  "peak_hour": habit.peak_hour, "interval_days": habit.interval_days}))

    async def accept(self, scope_id: str, actor: Actor, suggestion_id: str,
                     overrides: dict[str, Any] | None = None) -> Subscription:
        await self._open(scope_id, suggestion_id, actor)
        async with self.repos.suggestions.accept_lock(suggestion_id):
            return await self._accept(scope_id, actor, suggestion_id, overrides)

    async def _accept(self, scope_id: str, actor: Actor, suggestion_id: str,
                      overrides: dict[str, Any] | None) -> Subscription:
        suggestion = await self._open(scope_id, suggestion_id, actor)
        overrides = overrides or {}
        draft = suggestion.body["draft"]
        baseline = await self.controller.analysis_baseline(scope_id, draft["baseline_ref"])
        watch = overrides.get("watch")
        if watch is None:
            watch = unique_watch(watch_candidates(baseline.queries))
            if watch is None:
                raise ValueError("select a monitorable metric and specify watch to accept this suggestion")
        schedule = overrides.get("schedule") if overrides.get("schedule") is not None else draft.get("schedule")
        now = self.clock()
        subscription = Subscription(
            id=subscription_id_for(suggestion.id),
            scope_id=scope_id, owner_id=actor.actor_id, goal=draft["goal"],
            subject_ref=baseline.sources[0].path, resources=[s.path for s in baseline.sources],
            event_filter={"kind": "source_changed"}, schedule=schedule,
            capability_ref="analysis_watch@1", baseline_ref=draft["baseline_ref"], watch=watch,
            expires_at=overrides.get("expires_at"), created_at=now, updated_at=now)
        if suggestion.status == "pending":
            # The first state change decides who may touch the candidate memory:
            # a concurrent dismiss or expiry loses here and never rejects it.
            suggestion = await self.repos.suggestions.claim(scope_id, suggestion.id, now)
        # ``accepting``: an earlier attempt may have been interrupted after the
        # subscription was stored, so look for it before creating another.
        try:
            if not await self.visible(suggestion, actor):
                raise NotFound("suggestion is unavailable")
            created = await self._subscription_for(subscription)
        except BaseException:
            # Includes CancelledError. Only an accept that stored nothing goes
            # back to pending; one interrupted after the subscription was stored
            # stays ``accepting`` and a retry resumes it.
            if not await self._stored(subscription):
                await self.repos.suggestions.release(scope_id, suggestion.id)
            raise
        await self.repos.suggestions.commit(scope_id, suggestion.id, self.clock())
        try:
            confirmed = await self.memory.confirm(scope_id, actor.actor_id, suggestion.memory_id)
            if created.expires_at is not None:
                record, body = await self.memory.read(scope_id, actor.actor_id, confirmed.id)
                await self.memory.revise(scope_id, actor.actor_id, confirmed.id, MemoryRevision(
                    text=body, summary=record.summary, tags=record.tags,
                    expires_at=created.expires_at))
        except (HarnessError, ValueError) as exc:
            log.warning("suggestion %s: subscription kept, candidate not confirmed: %s", suggestion.id, exc)
        return created

    async def _stored(self, subscription: Subscription) -> Subscription | None:
        try:
            return await self.repos.subscriptions.get(subscription.scope_id, subscription.id)
        except NotFound:
            return None

    async def _subscription_for(self, subscription: Subscription) -> Subscription:
        # ``accepting`` may be an earlier attempt that was interrupted after the
        # subscription was stored, so look for it before creating another.
        stored = await self._stored(subscription)
        if stored is not None:
            return stored
        try:
            return await self.controller.create_subscription(subscription)
        except Exception:
            # The write may have committed before it reported an error.
            stored = await self._stored(subscription)
            if stored is not None:
                return stored
            raise

    @staticmethod
    def this_week_expiry(now):
        # The coming Sunday in UTC, including the current day on Sundays.
        now = now.astimezone(UTC)
        return (now + timedelta(days=6 - now.weekday())).replace(hour=23, minute=59, second=59, microsecond=0)

    async def only_this_week(self, scope_id: str, actor: Actor, suggestion_id: str,
                             overrides: dict[str, Any] | None = None) -> Subscription:
        now = self.clock()
        sunday = self.this_week_expiry(now)
        if sunday <= now:
            raise ValueError("已到本周截止时刻，请稍后重试或改为长期接受。")
        return await self.accept(scope_id, actor, suggestion_id, {**(overrides or {}), "expires_at": sunday})

    async def dismiss(self, scope_id: str, actor: Actor, suggestion_id: str) -> Suggestion:
        suggestion = await self._owned(scope_id, suggestion_id, actor)
        if not await self.visible(suggestion, actor):
            raise NotFound("suggestion is unavailable")
        # Dismissed first: an accept that claimed the suggestion wins the race
        # and keeps its candidate memory confirmed.
        pilot = self._pilot_clock
        now = pilot.read() if pilot and pilot.matches(scope_id, actor.actor_id) else self.clock()
        suggestion = await self.repos.suggestions.decide(scope_id, suggestion.id, "dismissed", now)
        try:
            await self.memory.reject(scope_id, actor.actor_id, suggestion.memory_id, ended_at=now)
        except (HarnessError, ValueError) as exc:
            log.warning("suggestion %s: candidate not rejected: %s", suggestion.id, exc)
        return suggestion

    async def expire_stale(self, now: datetime, *, pilot_now: datetime | None = None) -> list[Suggestion]:
        expired = []
        pilot = self._pilot_clock
        for suggestion in await self.repos.suggestions.list_all(statuses=["pending"]):
            at = pilot_now if pilot and pilot_now and pilot.matches(suggestion.scope_id, suggestion.actor_id) else now
            if at - suggestion.created_at <= timedelta(days=14):
                continue
            try:
                expired.append(await self.repos.suggestions.decide(
                    suggestion.scope_id, suggestion.id, "expired", at))
            except InvalidTransition:
                continue
            try:
                await self.memory.reject(suggestion.scope_id, "harness", suggestion.memory_id, ended_at=at)
            except (HarnessError, ValueError) as exc:
                log.warning("suggestion %s: candidate not rejected: %s", suggestion.id, exc)
        return expired

    async def accessible(self, scope_id: str, suggestion_id: str, *, actor_id: str | None = None) -> bool:
        try:
            suggestion = await self.repos.suggestions.get(scope_id, suggestion_id)
        except NotFound:
            return False
        actor = Actor(scope_id=scope_id, actor_id=actor_id if actor_id is not None else suggestion.actor_id)
        return suggestion.status in OPEN_STATUSES and await self.visible(suggestion, actor)

    async def pending(self, scope_id: str, actor: Actor | None = None) -> list[Suggestion]:
        rows = await self.repos.suggestions.list(scope_id, statuses=list(OPEN_STATUSES))
        pauses = await self.repos.events.pauses()
        return [row for row in rows if await self.visible(
            row, actor or Actor(scope_id=scope_id, actor_id=row.actor_id), pauses=pauses)]

    async def read(self, scope_id: str, suggestion_id: str, *, explicit: bool = False,
                   actor: Actor | None = None) -> dict[str, Any]:
        suggestion = await self._open(scope_id, suggestion_id, actor)
        return {"notice": "requested" if explicit else "read",
                "text": suggestion.body.get("text"), "evidence": suggestion.body.get("evidence"),
                **await self.watch_options(suggestion)}

    async def watch_options(self, suggestion: Suggestion) -> dict:
        draft = suggestion.body.get("draft", {})
        candidates = []
        if draft:
            try:
                baseline = await self.controller.analysis_baseline(suggestion.scope_id, draft["baseline_ref"])
            except (NotFound, ValueError):
                # A missing or ended baseline is no longer a monitoring option, even for an old card.
                pass
            else:
                candidates = watch_candidates(baseline.queries)
            draft = {**draft, "watch": unique_watch(candidates)}
        return {"draft": draft, "watch_candidates": [candidate.model_dump() for candidate in candidates]}

    async def mention(self, scope_id: str, suggestion_id: str, *,
                      actor: Actor | None = None) -> dict[str, Any]:
        suggestion = await self._open(scope_id, suggestion_id, actor)
        return {"notice": await self.repos.suggestions.mention(scope_id, suggestion.id, self.clock())}

    async def _open(self, scope_id: str, suggestion_id: str, actor: Actor | None) -> Suggestion:
        suggestion = await self._owned(scope_id, suggestion_id, actor)
        if suggestion.status not in OPEN_STATUSES:
            raise InvalidTransition(f"suggestion {suggestion_id} is already {suggestion.status}")
        if not await self.visible(suggestion, actor or Actor(scope_id=scope_id, actor_id=suggestion.actor_id)):
            raise NotFound("suggestion is unavailable")
        return suggestion

    async def _owned(self, scope_id: str, suggestion_id: str, actor: Actor | None) -> Suggestion:
        suggestion = await self.repos.suggestions.get(scope_id, suggestion_id)
        # A suggestion repeats one person's question, so only that person may
        # read the card or decide on it, even when a scope is shared.
        if actor is not None and suggestion.actor_id != actor.actor_id:
            raise PermissionError(f"suggestion {suggestion_id} belongs to another user")
        return suggestion


__all__ = ["Suggestion", "SuggestionService", "SuggestionStatus"]
