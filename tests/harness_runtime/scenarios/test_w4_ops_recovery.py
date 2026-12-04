"""Delivery recovery and read authorization after the HTTP workflow commits."""
import asyncio
from dataclasses import replace
import json
from unittest.mock import patch

import pytest

from harness.contracts import utcnow
from scripts.harness.sim_pilot import LoopbackFeishu

from ..fakes import Clock
from ..int1_kit import sales_csv
from .test_w4_http_ops import ACTOR, SQL, ApiPilot, backend, eventually, response_json  # noqa: F401

pytestmark = pytest.mark.asyncio


async def subscribe_ledger(pilot, api):
    pilot.script.analysis([pilot.path], [SQL])
    main = await pilot.task(api, "main-ledger")
    assert main["status"] == "succeeded", main["error"]
    reference, body = await pilot.baseline(api, main["task_id"])
    sub = await pilot.subscribe(api, reference)
    return main, sub, body


class IdempotentReceipts(list):
    def __init__(self):
        super().__init__()
        self.attempts = []

    def append(self, item):
        self.attempts.append(item)
        if all(previous["uuid"] != item["uuid"] for previous in self):
            super().append(item)


@pytest.mark.parametrize(("expiry", "revoke"), [(False, False), (True, False), (False, True)],
                         ids=["within-window", "expired", "revoked"])
async def test_w4_delivery_recovers_http_before_result_commit(backend, tmp_path, expiry, revoke):
    with LoopbackFeishu().serve() as peer:
        peer.messages = IdempotentReceipts()
        clock = Clock(utcnow())
        pilot = ApiPilot(tmp_path, peer, backend, runtime_clock=clock)
        await pilot.reset_database()
        lost_result = asyncio.Event()
        async with pilot.running() as api:
            await subscribe_ledger(pilot, api)
            pilot.script.watch(pilot.clock)
            original_append = pilot.system.repos.events.append

            async def crash_before_result(event):
                if event.source == "delivery.feishu" and event.payload["status"] == "succeeded":
                    lost_result.set()
                    raise RuntimeError("stop after HTTP reply, before durable result")
                return await original_append(event)

            with patch.object(pilot.system.repos.events, "append", side_effect=crash_before_result):
                version = await pilot.upload(api, "v2-interrupted", sales_csv(2))
                await pilot.verified_watch(api, version, "propose_notify")
                await asyncio.wait_for(lost_result.wait(), 6)
            assert len(peer.messages.attempts) == len(peer.messages) == 1
            task_id = version["tasks"][0]["task_id"]
            events = await pilot.system.repos.events.list(ACTOR["scope_id"], task_id=task_id)
            pending, = [event for event in events if event.source == "delivery.feishu.attempt"]
            assert pending.payload["uuid"] == peer.messages[0]["uuid"]
            assert pending.payload["grant_ref"]
            assert pending.payload["receive_id"].startswith("sha256:")

        clock.advance(56 * 60 if expiry else 65)
        if revoke:
            pilot.policy["users"][ACTOR["scope_id"]]["proactive"]["recipients"] = []
        target = "manual_confirmation_required" if expiry else "denied" if revoke else "succeeded"
        expect_attempts = 1 if expiry or revoke else 2
        async with pilot.running() as api:
            async def matching_event():
                events = await pilot.system.repos.events.list(ACTOR["scope_id"], task_id=task_id)
                return next((event for event in events if event.source == "delivery.feishu"
                             and event.payload["status"] == target), None)

            settled = await eventually(matching_event)
            assert settled.source_event_id != pending.source_event_id
            assert settled.payload["uuid"] == pending.payload["uuid"]
            assert len(peer.messages.attempts) == expect_attempts
            assert len(peer.messages) == 1
            assert len({request["uuid"] for request in peer.messages.attempts}) == 1

        async with pilot.running() as api:
            clock.advance(90)
            await response_json(api.get("/inbox"))
            await asyncio.sleep(0.18)
            assert len(peer.messages.attempts) == expect_attempts


async def test_w4_baseline_is_repaired_after_commit_without_another_model_call(backend, tmp_path):
    with LoopbackFeishu().serve() as peer:
        pilot = ApiPilot(tmp_path, peer, backend)
        await pilot.reset_database()
        interrupted = asyncio.Event()

        async with pilot.running(schedule=False) as api:
            async def exit_after_commit(task, outcome):
                interrupted.set()
                raise RuntimeError("stop before baseline hook")

            pilot.script.analysis([pilot.path], [SQL])
            with patch.object(pilot.system.tasks, "_after_commit_hooks", side_effect=exit_after_commit):
                main = await pilot.task(api, "before-baseline-write")
                await asyncio.wait_for(interrupted.wait(), 6)
                assert main["status"] == "succeeded"
                listing = await response_json(api.get("/memories", params={"kind": "analysis"}))
                assert listing["items"] == []

        async with pilot.running() as api:
            ref, evidence = await pilot.baseline(api, main["task_id"])
            assert evidence["queries"][0]["sql"] == SQL
            assert evidence["queries"][0]["values"] == [["50"]]
            unchanged = await pilot.wait_task(api, main["task_id"])
            assert unchanged["usage"]["model_calls"] == main["usage"]["model_calls"]
        async with pilot.running() as api:
            assert (await pilot.baseline(api, main["task_id"])) == (ref, evidence)
            listing = await response_json(api.get("/memories", params={"kind": "analysis"}))
            assert len(listing["items"]) == 1


async def test_w4_revocation_hides_previous_watch_result_from_normal_api(backend, tmp_path):
    with LoopbackFeishu().serve() as peer:
        pilot = ApiPilot(tmp_path, peer, backend)
        pilot.config = replace(pilot.config, feishu_auto_dispatch=False)
        await pilot.reset_database()
        async with pilot.running() as api:
            _, sub, _ = await subscribe_ledger(pilot, api)
            pilot.script.watch(pilot.clock)
            version = await pilot.upload(api, "v2-before-revoke", sales_csv(2))
            await pilot.verified_watch(api, version, "propose_notify")
            task_id = version["tasks"][0]["task_id"]
            task = await pilot.wait_task(api, task_id)
            artifact_url = f"/artifacts/{task['result_ref']}"
            trace_url = f"/tasks/{task_id}/trace"
            assert (await api.get(artifact_url)).status_code == 200
            trace_before = await response_json(api.get(trace_url))
            model_input = next(row["input_ref"] for row in trace_before["steps"] if row["type"] == "model_call")
            assert (await api.get(f"/artifacts/{model_input}")).status_code == 200

            await response_json(api.delete(f"/subscriptions/{sub['id']}"))
            artifact = await api.get(artifact_url, headers={"Range": "bytes=0-0"})
            trace = await api.get(trace_url)
            assert (artifact.status_code, trace.status_code) == (404, 404)
            assert (await api.get(f"/artifacts/{model_input}")).status_code == 404
            assert "Content-Range" not in artifact.headers
            assert await response_json(api.get("/inbox")) == []
            assert not peer.requests
async def test_w4_open_event_stream_stops_at_subscription_revocation(backend, tmp_path):
    with LoopbackFeishu().serve() as peer:
        pilot = ApiPilot(tmp_path, peer, backend)
        await pilot.reset_database()
        async with pilot.running() as api:
            _, sub, _ = await subscribe_ledger(pilot, api)
            pilot.script.watch(pilot.clock)
            waiting = asyncio.Event()
            released = asyncio.Event()
            step = pilot.model.next_step

            async def hold_first_watch(*args, **kwargs):
                waiting.set()
                await asyncio.wait_for(released.wait(), 6)
                return await step(*args, **kwargs)

            with patch.object(pilot.model, "next_step", side_effect=hold_first_watch):
                version = await pilot.upload(api, "open-stream", sales_csv(2))
                task_id = version["tasks"][0]["task_id"]
                await asyncio.wait_for(waiting.wait(), 6)
                events = await pilot.system.repos.events.list(ACTOR["scope_id"], task_id=task_id)
                async with api.stream("GET", f"/tasks/{task_id}/events",
                                      headers={"Last-Event-ID": str(events[-2].seq)}) as stream:
                    stream.raise_for_status()
                    lines = stream.aiter_lines()
                    async with asyncio.timeout(4):
                        async for line in lines:
                            if line.startswith("data:"):
                                break
                        assert line.startswith("data:")
                        await response_json(api.delete(f"/subscriptions/{sub['id']}"))
                        released.set()
                        assert not [line async for line in lines if line.startswith("event:")]
                assert (await api.get(f"/tasks/{task_id}/events")).status_code == 404
            assert not peer.requests


async def test_w4_frozen_grant_revocation_blocks_memory_tools_and_trace_export(backend, tmp_path):
    from harness.contracts import AuthorizedCall, NotFound
    from harness.tools.connectors.background_results import BackgroundResultsConnector
    from harness.tools.connectors.memory import MemoryReadConnector, MemorySearchConnector
    from harness.trace_export import TraceExporter, TraceMetadata

    with LoopbackFeishu().serve() as peer:
        pilot = ApiPilot(tmp_path, peer, backend)
        pilot.config = replace(pilot.config, feishu_auto_dispatch=False)
        await pilot.reset_database()
        async with pilot.running() as api:
            main, sub, _ = await subscribe_ledger(pilot, api)
            record, = (await response_json(api.get("/memories", params={"kind": "analysis"})))["items"]
            ref = f"memory:{record['id']}@{record['version']}"
            route = f"/memories/{record['id']}"
            scope = ACTOR["scope_id"]
            system = pilot.system
            read = MemoryReadConnector(system.memory, system.delivery)
            search = MemorySearchConnector(system.memory, system.delivery)

            def call(tool, args):
                return AuthorizedCall(action_id=tool, scope_id=scope, task_id=main["task_id"],
                    attempt_id="readback", tool=tool, logical_key=tool, agent_role="proactive", args=args)

            read_call = call("memory.read", {"ref": ref})
            search_call = call("memory.search", {"query": "settlements", "kinds": ["analysis"]})
            assert (await api.get(route)).status_code == 200
            assert (await read.execute(read_call)).status == "succeeded"
            assert ref in (await search.execute(search_call)).summary
            pilot.script.watch(pilot.clock)
            version = await pilot.upload(api, "frozen-scope", sales_csv(2))
            await pilot.verified_watch(api, version, "propose_notify")
            inbox, = await response_json(api.get("/inbox"))
            task_id = version["tasks"][0]["task_id"]
            exporter = TraceExporter(system.repos, system.artifacts, delivery=system.delivery)
            export_dir = tmp_path / "export"
            await exporter.export_scope(scope, export_dir, TraceMetadata("simulated", "scripted", "offline", "pilot"))
            exported, = export_dir.glob("scope-*.json")
            assert task_id in exported.read_text(encoding="utf-8")

            grants = system.policy.users[scope]
            for role in ("main", "proactive"):
                grants[role] = replace(grants[role], paths=(str(pilot.path),))
            artifact_url = f"/artifacts/{inbox['result_ref']}"
            assert (await api.get(artifact_url, headers={"Range": "bytes=0-0"})).status_code == 404
            assert (await api.get(f"/inbox/{inbox['id']}/result")).status_code == 404
            assert await response_json(api.get("/inbox")) == []
            admissions = (await api.get(f"/subscriptions/{sub['id']}/decisions")).raise_for_status().text.splitlines()
            audit = next(row for row in map(json.loads, admissions) if row["task_id"] == task_id)
            assert audit["input_snapshot"] == {} and audit["input_snapshot_ref"] is None
            background = BackgroundResultsConnector(system.delivery)
            with pytest.raises(NotFound):
                await background.execute(call("background_results.read", {"id": inbox["id"], "explicit": True}))
            await exporter.export_scope(scope, export_dir, TraceMetadata("simulated", "scripted", "offline", "pilot"))
            assert task_id not in exported.read_text(encoding="utf-8")

            grants["main"] = replace(grants["main"], paths=())
            assert (await api.get(route)).status_code == 404
            assert (await api.get(f"/artifacts/{record['content_ref']}")).status_code == 404
            assert (await response_json(api.get("/memories", params={"kind": "analysis"})))["items"] == []
            assert (await read.execute(read_call)).status == "failed"
            assert (await search.execute(search_call)).summary == "[]"
            assert not peer.requests



@pytest.mark.parametrize("side", ["deployment", "scope"])
async def test_w4_never_sends_after_reservation_when_a_recipient_grant_is_removed(backend, tmp_path, side):
    with LoopbackFeishu().serve() as peer:
        pilot = ApiPilot(tmp_path, peer, backend)
        await pilot.reset_database()
        async with pilot.running() as api:
            await subscribe_ledger(pilot, api)
            system = pilot.system
            reserve = system.delivery.reserve_notice
            reserved = asyncio.Event()

            async def revoke_after_reserve(request):
                result = await reserve(request)
                if result.outcome == "reserved":
                    if side == "deployment":
                        system.policy.allowed_recipients["feishu.send_message"] = frozenset()
                    else:
                        grants = system.policy.users[ACTOR["scope_id"]]
                        grants["proactive"] = replace(grants["proactive"], recipients=frozenset())
                    reserved.set()
                return result

            pilot.script.watch(pilot.clock)
            with patch.object(system.delivery, "reserve_notice", side_effect=revoke_after_reserve):
                v2 = await pilot.upload(api, "v2-reservation-revocation", sales_csv(2))
                await pilot.verified_watch(api, v2, "propose_notify")
                await asyncio.wait_for(reserved.wait(), 5)
                await asyncio.sleep(0.18)
            row, = await response_json(api.get("/inbox"))
            assert row["notice_reserved"] is True
            assert not peer.requests

async def test_w4_feishu_rechecks_recipient_after_token_response(backend, tmp_path):
    from httpx import AsyncClient
    from scripts.harness.sim_pilot import AUTH_PATH

    with LoopbackFeishu().serve() as peer:
        pilot = ApiPilot(tmp_path, peer, backend)
        await pilot.reset_database()
        async with pilot.running() as api:
            await subscribe_ledger(pilot, api)
            system = pilot.system
            post = AsyncClient.post
            authenticated = asyncio.Event()

            async def revoke_during_auth(client, url, *args, **kwargs):
                reply = await post(client, url, *args, **kwargs)
                if url == AUTH_PATH:
                    system.policy.allowed_recipients["feishu.send_message"] = frozenset()
                    authenticated.set()
                return reply

            pilot.script.watch(pilot.clock)
            with patch.object(AsyncClient, "post", new=revoke_during_auth):
                v2 = await pilot.upload(api, "v2-grant-revoked-in-flight", sales_csv(2))
                await pilot.verified_watch(api, v2, "propose_notify")
                await asyncio.wait_for(authenticated.wait(), 5)
                task_id = v2["tasks"][0]["task_id"]

                async def settled():
                    events = await system.repos.events.list(ACTOR["scope_id"], task_id=task_id)
                    return next((event for event in events if event.source == "delivery.feishu"), None)

                result = await eventually(settled)
            assert peer.requests == [AUTH_PATH]
            assert not peer.messages
            assert result.payload["status"] == "denied"
