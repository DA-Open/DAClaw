"""Do not publish an unverified result or repeat a recovered proactive notice."""
import asyncio

import httpx
import pytest

from harness.contracts import RunLane, utcnow
from harness.delivery.rules import ATTEMPT_SOURCE, RESULT_SOURCE
from scripts.harness.sim_pilot import SEND_PATH, LoopbackFeishu

from ..fakes import Clock
from ..unit.test_repositories import repos  # noqa: F401
from .test_proactive import dataset, event, scripted, subscribe, system
from .test_w4_http_ops import ACTOR, ApiPilot, backend  # noqa: F401
from .test_w4_ops_recovery import IdempotentReceipts
from .test_w4_review import changed_ledger

pytestmark = pytest.mark.asyncio


async def test_failed_data_card_can_be_reprocessed_after_restart_and_delivered_once(repos, tmp_path):
    path = dataset(tmp_path)
    invalid = system(tmp_path, repos, model=scripted(path, corrupt=True))
    subscription = await subscribe(invalid, path)
    first, = await invalid.proactive.on_event(event(path))
    first_report = await invalid.worker(lanes=[RunLane.BACKGROUND]).run_once()
    assert first_report.committed and first_report.status == "failed"
    assert await invalid.delivery.inbox(subscription.scope_id) == []

    restarted = system(tmp_path, repos, model=scripted(path))
    retry_event = event(path, key="new-delivery-for-the-same-data")
    retries = await asyncio.gather(*(restarted.proactive.on_event(retry_event) for _ in range(3)))
    retry_id, = {row.task_id for batch in retries for row in batch}
    assert retry_id != first.task_id
    second_report = await restarted.worker(lanes=[RunLane.BACKGROUND]).run_once()
    assert second_report.committed and second_report.status == "succeeded"

    again = system(tmp_path, repos)
    assert await again.proactive.on_event(event(path, key="repeat-the-verified-version")) == []
    verified, = await again.delivery.inbox(subscription.scope_id)
    assert verified.task_id == retry_id
    claims = await asyncio.gather(*(again.delivery.mention(subscription.scope_id, verified.id) for _ in range(3)))
    assert sorted(claim["notice"] for claim in claims) == ["already_reserved", "already_reserved", "reserved"]
    assert await again.proactive.on_event(event(path, "v2", fingerprint="v1")) == []
    decisions = await repos.subscriptions.decisions(subscription.scope_id, subscription.id)
    assert decisions[-1].reason == "unchanged_fingerprint"
    assert await repos.delivery.list(subscription.scope_id) == [
        await repos.delivery.get(subscription.scope_id, verified.id)
    ]
    await again.proactive.revoke(subscription.scope_id, subscription.id)
    assert await again.delivery.inbox(subscription.scope_id) == []
    assert await again.proactive.on_event(event(path, "v3")) == []


@pytest.mark.parametrize("revoke", [False, True], ids=["compensate", "revoked"])
async def test_ack_lost_after_peer_receives_notice_then_restarted_recovery(backend, tmp_path, monkeypatch, revoke):
    with LoopbackFeishu().serve() as peer:
        peer.messages = IdempotentReceipts()
        clock = Clock(utcnow())
        pilot = ApiPilot(tmp_path, peer, backend, runtime_clock=clock)
        await pilot.reset_database()
        scope = ACTOR["scope_id"]
        post = httpx.AsyncClient.post

        async def lose_first_ack(client, url, *args, **kwargs):
            response = await post(client, url, *args, **kwargs)
            if str(url) == SEND_PATH and str(client.base_url).rstrip("/") == peer.base_url.rstrip("/"):
                assert len(peer.messages) == 1, "peer accepted the notice before the reply was lost"
                raise httpx.ReadTimeout("simulated acknowledgement loss", request=response.request)
            return response

        async with pilot.running(schedule=False) as api:
            task_id = await changed_ledger(pilot, api)
            service = pilot.system
            notice, = await service.delivery.inbox(scope)
            usage = (await service.tasks.get(scope, task_id)).usage
            with monkeypatch.context() as isolated:
                isolated.setattr(httpx.AsyncClient, "post", lose_first_ack)
                await service.dispatcher.dispatch_pending()
            attempts = await service.repos.events.list(scope, task_id=task_id)
            pending, = [row for row in attempts if row.source == ATTEMPT_SOURCE]
            result, = [row for row in attempts if row.source == RESULT_SOURCE]
            assert result.payload["status"] == "unknown"
            assert len(peer.messages.attempts) == len(peer.messages) == 1
            if revoke:
                await service.proactive.revoke(scope, notice.subscription_id)

        clock.advance(65)
        async with pilot.running(schedule=False):
            service = pilot.system
            await asyncio.gather(*(service.dispatcher.recover(clock()) for _ in range(3)))
            clock.advance(65)
            await service.dispatcher.recover(clock())
            await service.dispatcher.dispatch_pending()
            events = await service.repos.events.list(scope, task_id=task_id)
            outcomes = [row.payload["status"] for row in events if row.source == RESULT_SOURCE]
            assert outcomes == ["unknown", "suppressed" if revoke else "succeeded"]
            assert (await service.tasks.get(scope, task_id)).usage == usage
            assert len(peer.messages) == 1
            assert len(peer.messages.attempts) == (1 if revoke else 2)
            assert {message["uuid"] for message in peer.messages.attempts} == {pending.payload["uuid"]}
