"""PostgreSQL suggestions: datetime columns survive the round trip and one accept wins."""
from __future__ import annotations

import asyncio

import pytest

from harness.contracts import HarnessError, InvalidTransition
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
    assert claimed.status == "accepting" and claimed.decided_at == T0

    await store.suggestions.release("s1", suggestion.id)
    released = await store.suggestions.get("s1", suggestion.id)
    assert released.status == "pending" and released.decided_at is None

    await store.suggestions.claim("s1", suggestion.id, T0)
    committed = await store.suggestions.commit("s1", suggestion.id, T0)
    assert committed.status == "accepted"
    with pytest.raises(InvalidTransition):
        await store.suggestions.decide("s1", suggestion.id, "dismissed", T0)


async def test_concurrent_claim_accepts_once(pools):
    suggestion = await pools[0].suggestions.add(make_suggestion())
    results = await asyncio.gather(
        *(store.suggestions.claim("s1", suggestion.id, T0) for store in pools[:4]),
        return_exceptions=True,
    )
    assert sum(isinstance(r, Suggestion) for r in results) == 1
    assert sum(isinstance(r, InvalidTransition) for r in results) == 3


async def test_one_pending_suggestion_per_person_and_fingerprint(pools):
    await pools[0].suggestions.add(make_suggestion(actor_id="u1"))
    with pytest.raises(HarnessError):
        await pools[1].suggestions.add(make_suggestion(actor_id="u1"))
    other = await pools[2].suggestions.add(make_suggestion(actor_id="u2"))
    assert other.actor_id == "u2"
