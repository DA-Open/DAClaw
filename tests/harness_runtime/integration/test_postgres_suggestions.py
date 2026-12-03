"""PostgreSQL suggestions: datetime columns survive the round trip and one accept wins."""
from __future__ import annotations

import asyncio

import pytest

from harness.contracts import HarnessError, InvalidTransition
from harness.personal.suggestions import Suggestion, subscription_id_for

from ..fakes import T0
from ..scenarios.test_habit_suggestions import OWNER, World, _suggestion, assert_accept_excludes_a_failing_request
from .test_postgres import PgRepositories, pools  # noqa: F401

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


async def test_concurrent_invalid_accept_cannot_release_another_request(pools, pg_dsn, tmp_path, monkeypatch):
    # The checkout that holds the accept lock must leave a pool slot for the write.
    primary = PgRepositories.from_dsn(pg_dsn, pool_size=1, max_overflow=0)
    try:
        world = World(tmp_path, repos=primary)
        peer = World(tmp_path, repos=pools[1])
        await assert_accept_excludes_a_failing_request(world, peer, monkeypatch)
    finally:
        await primary.close()


@pytest.mark.parametrize("stored, interrupted_status", [(False, "pending"), (True, "accepting")])
async def test_interrupted_accept_can_retry_from_another_pool(pools, tmp_path, monkeypatch, stored, interrupted_status):
    world = World(tmp_path, repos=pools[0])
    peer = World(tmp_path, repos=pools[1])
    suggestion = await _suggestion(world)
    peer.clock.now = world.clock()
    controller = world.system.proactive
    create = controller.create_subscription

    async def interrupt(sub):
        if stored:
            await create(sub)
        raise asyncio.CancelledError()

    monkeypatch.setattr(controller, "create_subscription", interrupt)
    with pytest.raises(asyncio.CancelledError):
        await world.system.suggestions.accept("s1", OWNER, suggestion.id)
    assert (await peer.repos.suggestions.get("s1", suggestion.id)).status == interrupted_status

    accepted = await peer.system.suggestions.accept("s1", OWNER, suggestion.id)
    assert accepted.id == subscription_id_for(suggestion.id)
    assert (await peer.repos.suggestions.get("s1", suggestion.id)).status == "accepted"
    assert len(await peer.repos.subscriptions.list_for_scope("s1")) == 1


async def test_one_pending_suggestion_per_person_and_fingerprint(pools):
    await pools[0].suggestions.add(make_suggestion(actor_id="u1"))
    with pytest.raises(HarnessError):
        await pools[1].suggestions.add(make_suggestion(actor_id="u1"))
    other = await pools[2].suggestions.add(make_suggestion(actor_id="u2"))
    assert other.actor_id == "u2"
