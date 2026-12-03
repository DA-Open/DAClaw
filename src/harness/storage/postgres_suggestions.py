"""PostgreSQL suggestions; the partial unique index keeps one pending row."""
from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime

from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.engine import Connection
from sqlalchemy.exc import IntegrityError

from ..contracts import HarnessError, InvalidTransition, NotFound
from ..personal.suggestions import Suggestion
from . import schema as s


def _row(row) -> Suggestion:
    return Suggestion.model_validate(dict(row))


class PgSuggestionRepository:
    def __init__(self, db) -> None:
        self._db = db

    async def add(self, suggestion: Suggestion) -> Suggestion:
        # Time columns stay Python datetimes: asyncpg rejects the ISO strings that
        # ``model_dump(mode="json")`` would produce.
        values = suggestion.model_dump(mode="json", exclude={"created_at", "decided_at"})
        values |= {"created_at": suggestion.created_at, "decided_at": suggestion.decided_at}
        try:
            async with self._db.engine.begin() as conn:
                row = (await conn.execute(pg_insert(s.suggestions).values(
                    **values).returning(*s.suggestions.c))).mappings().one()
        except IntegrityError:
            raise HarnessError("a pending suggestion already exists for this fingerprint") from None
        return _row(row)

    async def get(self, scope_id: str, suggestion_id: str) -> Suggestion:
        async with self._db.engine.connect() as conn:
            row = (await conn.execute(select(s.suggestions).where(
                s.suggestions.c.id == suggestion_id,
                s.suggestions.c.scope_id == scope_id))).mappings().first()
        if row is None:
            raise NotFound(f"suggestion {suggestion_id} not found")
        return _row(row)

    def _query(self, scope_id, statuses):
        query = select(s.suggestions)
        if scope_id is not None:
            query = query.where(s.suggestions.c.scope_id == scope_id)
        if statuses is not None:
            query = query.where(s.suggestions.c.status.in_(statuses))
        return query

    async def list(self, scope_id: str, *, statuses=None) -> list[Suggestion]:
        async with self._db.engine.connect() as conn:
            rows = (await conn.execute(self._query(scope_id, statuses).order_by(
                s.suggestions.c.created_at.desc(), s.suggestions.c.id.desc()))).mappings().all()
        return [_row(row) for row in rows]

    async def list_all(self, *, statuses=None) -> list[Suggestion]:
        async with self._db.engine.connect() as conn:
            rows = (await conn.execute(self._query(None, statuses).order_by(
                s.suggestions.c.created_at, s.suggestions.c.id))).mappings().all()
        return [_row(row) for row in rows]

    async def latest_created_at(self) -> datetime | None:
        async with self._db.engine.connect() as conn:
            return (await conn.execute(select(s.suggestions.c.created_at).order_by(
                s.suggestions.c.created_at.desc()).limit(1))).scalar_one_or_none()

    async def decide(self, scope_id: str, suggestion_id: str, status: str, now: datetime) -> Suggestion:
        async with self._db.engine.begin() as conn:
            row = (await conn.execute(update(s.suggestions).where(
                s.suggestions.c.id == suggestion_id, s.suggestions.c.scope_id == scope_id,
                s.suggestions.c.status == "pending",
            ).values(status=status, decided_at=now).returning(*s.suggestions.c))).mappings().first()
            if row is not None:
                return _row(row)
            current = (await conn.execute(select(s.suggestions).where(
                s.suggestions.c.id == suggestion_id,
                s.suggestions.c.scope_id == scope_id))).mappings().first()
        if current is None:
            raise NotFound(f"suggestion {suggestion_id} not found")
        raise InvalidTransition(f"suggestion {suggestion_id} is already {current['status']}")

    async def _transition(self, scope_id, suggestion_id, source: str, target: str,
                          now: datetime | None) -> Suggestion | None:
        """One conditional UPDATE: only the request that moves the row gets to act on it."""
        async with self._db.engine.begin() as conn:
            row = (await conn.execute(update(s.suggestions).where(
                s.suggestions.c.id == suggestion_id, s.suggestions.c.scope_id == scope_id,
                s.suggestions.c.status == source,
            ).values(status=target, decided_at=now).returning(*s.suggestions.c))).mappings().first()
            if row is not None:
                return _row(row)
            current = (await conn.execute(select(s.suggestions).where(
                s.suggestions.c.id == suggestion_id,
                s.suggestions.c.scope_id == scope_id))).mappings().first()
        if current is None:
            raise NotFound(f"suggestion {suggestion_id} not found")
        raise InvalidTransition(f"suggestion {suggestion_id} is already {current['status']}")

    @asynccontextmanager
    async def accept_lock(self, suggestion_id: str) -> AsyncIterator[None]:
        key = func.hashtextextended(f"harness.suggestions:{suggestion_id}", 0)
        async with self._db.engine.connect() as conn:
            # Detaching frees the pool slot for accept's queries and closes the
            # lock-owning session when the context exits, even on cancellation.
            await conn.run_sync(Connection.detach)
            acquired = await conn.scalar(select(func.pg_try_advisory_lock(key)))
            await conn.rollback()  # The session lock spans the separate write transactions.
            if not acquired:
                raise InvalidTransition(f"suggestion {suggestion_id} is already accepting")
            yield

    async def claim(self, scope_id: str, suggestion_id: str, now: datetime) -> Suggestion:
        """pending -> accepting in one statement, so concurrent accepts create one subscription."""
        return await self._transition(scope_id, suggestion_id, "pending", "accepting", now)

    async def commit(self, scope_id: str, suggestion_id: str, now: datetime) -> Suggestion:
        """accepting -> accepted once the subscription exists."""
        return await self._transition(scope_id, suggestion_id, "accepting", "accepted", now)

    async def release(self, scope_id: str, suggestion_id: str) -> None:
        """Undo a claim whose subscription was not stored."""
        async with self._db.engine.begin() as conn:
            await conn.execute(update(s.suggestions).where(
                s.suggestions.c.id == suggestion_id, s.suggestions.c.scope_id == scope_id,
                s.suggestions.c.status == "accepting",
            ).values(status="pending", decided_at=None))

    async def mention(self, scope_id: str, suggestion_id: str, now: datetime) -> str:
        async with self._db.engine.begin() as conn:
            result = await conn.execute(pg_insert(s.delivery_counters).values(
                scope_id=scope_id, dedup_key=f"suggestion:{suggestion_id}",
                body={"suggestion_id": suggestion_id, "reserved_at": now.isoformat()},
            ).on_conflict_do_nothing(index_elements=["scope_id", "dedup_key"]))
        return "reserved" if result.rowcount else "already_reserved"


__all__ = ["PgSuggestionRepository"]
