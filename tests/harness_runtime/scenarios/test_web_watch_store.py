"""Website watch rule ownership, durable revision/notification pairs and stale-check cancellation."""
import asyncio
from datetime import timedelta

import pytest

from harness.contracts import Actor, NotFound
from harness.personal.web_page import PageSnapshot
from harness.storage.web_watches import WebWatches, LEASE
from ..unit.test_repositories import ACTOR, T0, repos
from harness.runtime.models import ScriptedModelAdapter
from .test_dialogue import clients
from .test_w6_s4b_memory import setup


pytestmark = pytest.mark.asyncio
OTHER = Actor(scope_id=ACTOR.scope_id, actor_id="another-member")
PAGE = "https://example.org/announcements"


async def test_web_changes_are_atomic_and_follow_new_revisions(repos):
    store = WebWatches(repos.dialogue)
    rule = await store.create(ACTOR, "公告", PAGE, 15, T0)
    assert not await store.list(OTHER)
    with pytest.raises(NotFound):
        await store.edit(OTHER, rule["id"], {"name": "private"}, T0)
    assert await store.history(OTHER) == []
    for n, content in enumerate(["A", "B", "B", "A"]):
        now = T0 + timedelta(minutes=15 * n)
        concurrent = await asyncio.gather(store.claim_due(now), store.claim_due(now))
        claim, = [claim for batch in concurrent for claim in batch]
        assert await store.complete(claim, now, snapshot=PageSnapshot("公告", content, content))
        assert not await store.complete(claim, now, snapshot=PageSnapshot("过期请求", "stale", "stale"))
    # New storage client, same durable data. Equal content digest may recur in a later change.
    reopened = WebWatches(repos.dialogue)
    changes = await reopened.history(ACTOR)
    assert len(changes) == 2 and changes[0]["id"] != changes[1]["id"]
    assert changes[0]["summary"] == "原文：B\n更新：A"
    with pytest.raises(NotFound):
        await reopened.get_change(OTHER, changes[0]["id"])
    now += timedelta(seconds=1)
    outbox = await reopened.claim_changes(now)
    assert len(outbox) == 2 and not await store.claim_changes(now)
    claim = outbox[0]
    assert await store.bind_route(claim, "original-route", now)
    assert not await store.bind_route(claim, "other-route", now)
    later = now + LEASE + timedelta(seconds=1)
    fresh, = [c for c in await store.claim_changes(later) if c["id"] == claim["id"]]
    assert fresh["first_attempt_at"] == now and fresh["route_key"] == "original-route"
    assert not await store.finish_change(claim, later, "sent")
    assert await store.finish_change(fresh, later, "sent", receipt="receipt")
    assert (await reopened.get_change(ACTOR, claim["id"]))["delivery_status"] == "sent"


async def test_web_pause_delete_and_transient_failures(repos):
    store = WebWatches(repos.dialogue)
    rule = await store.create(ACTOR, "News", PAGE, 15, T0)
    now = T0
    first, = await store.claim_due(now)
    assert await store.complete(first, now, snapshot=PageSnapshot("", "old", "1"))
    now += timedelta(minutes=15)
    failed, = await store.claim_due(now)
    assert await store.complete(failed, now, error="暂时无法访问网页")
    now += timedelta(minutes=15)
    changed, = await store.claim_due(now)
    assert await store.complete(changed, now, snapshot=PageSnapshot("", "new", "2"))
    sent, = await store.claim_changes(now)
    assert await store.change_active(sent, now=now)
    now += timedelta(minutes=15)
    stale, = await store.claim_due(now)
    await store.edit(ACTOR, rule["id"], {"paused": True}, now)
    assert not await store.complete(stale, now, snapshot=PageSnapshot("", "stale", "3"))
    assert not await store.bind_route(sent, "disabled", now)
    assert (await store.history(ACTOR))[0]["delivery_status"] == "skipped"
    assert not await store.claim_due(now + timedelta(days=1))
    await store.edit(ACTOR, rule["id"], {"paused": False}, now)
    resumed, = await store.claim_due(now)
    await store.complete(resumed, now, snapshot=PageSnapshot("", "during pause", "4"))
    assert len(await store.history(ACTOR)) == 1
    now += timedelta(minutes=15)
    doomed, = await store.claim_due(now)
    await store.delete(ACTOR, rule["id"])
    assert not await store.complete(doomed, now, snapshot=PageSnapshot("", "late", "5"))
    assert not await store.list(ACTOR) and not await store.history(ACTOR)


async def test_web_watch_http_lifecycle_uses_current_actor(repos, tmp_path):
    system = setup(tmp_path, repos, ScriptedModelAdapter())
    path = "/me/web-watches"
    async with system.lifespan(), clients(system) as (api, other, _):
        request = {"name": "发布公告", "url": PAGE, "interval_minutes": 60}
        reply = await api.post(path, json=request)
        assert reply.status_code == 200, reply.text
        item = reply.json()
        assert item["last_status"] == "pending" and item["latest_change"] is None
        target = path + "/" + item["id"]
        assert (await other.get(path)).json()["items"] == []
        assert (await other.delete(target)).status_code == 404
        assert (await api.post(path, json=request | {"url": "https://127.0.0.1/x"})).status_code == 400
        assert (await api.patch(target, json={"paused": True})).json()["next_check_at"] is None
        resumed = (await api.patch(target, json={"paused": False, "interval_minutes": 15})).json()
        assert resumed["next_check_at"] and resumed["interval_minutes"] == 15
        assert (await api.get(path + "/history", params={"watch_id": item["id"]})).json()["items"] == []
        assert (await api.delete(target)).json()["deleted"]
