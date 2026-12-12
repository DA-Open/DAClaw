"""Exercise the background page watcher without an open browser or external credentials."""
from hashlib import sha256

import pytest

from harness.api.auth import token_digest
from harness.contracts import Actor, ReconcileResult, utcnow
from harness.personal.web_page import PageSnapshot
from scripts.harness.sim_pilot import LoopbackFeishu
from ..fakes import Clock
from .test_w4_http_ops import ACTOR, RECIPIENT, TOKEN, ApiPilot, backend, eventually, response_json  # noqa: F401

pytestmark = pytest.mark.asyncio
BASE = "/me/web-watches"
RULE = {"name": "发布日程", "url": "https://example.org/releases", "interval_minutes": 15}


def configure(pilot):
    pilot.policy["tokens"] = [
        {"sha256": token_digest(TOKEN), **ACTOR, "feishu_recipient": RECIPIENT},
        {"sha256": token_digest("peer"), "scope_id": ACTOR["scope_id"], "actor_id": "peer"},
    ]


def snapshot(body):
    return PageSnapshot("日程", body, sha256(body.encode()).hexdigest())


async def test_page_change_survives_restart_and_reaches_only_its_owner(backend, tmp_path):
    clock = Clock(utcnow())
    with LoopbackFeishu().serve() as peer:
        pilot = ApiPilot(tmp_path, peer, backend, runtime_clock=clock)
        configure(pilot)
        await pilot.reset_database()
        actor = Actor(**ACTOR)
        async with pilot.running(schedule=False) as api:
            await response_json(api.post(BASE, json=RULE))
            async def first_read(url):
                return snapshot("会议在周一举行")
            pilot.system.scheduler.web_watches.reader = first_read
            await pilot.system.scheduler.tick()
            assert not await pilot.system.web_watches.history(actor)

        async with pilot.running() as api:
            async def second_read(url):
                return snapshot("会议在周二举行")
            pilot.system.scheduler.web_watches.reader = second_read
            clock.advance(901)
            # The scheduler updates the durable journal and actually dispatches
            # with no open settings page, conversation or API polling loop.
            await eventually(lambda: pilot.system.web_watches.history(actor),
                             lambda rows: rows and rows[0]["delivery_status"] == "sent")
            assert len(peer.messages) == 1 and peer.messages[0]["receive_id"] == RECIPIENT.partition(":")[2]
            cid = (await response_json(api.get("/conversations/dara")))["id"]
            items = (await response_json(api.get(f"/conversations/{cid}/messages")))["items"]
            reminder, = [r for r in items if r["kind"] == "reminder"]
            assert reminder["notice"]["delivery"]["status"] == "succeeded"
            detail = await response_json(api.get(f"/conversations/{cid}/reminders/{reminder['id']}"))
            assert detail["url"] == RULE["url"] and "周二" in detail["decision"]["summary"]
            rows = (await response_json(api.get("/me/feishu/deliveries")))["items"]
            assert [r["id"] for r in rows] == [reminder["notice"]["id"]]
            headers = {"Authorization": "Bearer peer"}
            peer_cid = (await response_json(api.get("/conversations/dara", headers=headers)))["id"]
            assert not (await response_json(api.get(f"/conversations/{peer_cid}/messages", headers=headers)))["items"]
            clock.advance(901)
            await pilot.system.scheduler.tick()
            assert len(await pilot.system.web_watches.history(actor)) == len(peer.messages) == 1


async def test_web_watch_retry_rechecks_pause_before_send_and_keeps_uuid(backend, tmp_path):
    clock = Clock(utcnow())
    with LoopbackFeishu().serve() as peer:
        pilot = ApiPilot(tmp_path, peer, backend, runtime_clock=clock)
        configure(pilot)
        await pilot.reset_database()
        actor = Actor(**ACTOR)
        async with pilot.running(schedule=False) as api:
            rule = await response_json(api.post(BASE, json=RULE))
            pages = iter(["一", "二"])
            async def reader(url):
                return snapshot(next(pages))
            pilot.system.scheduler.web_watches.reader = reader
            await pilot.system.scheduler.tick()
            ids = []
            async def send(action_id, args, created, *, before_send, reconciling):
                ids.append(action_id)
                if reconciling:
                    await response_json(api.patch(f"{BASE}/{rule['id']}", json={"paused": True}))
                    assert not await before_send()
                    return ReconcileResult(status="unsupported")
                assert await before_send()
                return ReconcileResult(status="unknown")
            pilot.system.dispatcher.connector._send = send
            clock.advance(901)
            await pilot.system.scheduler.tick()
            clock.advance(61)
            await pilot.system.scheduler.tick()
            assert len(ids) == 2 and ids[0] == ids[1]
            assert (await pilot.system.web_watches.history(actor))[0]["delivery_status"] == "unknown"
            assert not peer.messages


async def test_removing_all_accounts_stops_previously_created_rule(backend, tmp_path):
    clock = Clock(utcnow())
    with LoopbackFeishu().serve() as peer:
        pilot = ApiPilot(tmp_path, peer, backend, runtime_clock=clock)
        await pilot.reset_database()
        row = ACTOR | {"id": "rule"}
        # Legacy embedders can authenticate externally when tokens is omitted.
        async with pilot.running(schedule=False):
            assert await pilot.system.scheduler.web_watches.allowed(row)
        pilot.policy["tokens"] = []
        async with pilot.running(schedule=False):
            assert not await pilot.system.scheduler.web_watches.allowed(row)
