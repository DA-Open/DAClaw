"""In-memory suggestions, sharing the store lock with the other repositories."""
from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime

from ..contracts import HarnessError, InvalidTransition, NotFound
from ..personal.suggestions import Suggestion


class InMemorySuggestionRepository:
    def __init__(self, store) -> None:
        self._s = store
        self._accepting_ids: set[str] = set()
        store.suggestions, store.suggestion_mentions = {}, set()

    @staticmethod
    def _copy(suggestion: Suggestion) -> Suggestion:
        return suggestion.model_copy(deep=True)

    async def add(self, suggestion: Suggestion) -> Suggestion:
        async with self._s.lock:
            if any(row.scope_id == suggestion.scope_id and row.actor_id == suggestion.actor_id
                   and row.fingerprint == suggestion.fingerprint and row.status == "pending"
                   for row in self._s.suggestions.values()):
                raise HarnessError("a pending suggestion already exists for this fingerprint")
            self._s.suggestions[suggestion.id] = self._copy(suggestion)
            return self._copy(suggestion)

    async def get(self, scope_id: str, suggestion_id: str) -> Suggestion:
        async with self._s.lock:
            found = self._s.suggestions.get(suggestion_id)
            if found is None or found.scope_id != scope_id:
                raise NotFound(f"suggestion {suggestion_id} not found")
            return self._copy(found)

    def _rows(self, scope_id, statuses):
        return sorted((row for row in self._s.suggestions.values()
                       if (scope_id is None or row.scope_id == scope_id)
                       and (statuses is None or row.status in statuses)),
                      key=lambda r: (r.created_at, r.id))

    async def list(self, scope_id: str, *, statuses=None) -> list[Suggestion]:
        async with self._s.lock:
            return [self._copy(row) for row in reversed(self._rows(scope_id, statuses))]

    async def list_all(self, *, statuses=None) -> list[Suggestion]:
        async with self._s.lock:
            return [self._copy(row) for row in self._rows(None, statuses)]

    async def latest_created_at(self) -> datetime | None:
        async with self._s.lock:
            return max((row.created_at for row in self._s.suggestions.values()), default=None)

    async def decide(self, scope_id: str, suggestion_id: str, status: str, now: datetime) -> Suggestion:
        async with self._s.lock:
            found = self._s.suggestions.get(suggestion_id)
            if found is None or found.scope_id != scope_id:
                raise NotFound(f"suggestion {suggestion_id} not found")
            if found.status != "pending":
                raise InvalidTransition(f"suggestion {suggestion_id} is already {found.status}")
            updated = found.model_copy(update={"status": status, "decided_at": now})
            self._s.suggestions[found.id] = updated
            return self._copy(updated)

    async def _transition(self, scope_id, suggestion_id, source: str, target: str | None,
                          now: datetime | None) -> Suggestion | None:
        async with self._s.lock:
            found = self._s.suggestions.get(suggestion_id)
            if found is None or found.scope_id != scope_id:
                raise NotFound(f"suggestion {suggestion_id} not found")
            if found.status != source:
                raise InvalidTransition(f"suggestion {suggestion_id} is already {found.status}")
            updated = found.model_copy(update={"status": target, "decided_at": now})
            self._s.suggestions[found.id] = updated
            return self._copy(updated)

    @asynccontextmanager
    async def accept_lock(self, suggestion_id: str) -> AsyncIterator[None]:
        # This reservation has no await points and is shared by services using the store.
        if suggestion_id in self._accepting_ids:
            raise InvalidTransition(f"suggestion {suggestion_id} is already accepting")
        self._accepting_ids.add(suggestion_id)
        try:
            yield
        finally:
            self._accepting_ids.remove(suggestion_id)

    async def claim(self, scope_id: str, suggestion_id: str, now: datetime) -> Suggestion:
        """pending -> accepting under the store lock, so one accept wins."""
        return await self._transition(scope_id, suggestion_id, "pending", "accepting", now)

    async def commit(self, scope_id: str, suggestion_id: str, now: datetime) -> Suggestion:
        """accepting -> accepted once the subscription exists."""
        return await self._transition(scope_id, suggestion_id, "accepting", "accepted", now)

    async def release(self, scope_id: str, suggestion_id: str) -> None:
        """Undo a claim whose subscription was not stored."""
        async with self._s.lock:
            found = self._s.suggestions.get(suggestion_id)
            if found is not None and found.scope_id == scope_id and found.status == "accepting":
                self._s.suggestions[found.id] = found.model_copy(
                    update={"status": "pending", "decided_at": None})

    async def mention(self, scope_id: str, suggestion_id: str, now: datetime) -> str:
        async with self._s.lock:
            key = (scope_id, suggestion_id)
            if key in self._s.suggestion_mentions:
                return "already_reserved"
            self._s.suggestion_mentions.add(key)
            return "reserved"


__all__ = ["InMemorySuggestionRepository"]
