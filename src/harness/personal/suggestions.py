"""C7 suggestion cards and the trusted accept/dismiss flow."""
from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any, Literal

from pydantic import BaseModel, Field

from ..contracts import (Actor, HarnessError, InvalidTransition, NotFound, Subscription, new_id,
                         utcnow)
from .analysis_types import BaselineBody
from .habits import Habit
from .memory import MemoryRevision, MemoryService

log = logging.getLogger(__name__)
SuggestionStatus = Literal["pending", "accepted", "dismissed", "expired"]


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
                 clock: Callable[[], datetime] = utcnow):
        self.repos, self.memory, self._controller, self.clock = repos, memory, controller, clock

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
        suggestion = await self._pending(scope_id, suggestion_id, actor)
        overrides = overrides or {}
        draft = suggestion.body["draft"]
        memory_id, _, _version = draft["baseline_ref"].removeprefix("memory:").partition("@")
        _, text = await self.memory.read(scope_id, "harness", memory_id)
        baseline = BaselineBody.model_validate_json(text)
        watch = overrides.get("watch") or draft.get("watch")
        if not watch:
            raise ValueError("this suggestion needs a watch column before it can be accepted")
        schedule = overrides.get("schedule") if overrides.get("schedule") is not None else draft.get("schedule")
        subscription = Subscription(
            scope_id=scope_id, owner_id=actor.actor_id, goal=draft["goal"],
            subject_ref=baseline.sources[0].path, resources=[s.path for s in baseline.sources],
            event_filter={"kind": "source_changed"}, schedule=schedule,
            capability_ref="analysis_watch@1", baseline_ref=draft["baseline_ref"], watch=watch,
            expires_at=overrides.get("expires_at"), created_at=self.clock(), updated_at=self.clock())
        # Claim first: two concurrent accepts must not both create a subscription.
        await self.repos.suggestions.claim(scope_id, suggestion.id, self.clock())
        try:
            created = await self.controller.create_subscription(subscription)
        except Exception:
            await self.repos.suggestions.release(scope_id, suggestion.id)
            raise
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

    async def only_this_week(self, scope_id: str, actor: Actor, suggestion_id: str,
                             overrides: dict[str, Any] | None = None) -> Subscription:
        now = self.clock()
        sunday = (now + timedelta(days=6 - now.weekday())).replace(
            hour=23, minute=59, second=59, microsecond=0)
        return await self.accept(scope_id, actor, suggestion_id, {**(overrides or {}), "expires_at": sunday})

    async def dismiss(self, scope_id: str, actor: Actor, suggestion_id: str) -> Suggestion:
        suggestion = await self._pending(scope_id, suggestion_id, actor)
        try:
            await self.memory.reject(scope_id, actor.actor_id, suggestion.memory_id)
        except (HarnessError, ValueError) as exc:
            log.warning("suggestion %s: candidate not rejected: %s", suggestion.id, exc)
        return await self.repos.suggestions.decide(scope_id, suggestion.id, "dismissed", self.clock())

    async def expire_stale(self, now: datetime) -> list[Suggestion]:
        expired = []
        for suggestion in await self.repos.suggestions.list_all(statuses=["pending"]):
            if now - suggestion.created_at <= timedelta(days=14):
                continue
            try:
                await self.memory.reject(suggestion.scope_id, "harness", suggestion.memory_id)
            except (HarnessError, ValueError) as exc:
                log.warning("suggestion %s: candidate not rejected: %s", suggestion.id, exc)
            expired.append(await self.repos.suggestions.decide(
                suggestion.scope_id, suggestion.id, "expired", now))
        return expired

    async def accessible(self, scope_id: str, suggestion_id: str) -> bool:
        try:
            return (await self.repos.suggestions.get(scope_id, suggestion_id)).status == "pending"
        except NotFound:
            return False

    async def pending(self, scope_id: str, actor: Actor | None = None) -> list[Suggestion]:
        rows = await self.repos.suggestions.list(scope_id, statuses=["pending"])
        return [row for row in rows if actor is None or row.actor_id == actor.actor_id]

    async def read(self, scope_id: str, suggestion_id: str, *, explicit: bool = False) -> dict[str, Any]:
        suggestion = await self._pending(scope_id, suggestion_id)
        return {"notice": "requested" if explicit else "read",
                **{key: suggestion.body.get(key) for key in ("text", "evidence", "draft")}}

    async def mention(self, scope_id: str, suggestion_id: str) -> dict[str, Any]:
        suggestion = await self._pending(scope_id, suggestion_id)
        return {"notice": await self.repos.suggestions.mention(scope_id, suggestion.id, self.clock())}

    async def _pending(self, scope_id: str, suggestion_id: str,
                       actor: Actor | None = None) -> Suggestion:
        suggestion = await self.repos.suggestions.get(scope_id, suggestion_id)
        # A suggestion repeats one person's question, so only that person may
        # read the card or decide on it, even when a scope is shared.
        if actor is not None and suggestion.actor_id != actor.actor_id:
            raise PermissionError(f"suggestion {suggestion_id} belongs to another user")
        if suggestion.status != "pending":
            raise InvalidTransition(f"suggestion {suggestion_id} is already {suggestion.status}")
        return suggestion


__all__ = ["Suggestion", "SuggestionService", "SuggestionStatus"]
