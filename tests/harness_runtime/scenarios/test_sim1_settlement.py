"""SIM-1 time domains, controlled dispatch, and the new settlement ledger."""
from datetime import timedelta

import pytest

from harness.app import build_system
from harness.config import HarnessConfig
from harness.contracts import (
    ExecutionContext,
    RunLane,
    TaskOrigin,
    TaskRequest,
    ToolCall,
    utcnow,
)
from harness.runtime.models import ScriptedModelAdapter

from ..fakes import ACTOR, Clock
from ..unit.test_repositories import repos  # noqa: F401

pytestmark = pytest.mark.asyncio


async def test_business_jump_keeps_system_lease_heartbeat_and_deadline(repos, tmp_path):
    system_clock = Clock(utcnow())
    business_clock = Clock(system_clock() - timedelta(days=2))
    spec = {"users": {"s1": {"main": {"paths": [str(tmp_path)]}}}}
    system = build_system(
        HarnessConfig(artifact_root=tmp_path), ScriptedModelAdapter([]),
        repos=repos, policy_spec=spec, clock=business_clock, system_clock=system_clock,
    )
    async with system.lifespan():
        task = await system.tasks.create(
            TaskRequest(request_key="clock-seam", goal="write a short draft", capability_ref="document_draft@1"),
            ACTOR, TaskOrigin(agent_role="main", agent_profile_ref="main@1",
                              run_lane="foreground", trigger_type="user"),
        )
        assert task.created_at == business_clock()
        lease = await system.tasks.claim("clock-test", [RunLane.FOREGROUND])
        initial = await system.tasks.get("s1", task.id)
        assert initial.deadline == system_clock() + timedelta(seconds=task.limits.timeout_sec)
        business_clock.advance(7 * 86400)
        assert await system.scheduler.tick() == 0
        assert (await system.tasks.get("s1", task.id)).status == "running"
        live = await system.tasks.heartbeat(lease)
        assert live.current_attempt_id == lease.attempt_id
        outcome = await system.gateway.invoke(
            ExecutionContext(lease=lease, actor=ACTOR, agent_role="main", run_lane="foreground"),
            ToolCall(tool="artifacts.write", logical_key="clock-check",
                     args={"name": "draft", "content": "the lease is still valid"}),
        )
        assert outcome.status == "succeeded", outcome
        system_clock.advance(61)
        assert await system.scheduler.tick() == 1


async def test_settlement_metric_with_declared_rules_and_restart(repos, tmp_path):
    from scripts.harness.sim_pilot import run_settlement

    running_now = utcnow().replace(hour=9, minute=0, second=0, microsecond=0)
    summary = await run_settlement(repos, tmp_path, start=running_now + timedelta(days=1),
                                   system_clock=lambda: running_now)
    assert summary["baseline_amount"] == "840.00"
    assert summary["updated_amount"] == "1100.00"
    assert summary["feishu_messages"] == 1
    assert summary["restart_resends"] == 0
    assert summary["trace"]["missing"] == summary["trace"]["corrupt"] == 0
    assert summary["trace"]["resolved"] > 0


async def test_withdrawn_rules_are_an_independent_scripted_pipeline_control(repos, tmp_path):
    from scripts.harness.sim_pilot import run_without_rules

    summary = await run_without_rules(repos, tmp_path)
    assert summary["capability"] == "data_analysis@2"
    assert summary["baseline_count"] == summary["subscription_count"] == 0
    assert summary["evidence"] == "scripted_pipeline"
    assert summary["clarification_questions"] == 1


async def test_notice_dispatch_detects_missing_item_before_http(repos, tmp_path):
    from harness.delivery.dispatcher import NoticeDispatcher

    system = build_system(HarnessConfig(artifact_root=tmp_path), ScriptedModelAdapter([]), repos=repos)
    async with system.lifespan():
        assert isinstance(system.dispatcher, NoticeDispatcher)
        outcome = await system.dispatcher.dispatch("s1", "missing-item", "test-recipient")
        assert outcome.status == "suppressed"
        assert outcome.receipt_ref is None


async def test_scope_trace_export_can_delete_only_target_scope(repos, tmp_path):
    from harness.trace_export import TraceExporter, TraceMetadata

    system = build_system(HarnessConfig(artifact_root=tmp_path / "artifacts"), ScriptedModelAdapter([]), repos=repos)
    async with system.lifespan():
        exporter = TraceExporter(repos, system.artifacts)
        meta = TraceMetadata(user_kind="simulated", model_kind="scripted", provider="local", model="fixture")
        target = tmp_path / "out"
        await exporter.export_scope("s1", target, meta)
        await exporter.export_scope("s2", target, meta)
        assert exporter.delete_scope("s1", target)
        assert not exporter.delete_scope("s1", target)
        assert len(list(target.glob("scope-*.json"))) == 1
        assert exporter.delete_scope("s2", target)
        assert list(target.glob("scope-*.json")) == []
