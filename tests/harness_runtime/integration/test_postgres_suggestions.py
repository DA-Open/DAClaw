"""PostgreSQL suggestions: datetime columns survive the round trip and one accept wins."""
from __future__ import annotations

import asyncio

import pytest

from harness.contracts import InvalidTransition
from harness.personal.suggestions import Suggestion

from ..fakes import T0
from .test_postgres import pools  # noqa: F401

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


def make_suggestion(**overrides) -> Suggestion:
    data = {"scope_id": "s1", "actor_id": "u1", "memory_id": "mem_1", "fingerprint": "f" * 64,
            "body": {"text": "t", "draft": {}}, "created_at": T0}
    data |= overrides
    return Suggestion(**data)


async def test_suggestion_round_trip_keeps_datetimes(pools):
    store = pools[0]
    suggestion = await store.suggestions.add(make_suggestion())

    stored = await store.suggestions.get("s1", suggestion.id)
    assert stored.created_at == T0 and stored.decided_at is None

    claimed = await store.suggestions.claim("s1", suggestion.id, T0)
    assert claimed.status == "accepted" and claimed.decided_at == T0

    await store.suggestions.release("s1", suggestion.id)
    released = await store.suggestions.get("s1", suggestion.id)
    assert released.status == "pending" and released.decided_at is None


async def test_concurrent_claim_accepts_once(pools):
    suggestion = await pools[0].suggestions.add(make_suggestion())
    results = await asyncio.gather(
        *(store.suggestions.claim("s1", suggestion.id, T0) for store in pools[:4]),
        return_exceptions=True,
    )
    assert sum(isinstance(r, Suggestion) for r in results) == 1
    assert sum(isinstance(r, InvalidTransition) for r in results) == 3
