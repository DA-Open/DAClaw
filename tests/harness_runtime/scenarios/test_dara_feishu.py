"""Dara and the loopback Feishu API observe one private suggestion and one receipt."""
from dataclasses import replace
from datetime import timedelta
from unittest.mock import patch

import httpx

import pytest

from harness.api.auth import token_digest
from harness.contracts import utcnow
from harness.delivery.rules import RESULT_SOURCE, ROUTING_SOURCE
from harness.runtime.models import result_step
from scripts.harness.sim_pilot import AUTH_PATH, SEND_PATH, LoopbackFeishu

from ..fakes import Clock

from .test_w4_http_ops import ACTOR, RECIPIENT, TOKEN, ApiPilot, backend, response_json  # noqa: F401
from .test_w4_review import SECOND_RECIPIENT, changed_ledger, delivery_events

pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize("change", ["at_connect", "before_connect", "disconnect", "switch_after_uncertain"])
async def test_account_bot_pins_app_and_recipient_across_dispatch(backend, tmp_path, change, monkeypatch):
    with LoopbackFeishu().serve() as original_peer:
        runtime = Clock(utcnow())
        pilot = ApiPilot(tmp_path, original_peer, backend, runtime_clock=runtime)
        pilot.policy["tokens"] = [{"sha256": token_digest(TOKEN), **ACTOR, "feishu_recipient": RECIPIENT}]
        await pilot.reset_database()
        async with pilot.running(schedule=False) as api:
            task_id = await changed_ledger(pilot, api)
            system = pilot.system
            active = {"id": "saved-bot", "recipient": "email:verified@example.org",
                      "app_id": "cli_second", "app_secret": "fixture-secret"}
            notice, = await system.repos.delivery.list(ACTOR["scope_id"])
            boundary = notice.created_at + timedelta(microseconds=int(change == "before_connect"))
            active["selected_since"] = boundary.isoformat()

            async def selected(actor):
                assert actor.scope_id == ACTOR["scope_id"] and actor.actor_id == ACTOR["actor_id"]
                return active

            monkeypatch.setattr(system.feishu_bots, "selected", selected)
            normal_post = httpx.AsyncClient.post
            sent = []

            async def intercept(client, url, **kwargs):
                nonlocal active
                if client.base_url.host != "open.feishu.cn":
                    return await normal_post(client, url, **kwargs)
                if url == AUTH_PATH:
                    assert kwargs["json"] == {"app_id": "cli_second", "app_secret": "fixture-secret"}
                    if change == "disconnect":
                        active = None
                    return httpx.Response(200, json={"code": 0, "tenant_access_token": "mock-bot-token"})
                assert url == SEND_PATH
                assert kwargs["params"] == {"receive_id_type": "email"}
                assert kwargs["headers"] == {"Authorization": "Bearer mock-bot-token"}
                assert kwargs["json"]["receive_id"] == "verified@example.org"
                sent.append(kwargs["json"]["uuid"])
                if change == "switch_after_uncertain":
                    return httpx.Response(503)
                return httpx.Response(200, json={"code": 0, "data": {"message_id": "mock-receipt"}})

            monkeypatch.setattr(httpx.AsyncClient, "post", intercept)
            await system.dispatcher.dispatch_pending()
            await system.dispatcher.dispatch_pending()
            if change == "switch_after_uncertain":
                active = {"id": "deployment"}
                runtime.advance(65)
                await system.dispatcher.recover(runtime())
            results = await delivery_events(pilot, task_id)
            if change == "before_connect":
                assert not results and not sent and not original_peer.requests
                return
            assert results[-1].payload["status"] == ("succeeded" if change == "at_connect" else "denied")
            assert len(sent) == (0 if change == "disconnect" else 1)
            assert "fixture-secret" not in str(results) and "verified@example.org" not in str(results)
            assert not original_peer.requests


@pytest.mark.parametrize("owner_route", [RECIPIENT, None])
async def test_actor_dara_and_automatic_feishu_share_one_notice(backend, tmp_path, owner_route):
    scope = ACTOR["scope_id"]
    with LoopbackFeishu().serve() as peer:
        pilot = ApiPilot(tmp_path, peer, backend)
        other_token = "loopback-peer"
        pilot.policy["tokens"] = [
            {"sha256": token_digest(TOKEN), **ACTOR},
            {"sha256": token_digest(other_token), "scope_id": scope, "actor_id": "peer",
             "feishu_recipient": SECOND_RECIPIENT},
        ]
        if owner_route:
            pilot.policy["tokens"][0]["feishu_recipient"] = owner_route
        recipients = [RECIPIENT, SECOND_RECIPIENT] if owner_route else [SECOND_RECIPIENT]
        pilot.policy["users"][scope]["proactive"]["recipients"] = recipients
        pilot.config = replace(pilot.config, feishu_allowed_recipients=tuple(recipients))
        await pilot.reset_database()
        async with pilot.running(schedule=False) as api:
            cid = (await response_json(api.get("/conversations/dara")))["id"]
            peer_headers = {"Authorization": "Bearer " + other_token}
            peer_cid = (await response_json(api.get("/conversations/dara", headers=peer_headers)))["id"]
            assert peer_cid != cid
            pilot.script.steps.append(result_step("已收到"))
            reply = await response_json(api.post(f"/conversations/{cid}/messages",
                headers={"Idempotency-Key": "ordinary"}, json={"text": "今天好"}))
            assert (await pilot.wait_task(api, reply["task_id"]))["status"] == "succeeded"
            await pilot.system.dispatcher.dispatch_pending()
            assert not peer.requests

            task_id = await changed_ledger(pilot, api)
            inbox_item, = await response_json(api.get("/inbox"))
            url = f"/conversations/{cid}/messages"
            before = await response_json(api.get(url))
            card, = [entry for entry in before["items"] if entry["kind"] == "reminder"]
            assert card["notice"]["id"] == inbox_item["id"]
            history_url = "/me/feishu/deliveries"
            assert (await response_json(api.get(history_url)))["items"] == []
            await response_json(api.put(f"/conversations/{cid}/browse", json={"cursor": before["after"]}))
            assert not peer.requests

            wrong = await pilot.system.dispatcher.dispatch(scope, inbox_item["id"],
                                                          SECOND_RECIPIENT.split(":", 1)[1])
            assert wrong.status == "denied"
            await pilot.system.dispatcher.dispatch_pending()
            after = await response_json(api.get(url, params={"after": before["after"]}))
            updated, = after["items"]
            assert updated["id"] == card["id"] and updated["notice"]["id"] == inbox_item["id"]
            status = updated["notice"]["delivery"]
            events = await pilot.system.repos.events.list(scope, task_id=task_id)
            if owner_route:
                assert status == {"channel": "feishu", "status": "succeeded"}
                delivered, = peer.messages
                assert delivered["receive_id"] == RECIPIENT.split(":", 1)[1]
                receipt, = [event for event in events if event.source == RESULT_SOURCE]
                assert receipt.payload["inbox_item_id"] == inbox_item["id"]
                assert receipt.payload["uuid"] == delivered["uuid"]
            else:
                assert status == {"channel": "feishu", "status": "not_sent", "reason": "actor_recipient_unbound"}

            history, = (await response_json(api.get(history_url)))["items"]
            observed, = [event for event in events if event.source == (RESULT_SOURCE if owner_route else ROUTING_SOURCE)]
            assert history == {"id": card["notice"]["id"], "topic": inbox_item["topic"],
                               "created_at": inbox_item["created_at"], "updated_at": observed.occurred_at.isoformat(),
                               "status": status["status"]}
            assert (await response_json(api.get(history_url, headers=peer_headers)))["items"] == []
            current, = await response_json(api.get("/inbox"))
            assert current["status"] == "pending"

            assert (await api.get(url, headers=peer_headers)).status_code == 404
            assert not (await response_json(api.get(f"/conversations/{peer_cid}/messages",
                                                    headers=peer_headers)))["items"]
            await response_json(api.get(f"/conversations/{cid}/reminders/{card['id']}"))
            await pilot.system.dispatcher.dispatch_pending()
            assert (await response_json(api.get("/conversations/dara")))["id"] == cid
            assert len([row for row in (await response_json(api.get(url)))["items"]
                        if row["kind"] == "reminder" and row["id"] == card["id"]]) == 1
            assert (await response_json(api.get(history_url)))["items"] == [history]
            await response_json(api.delete(f"/subscriptions/{inbox_item['subscription_id']}"))
            assert (await response_json(api.get(history_url)))["items"] == []
            assert len(peer.messages) == int(bool(owner_route))


@pytest.mark.parametrize(("status", "ack_phase"), [
    ("read", "before_dispatch"), ("handled", "before_reserve"), ("ignored", "after_reserve"), ("handled", "during_auth"),
    ("read", "during_body_read"), ("read", "in_flight"),
])
async def test_ack_race_preserves_real_feishu_result(backend, tmp_path, status, ack_phase):
    with LoopbackFeishu().serve() as peer:
        pilot = ApiPilot(tmp_path, peer, backend)
        await pilot.reset_database()
        async with pilot.running(schedule=False) as api:
            task_id = await changed_ledger(pilot, api)
            item, = await response_json(api.get("/inbox"))

            async def acknowledge():
                await response_json(api.post(f"/inbox/{item['id']}/ack", json={"status": status}))

            if ack_phase == "before_dispatch":
                await acknowledge()
            old_reserve = pilot.system.delivery.reserve_notice

            async def reserve(*args, **kwargs):
                if ack_phase == "before_reserve":
                    await acknowledge()
                res = await old_reserve(*args, **kwargs)
                if ack_phase == "before_reserve":
                    assert res.outcome == "suppressed"
                if ack_phase == "after_reserve" and res.outcome == "reserved":
                    await acknowledge()
                return res

            old_read = pilot.system.delivery.read
            body_reads = 0

            async def read(*args, **kwargs):
                nonlocal body_reads
                data = await old_read(*args, **kwargs)
                body_reads += 1
                if ack_phase == "during_body_read" and body_reads == 2:
                    await acknowledge()
                return data

            old_post = httpx.AsyncClient.post

            async def post(client, url, *args, **kwargs):
                res = await old_post(client, url, *args, **kwargs)
                if ((ack_phase == "during_auth" and url == AUTH_PATH)
                        or (ack_phase == "in_flight" and url == SEND_PATH)):
                    await acknowledge()
                return res

            with (patch.object(pilot.system.delivery, "reserve_notice", new=reserve),
                  patch.object(pilot.system.delivery, "read", new=read),
                  patch.object(httpx.AsyncClient, "post", new=post)):
                await pilot.system.scheduler.tick()
            await pilot.system.scheduler.tick()
            events = await delivery_events(pilot, task_id)
            if ack_phase in {"before_dispatch", "before_reserve"}:
                assert not events
            else:
                final, = [e.payload for e in events if e.source == "delivery.feishu"]
                assert final["status"] == ("succeeded" if ack_phase == "in_flight" else "suppressed")
            assert len(peer.messages) == int(ack_phase == "in_flight")


@pytest.mark.parametrize("change", ["acknowledged", "ack_during_replay_auth", "rebound", "group_only"])
async def test_personal_route_revalidated_on_recovery(backend, tmp_path, change):
    with LoopbackFeishu().serve() as peer:
        runtime = Clock(utcnow())
        pilot = ApiPilot(tmp_path, peer, backend, runtime_clock=runtime)
        scope = ACTOR["scope_id"]
        destinations = ["chat_id:loopback-group"] if change == "group_only" else [RECIPIENT, SECOND_RECIPIENT]
        pilot.config = replace(pilot.config, feishu_allowed_recipients=tuple(destinations))
        pilot.policy["tokens"] = [{"sha256": token_digest(TOKEN), **ACTOR}]
        pilot.policy["users"][scope]["proactive"]["recipients"] = destinations
        if change != "group_only":
            pilot.policy["tokens"][0]["feishu_recipient"] = RECIPIENT
        await pilot.reset_database()
        async with pilot.running(schedule=False) as api:
            task_id = await changed_ledger(pilot, api)
            item, = await response_json(api.get("/inbox"))
            peer.code = 90091
            await pilot.system.scheduler.tick()
            events = await delivery_events(pilot, task_id)
            if change == "group_only":
                assert events[-1].payload["reason"] == "actor_recipient_unbound"
                assert not peer.requests
                return
            assert events[-1].payload["status"] == "unknown"
            if change == "acknowledged":
                await response_json(api.post(f"/inbox/{item['id']}/ack", json={"status": "read"}))
        if change == "rebound":
            pilot.policy["tokens"][0]["feishu_recipient"] = SECOND_RECIPIENT
        runtime.advance(65)
        requests = list(peer.requests)
        async with pilot.running(schedule=False) as api:
            old_post = httpx.AsyncClient.post

            async def post(client, url, *args, **kwargs):
                response = await old_post(client, url, *args, **kwargs)
                if change == "ack_during_replay_auth" and url == AUTH_PATH:
                    await response_json(api.post(f"/inbox/{item['id']}/ack", json={"status": "handled"}))
                return response

            with patch.object(httpx.AsyncClient, "post", new=post):
                await pilot.system.scheduler.tick()
                await pilot.system.scheduler.tick()
            stopped = (await delivery_events(pilot, task_id))[-1].payload
            expected = ("manual_confirmation_required", "acknowledged_before_replay") if change != "rebound" else (
                "denied", "recipient_not_authorized")
            assert (stopped["status"], stopped["reason"]) == expected
            if change == "ack_during_replay_auth":
                assert peer.requests == [*requests, AUTH_PATH]
            else:
                assert stopped["previous_status"] == "unknown" and peer.requests == requests
