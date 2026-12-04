"""W3 SIM-1 persona replay and single-variable memory observation."""

import pytest

from ..unit.test_repositories import repos  # noqa: F401

pytestmark = pytest.mark.asyncio


async def test_persona2_existing_subscription_reject_cooldown_and_quiet_failure(repos, tmp_path):
    from scripts.harness.sim_pilot import run_quiet_manager

    summary = await run_quiet_manager(repos, tmp_path)
    assert summary["rejected_suggestion_stayed_closed"]
    assert summary["ordinary_change"] == "silent"
    assert summary["failed_recompute"] == "digest"
    assert summary["failure_visible_in_inbox"]
    assert summary["feishu_messages"] == 0
    assert summary["trace"]["missing"] == summary["trace"]["corrupt"] == 0


async def test_persona3_week_limit_preference_patch_and_tenant_isolation(repos, tmp_path):
    from scripts.harness.sim_pilot import run_weekly_backup

    summary = await run_weekly_backup(repos, tmp_path)
    assert summary["preference_effective_at_next_tick"]
    assert summary["after_expiry_reminders"] == summary["after_expiry_feishu_messages"] == 0
    assert summary["other_tenant_404"] and summary["other_tenant_has_own_inbox"]
    assert summary["scoped_export_deletion"]
    assert summary["trace"]["missing"] == summary["trace"]["corrupt"] == 0


async def test_memory_changes_watch_choice_at_same_event_data_budget_and_business_time(repos, tmp_path):
    from scripts.harness.sim_pilot import run_memory_control

    summary = await run_memory_control(repos, tmp_path)
    assert summary["without_preference"] == "propose_notify"
    assert summary["with_preference"] == "silent"
    assert summary["fixed_inputs_identical"]
    assert summary["evidence"] == "scripted_model_observation"
