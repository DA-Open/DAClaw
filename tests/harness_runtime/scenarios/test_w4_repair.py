"""Regressions for W4 provenance, reservation recovery and trajectory export."""
import asyncio
from dataclasses import replace
import json
from unittest.mock import patch

import pytest

from harness.contracts import AuthorizedCall, utcnow
from harness.tools.connectors.memory import MemoryReadConnector, MemorySearchConnector
from scripts.harness.sim_pilot import LoopbackFeishu, run_settlement

from ..fakes import Clock
from ..fixtures.analysis.build import write
from ..int1_kit import sales_csv
from ..unit.test_repositories import repos  # noqa: F401
from ..watch_kit import analysis_case
from .test_delivery_feedback import api_client
from .test_fb1_digest import configure, run_version
from .test_w4_http_ops import ACTOR, ApiPilot, backend, eventually, response_json  # noqa: F401
from .test_w4_ops_recovery import IdempotentReceipts, subscribe_ledger

pytestmark = pytest.mark.asyncio


async def test_watch_candidate_is_visible_until_its_frozen_data_grant_is_revoked(repos, tmp_path):
    case = await analysis_case(tmp_path, repos, managed=True)
    summary = "settlement-window-preference"
    body = "Send a reminder ahead of the settlement window."

    def propose(decision, _observation):
        decision["memory_proposals"] = [{"kind": "preference", "summary": summary, "text": body,
                                         "evidence_refs": decision["evidence_refs"]}]

    _, item = await run_version(case, "proposal-v2", write(tmp_path / "changed", "v2").read_bytes(),
                                silent=False, edit=propose)
    record, = await repos.memories.list("s1", now=case.clock(), kinds=["preference"], statuses=["candidate"])
    assert record.source_ref == f"task:{item.task_id}:proposal:0"
    ref = f"memory:{record.id}@{record.version}"

    def call(tool, args):
        return AuthorizedCall(scope_id="s1", task_id=item.task_id, attempt_id="check",
                              action_id=tool, logical_key=tool, tool=tool, agent_role="proactive", args=args)

    async def tool_reads(system):
        search = MemorySearchConnector(system.memory, system.delivery)
        read = MemoryReadConnector(system.memory, system.delivery)
        results = await search.execute(call("memory.search", {"query": summary, "kinds": ["preference"]}))
        detail = await read.execute(call("memory.read", {"ref": ref}))
        return json.loads(results.summary), detail

    async with api_client(case.system) as api:
        listed = await response_json(api.get("/memories", params={"kind": "preference", "status": "candidate"}))
        assert [row["id"] for row in listed["items"]] == [record.id]
        assert listed["candidates"]["count"] == 1
        detail = await response_json(api.get(f"/memories/{record.id}"))
        assert detail["text"] == body
        assert (await api.get(f"/artifacts/{record.content_ref}")).text == body
    matches, detail = await tool_reads(case.system)
    assert [row["ref"] for row in matches] == [ref] and detail.data["text"] == body

    configure(case, paths=[str(case.path)])
    async with api_client(case.system) as api:
        listed = await response_json(api.get("/memories", params={"kind": "preference", "status": "candidate"}))
        assert listed["items"] == [] and listed["candidates"]["count"] == 0
        assert (await api.get(f"/memories/{record.id}")).status_code == 404
        assert (await api.get(f"/artifacts/{record.content_ref}")).status_code == 404
    matches, detail = await tool_reads(case.system)
    assert matches == [] and detail.error.code == "not_found"


@pytest.mark.parametrize("revoked", [False, True], ids=["permitted", "revoked"])
async def test_notice_reserved_before_process_exit_is_reconciled(backend, tmp_path, revoked):
    with LoopbackFeishu().serve() as peer:
        peer.messages = IdempotentReceipts()
        clock = Clock(utcnow())
        pilot = ApiPilot(tmp_path, peer, backend, runtime_clock=clock)
        await pilot.reset_database()
        scope = ACTOR["scope_id"]
        interrupted = asyncio.Event()

        async with pilot.running() as api:
            await subscribe_ledger(pilot, api)
            pilot.script.watch(pilot.clock)
            store = pilot.system.repos.delivery
            reserve = store.reserve_notice

            async def stop_after_reservation(*args, **kwargs):
                reservation = await reserve(*args, **kwargs)
                if reservation.outcome == "reserved":
                    interrupted.set()
                    raise RuntimeError("process exit immediately after the reservation commits")
                return reservation

            with patch.object(store, "reserve_notice", side_effect=stop_after_reservation):
                v2 = await pilot.upload(api, "v2-crash-after-reservation", sales_csv(2))
                await pilot.verified_watch(api, v2, "propose_notify")
                await asyncio.wait_for(interrupted.wait(), 6)
            task_id = v2["tasks"][0]["task_id"]
            inbox, = await response_json(api.get("/inbox"))
            assert inbox["notice_reserved"] and not peer.requests
            events = await pilot.system.repos.events.list(scope, task_id=task_id)
            pending = [row for row in events if row.source == "delivery.feishu.attempt"]
            assert len(pending) == 1, "the initial Feishu attempt must be durable when reservation commits"

        if revoked:
            pilot.policy["users"][scope]["proactive"]["recipients"] = []
        expected = "denied" if revoked else "succeeded"
        clock.advance(65)

        async with pilot.running() as api:
            async def recovered():
                events = await pilot.system.repos.events.list(scope, task_id=task_id)
                return next((row for row in events if row.source == "delivery.feishu"
                             and row.payload["status"] == expected), None)

            result = await eventually(recovered)
            assert result.payload["uuid"] == pending[0].payload["uuid"]
            assert len(peer.messages.attempts) == (0 if revoked else 1)
            if revoked:
                assert not peer.requests
            else:
                assert peer.messages[0]["uuid"] == pending[0].payload["uuid"]

        async with pilot.running() as api:
            clock.advance(65)
            await response_json(api.get("/inbox"))
            await asyncio.sleep(0.18)
            assert len(peer.messages.attempts) == (0 if revoked else 1)


async def test_sim1_export_rechecks_the_frozen_source_grant(repos, tmp_path):
    async def check(sim, peer, item):
        counts, before = await sim.export("permitted")
        assert counts["missing"] == counts["corrupt"] == 0
        assert item.result_ref in before["artifacts"]
        assert any(row["task"]["id"] == item.task_id for row in before["tasks"])

        grants = sim.system.policy.users[sim.actor.scope_id]
        for role in ("main", "proactive"):
            grants[role] = replace(grants[role], paths=(str(sim.root / "original"),))
        counts, after = await sim.export("revoked")
        assert counts["missing"] == counts["corrupt"] == 0
        assert item.result_ref not in after["artifacts"]
        assert item.task_id not in json.dumps(after)
        assert after["tasks"], "Main remains authorized for the original ledger"
        assert not peer.requests

    await run_settlement(repos, tmp_path, dispatcher_check=check)
