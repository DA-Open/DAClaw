"""Exercise the reviewed delivery states through the normal HTTP and recovery entry points."""

from dataclasses import replace
from unittest.mock import patch

import pytest

from harness.contracts import new_id, utcnow
from scripts.harness.sim_pilot import LoopbackFeishu

from ..fakes import Clock
from ..int1_kit import sales_csv
from .test_w4_http_ops import ACTOR, BUSINESS_NOW, RECIPIENT, ApiPilot, backend, response_json  # noqa: F401
from .test_w4_ops_recovery import subscribe_ledger

pytestmark = pytest.mark.asyncio
SCOPE = ACTOR["scope_id"]
SECOND_RECIPIENT = "open_id:w4-second-loopback"


async def changed_ledger(pilot, api):
    await subscribe_ledger(pilot, api)
    pilot.script.watch(pilot.clock)
    upload = await pilot.upload(api, "review-v2", sales_csv(2))
    await pilot.verified_watch(api, upload, "propose_notify")
    return upload["tasks"][0]["task_id"]


async def delivery_events(pilot, task_id):
    return [event for event in await pilot.system.repos.events.list(SCOPE, task_id=task_id)
            if event.source.startswith("delivery.feishu")]


@pytest.mark.parametrize("when_unique", ["current", "superseded", "expired", "revoked"])
async def test_ambiguous_recipient_is_visible_once_and_rechecks_before_sending(backend, tmp_path, when_unique):
    with LoopbackFeishu().serve() as peer:
        business = Clock(BUSINESS_NOW)
        pilot = ApiPilot(tmp_path, peer, backend, clock=business)
        pilot.config = replace(pilot.config, feishu_allowed_recipients=(RECIPIENT, SECOND_RECIPIENT))
        proactive = pilot.policy["users"][SCOPE]["proactive"]
        proactive["recipients"] = [RECIPIENT, SECOND_RECIPIENT]
        await pilot.reset_database()
        async with pilot.running(schedule=False) as api:
            task_id = await changed_ledger(pilot, api)
            await pilot.system.scheduler.tick()
            item, = await response_json(api.get("/inbox"))
            assert item["mode"] == "notify" and item["status"] == "pending"
            blocked = {"channel": "feishu", "status": "not_sent", "reason": "recipient_not_unique"}
            assert item.get("delivery") == blocked
            assert not peer.requests
            event, = await delivery_events(pilot, task_id)
            assert event.payload["reason"] == blocked["reason"]
            assert all(recipient not in str(event.payload) for recipient in (RECIPIENT, SECOND_RECIPIENT))

        async with pilot.running(schedule=False) as api:
            for _ in range(3):
                await pilot.system.scheduler.tick()
            assert [row.id for row in await delivery_events(pilot, task_id)] == [event.id]
            assert not peer.requests
            if when_unique == "superseded":
                pilot.script.watch(pilot.clock)
                newer = await pilot.upload(api, "review-small-change", b"net\n20\n31\n")
                await pilot.verified_watch(api, newer, "silent")
        if when_unique == "expired":
            business.advance(61 * 60)
        if when_unique == "revoked":
            proactive["paths"] = []
        proactive["recipients"] = [RECIPIENT]

        async with pilot.running(schedule=False) as api:
            for _ in range(2):
                await pilot.system.scheduler.tick()
            if when_unique == "current":
                assert len(peer.messages) == 1
                assert peer.messages[0]["receive_id"] == "w4-loopback"
                sent, = await response_json(api.get("/inbox"))
                assert sent["id"] == item["id"]
                assert sent["delivery"] == {"channel": "feishu", "status": "succeeded"}
            else:
                assert not peer.requests
                assert not await response_json(api.get("/inbox"))
                assert [row.id for row in await delivery_events(pilot, task_id)] == [event.id]


@pytest.mark.parametrize("original_status", ["pending", "unknown"])
async def test_recovery_closes_persisted_notice_after_whole_scope_revocation(backend, tmp_path, original_status):
    with LoopbackFeishu().serve() as peer:
        peer.code = 90091
        runtime = Clock(utcnow())
        pilot = ApiPilot(tmp_path, peer, backend, runtime_clock=runtime)
        await pilot.reset_database()
        async with pilot.running(schedule=False) as api:
            task_id = await changed_ledger(pilot, api)
            reserve = pilot.system.repos.delivery.reserve_notice

            async def stop_after_reservation(*args, **kwargs):
                await reserve(*args, **kwargs)
                raise RuntimeError("worker stopped after journal commit")

            if original_status == "pending":
                with patch.object(pilot.system.repos.delivery, "reserve_notice", side_effect=stop_after_reservation):
                    with pytest.raises(RuntimeError, match="worker stopped after journal commit"):
                        await pilot.system.scheduler.tick()
            else:
                await pilot.system.scheduler.tick()
            before = await delivery_events(pilot, task_id)
            assert before[-1].payload["status"] == original_status
            requests = list(peer.requests)
            assert len(peer.messages) == (1 if original_status == "unknown" else 0)

        previous_grants = pilot.policy["users"].pop(SCOPE)
        runtime.advance(65)
        for _ in range(2):
            async with pilot.running(schedule=False) as api:
                await pilot.system.scheduler.tick()
                await pilot.system.scheduler.tick()
                events = await delivery_events(pilot, task_id)
                assert events[:-1] == before
                stopped = events[-1].payload
                assert (stopped["status"], stopped["reason"], stopped["previous_status"]) == (
                    "denied", "scope_revoked", original_status,
                )
                assert "receipt_ref" not in stopped
                assert peer.requests == requests
                assert not await response_json(api.get("/inbox"))

        if original_status == "unknown":
            async with pilot.running(schedule=False):
                late = before[-1].model_copy(update={
                    "id": new_id("evt"), "source_event_id": f"{before[-1].source_event_id}:late",
                })
                await pilot.system.repos.events.append(late)
            pilot.policy["users"][SCOPE] = previous_grants
            runtime.advance(65)
            async with pilot.running(schedule=False) as api:
                await pilot.system.scheduler.tick()
                item, = await response_json(api.get("/inbox"))
                assert item["delivery"] == {"channel": "feishu", "status": "denied", "reason": "scope_revoked"}
                assert [row.id for row in await delivery_events(pilot, task_id)] == [
                    *(row.id for row in events), late.id,
                ]
                assert peer.requests == requests


async def test_expired_unknown_delivery_stays_queryable_independently_of_read_status(backend, tmp_path):
    with LoopbackFeishu().serve() as peer:
        peer.code = 90091
        business, runtime = Clock(BUSINESS_NOW), Clock(utcnow())
        pilot = ApiPilot(tmp_path, peer, backend, clock=business, runtime_clock=runtime)
        await pilot.reset_database()
        async with pilot.running(schedule=False) as api:
            task_id = await changed_ledger(pilot, api)
            await pilot.system.scheduler.tick()
            item, = await response_json(api.get("/inbox"))
            assert item.get("delivery") == {
                "channel": "feishu", "status": "unknown", "reason": "receipt_unconfirmed",
            }
            await response_json(api.post(f"/inbox/{item['id']}/ack", json={"status": "read"}))
            assert len(peer.messages) == 1
            requests = list(peer.requests)

        runtime.advance(56 * 60)
        business.advance(61 * 60)
        async with pilot.running(schedule=False) as api:
            await pilot.system.scheduler.tick()
            assert not await response_json(api.get("/inbox"))
            manual, = await response_json(api.get("/inbox", params={"delivery_history": True}))
            assert manual["id"] == item["id"] and manual["status"] == "read"
            assert manual.get("delivery") == {
                "channel": "feishu", "status": "manual_confirmation_required", "reason": "replay_window_expired",
            }
            assert [event.payload["status"] for event in await delivery_events(pilot, task_id)] == [
                "pending", "unknown", "manual_confirmation_required",
            ]
            assert peer.requests == requests

        pilot.policy["users"][SCOPE]["main"]["paths"] = []
        async with pilot.running(schedule=False) as api:
            assert not await response_json(api.get("/inbox", params={"delivery_history": True}))
            assert peer.requests == requests


async def test_silent_new_version_keeps_old_unknown_receipt_only_in_explicit_history(backend, tmp_path):
    with LoopbackFeishu().serve() as peer:
        peer.code = 90091
        runtime = Clock(utcnow())
        pilot = ApiPilot(tmp_path, peer, backend, runtime_clock=runtime)
        await pilot.reset_database()
        history = {"delivery_history": True}
        unknown = {"channel": "feishu", "status": "unknown", "reason": "receipt_unconfirmed"}
        manual = {"channel": "feishu", "status": "manual_confirmation_required", "reason": "replay_window_expired"}
        async with pilot.running(schedule=False) as api:
            task_id = await changed_ledger(pilot, api)
            await pilot.system.scheduler.tick()
            v2, = await response_json(api.get("/inbox"))
            assert v2["delivery"] == unknown
            assert len(peer.messages) == 1
            requests = list(peer.requests)
            before = await delivery_events(pilot, task_id)

            pilot.script.watch(pilot.clock)
            v3 = await pilot.upload(api, "review-v3", b"net\n20\n31\n")
            assert v3["sha256"] != v2["data_version"]
            await pilot.verified_watch(api, v3, "silent")
            assert not await response_json(api.get("/inbox"))
            historic, = await response_json(api.get("/inbox", params=history))
            assert historic["id"] == v2["id"] and historic["delivery"] == unknown

        runtime.advance(65)
        async with pilot.running(schedule=False) as api:
            await pilot.system.scheduler.tick()
            assert not await response_json(api.get("/inbox"))
            historic, = await response_json(api.get("/inbox", params=history))
            assert historic["id"] == v2["id"] and historic["delivery"] == unknown
            assert await delivery_events(pilot, task_id) == before
            assert peer.requests == requests

        runtime.advance(56 * 60)
        async with pilot.running(schedule=False) as api:
            await pilot.system.scheduler.tick()
            await pilot.system.scheduler.tick()
            assert not await response_json(api.get("/inbox"))
            historic, = await response_json(api.get("/inbox", params=history))
            assert historic["id"] == v2["id"] and historic["delivery"] == manual
            journal = await delivery_events(pilot, task_id)
            assert journal[:-1] == before and journal[-1].payload["status"] == "manual_confirmation_required"
            assert await delivery_events(pilot, v3["tasks"][0]["task_id"]) == []
            assert peer.requests == requests

        pilot.policy["users"][SCOPE]["main"]["paths"] = []
        async with pilot.running(schedule=False) as api:
            assert not await response_json(api.get("/inbox", params=history))
            assert peer.requests == requests


async def test_confirmed_receipt_takes_precedence_over_a_later_uncertain_record(backend, tmp_path):
    with LoopbackFeishu().serve() as peer:
        runtime = Clock(utcnow())
        pilot = ApiPilot(tmp_path, peer, backend, runtime_clock=runtime)
        await pilot.reset_database()
        async with pilot.running(schedule=False) as api:
            task_id = await changed_ledger(pilot, api)
            await pilot.system.scheduler.tick()
            pending, confirmed = await delivery_events(pilot, task_id)
            assert confirmed.payload["status"] == "succeeded"
            late = confirmed.model_copy(update={
                "id": new_id("evt"), "source_event_id": f"{confirmed.source_event_id}:late",
                "payload": pending.payload | {"attempt": 2, "status": "unknown"},
            })
            await pilot.system.repos.events.append(late)

        runtime.advance(65)
        async with pilot.running(schedule=False) as api:
            await pilot.system.scheduler.tick()
            item, = await response_json(api.get("/inbox"))
            assert item["delivery"] == {"channel": "feishu", "status": "succeeded"}
            assert len(peer.messages) == 1
            assert [event.id for event in await delivery_events(pilot, task_id)] == [
                pending.id, confirmed.id, late.id,
            ]
