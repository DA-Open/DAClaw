"""Grey-pilot acceptance targets at accdc848 and the tests that support them."""

from collections.abc import Collection
from dataclasses import dataclass
from typing import Literal


@dataclass(frozen=True)
class RegressionCase:
    case_id: str
    category: str
    status: Literal["active_now", "pending_by_card"]
    owner_card: str
    gate_stage: Literal["pilot_seams", "pre_gray", "feature_enable"]
    evidence_tests: tuple[str, ...] = ()


BASE_REVISION = "accdc848"
PROMPT_CHANGES = {
    "src/harness/prompts/data_analysis_v2.md": {
        "date": "2026-12-03",
        "summary": "Added general business grain and join cardinality checks after the C6 baseline.",
    },
}
KNOWN_BASELINE_ISSUES = {
    "D2": {
        "model": "deepseek-v4-flash",
        "evidence": "docs/plans/p2-acceptance.md",
        "status": "fail",
        "issue": "Main overcounted after joining detail rows without deduplicating at the order grain.",
        "initial_runs": "Incorrect baseline persisted. No subscription was created and Watch did not run.",
        "2026-12-03": "Budget exhausted after 14 calls (100,000 tokens). No baseline or Watch run.",
        "scripted_status": "pass (fixed SQL; deterministic runtime coverage)",
    },
}

SCENARIOS = "tests/harness_runtime/scenarios"
P2 = f"{SCENARIOS}/test_p2_acceptance.py"
WATCH = f"{SCENARIOS}/test_watch_delivery.py"
CHECKS = f"{SCENARIOS}/test_watch_checks.py"
FEEDBACK = f"{SCENARIOS}/test_delivery_feedback.py"
FB1 = f"{SCENARIOS}/test_fb1_feedback.py"
S4A = f"{SCENARIOS}/test_s4a_display_preferences.py"
SETTLEMENT = f"{SCENARIOS}/test_sim1_settlement.py::test_settlement_metric_with_declared_rules_and_restart"
PERSONAS = f"{SCENARIOS}/test_sim1_personas.py"
W4 = f"{SCENARIOS}/test_w4_ops_recovery.py"
W4_PG = "tests/harness_runtime/integration/test_w4_pg_ops_harden.py"
DA1 = f"{SCENARIOS}/test_w5_da1_analysis.py"
S4B = f"{SCENARIOS}/test_w6_s4b_memory.py"
OPS_H2 = f"{SCENARIOS}/test_w6_ops_h2.py"
PARSER = "tests/harness_runtime/unit/test_w6_parse_executor.py"

REGRESSION_MANIFEST = (
    RegressionCase("analysis-baseline-recompute", "analysis", "active_now", "INT-1", "pilot_seams", (
        f"{P2}::test_d1_main_leaves_one_baseline",
        f"{WATCH}::test_analysis_notify_reaches_inbox",
        f"{CHECKS}::test_claims_must_match_recompute",
    )),
    RegressionCase("calendar-and-data-remind-or-silent", "watch", "active_now", "INT-1", "pilot_seams", (
        f"{P2}::test_m1_preference_decides_to_notify",
        f"{P2}::test_m2_preference_decides_to_stay_silent",
        f"{P2}::test_d2_revision_over_threshold_notifies",
        f"{P2}::test_d3_same_data_stays_silent",
    )),
    RegressionCase("recompute-failure-and-suppression", "delivery", "active_now", "INT-1", "pilot_seams", (
        f"{WATCH}::test_failed_recompute_visible_while_auto_delivery_suppressed",
        f"{WATCH}::test_quiet_hours_force_silent",
    )),
    RegressionCase("proactive-memory-validity", "memory", "active_now", "INT-1", "pilot_seams", (
        f"{P2}::test_m3_fact_is_corrected",
        f"{P2}::test_m6_forget_and_dedup",
        f"{WATCH}::test_proposals_become_candidates",
        f"{CHECKS}::test_evidence_must_resolve",
    )),
    RegressionCase("explicit-feedback-and-ack-conflict", "feedback", "active_now", "INT-1", "pilot_seams", (
        f"{FEEDBACK}::test_ack_label_source",
        f"{FEEDBACK}::test_invalid_ack_cannot_change_status_or_feedback",
    )),
    RegressionCase("tenant-isolation-and-revocation", "isolation", "active_now", "INT-1", "pilot_seams", (
        f"{SCENARIOS}/test_api.py::test_other_scope_sees_404_for_tasks_and_artifacts",
        f"{P2}::test_d7_revoked_before_delivery",
    )),
    RegressionCase("scheduled-version-recompute", "scheduling", "active_now", "INT-1", "pilot_seams", (
        f"{WATCH}::test_scheduled_managed_version_recomputes_once_across_restart",
    )),
    RegressionCase("versioned-feedback-reasons-and-readback", "feedback", "active_now", "FB-1", "pre_gray", (
        f"{FB1}::test_concurrent_feedback_uses_one_version_and_rolls_back_losing_ack",
        f"{FB1}::test_lost_response_and_reordered_feedback_keep_current_version",
        f"{FB1}::test_feedback_reselect_and_clear_are_atomic_and_have_no_config_side_effects",
        f"{FB1}::test_next_watch_receives_explicit_feedback_in_actual_model_input",
    )),
    RegressionCase("three-persona-discrete-clock-replay", "simulation", "active_now", "SIM-1", "pre_gray", (
        SETTLEMENT,
        f"{PERSONAS}::test_persona2_existing_subscription_reject_cooldown_and_quiet_failure",
        f"{PERSONAS}::test_persona3_week_limit_preference_patch_and_tenant_isolation",
        f"{PERSONAS}::test_memory_changes_watch_choice_at_same_event_data_budget_and_business_time",
    )),
    RegressionCase("real-feishu-http-receipt", "delivery", "active_now", "SIM-1", "pre_gray", (SETTLEMENT,)),
    RegressionCase("real-postgres-trajectory-export", "simulation", "active_now", "SIM-1", "pre_gray", (
        SETTLEMENT,
        f"{SCENARIOS}/test_sim1_settlement.py::test_scope_trace_export_can_delete_only_target_scope",
    )),
    RegressionCase("postgres-atomic-version-race", "storage", "active_now", "OPS-HARDEN", "pre_gray", (
        f"{W4_PG}::test_w4_pg_orders_version_registration_commit_and_delivery",
        f"{W4}::test_w4_baseline_is_repaired_after_commit_without_another_model_call",
    )),
    RegressionCase("unknown-feishu-send-outcome", "delivery", "active_now", "OPS-HARDEN", "pre_gray", (
        f"{W4}::test_w4_delivery_recovers_http_before_result_commit",
    )),
    RegressionCase("revocation-artifact-export-recovery", "isolation", "active_now", "OPS-HARDEN", "pre_gray", (
        f"{W4}::test_w4_revocation_hides_previous_watch_result_from_normal_api",
        f"{W4}::test_w4_open_event_stream_stops_at_subscription_revocation",
        f"{W4}::test_w4_frozen_grant_revocation_blocks_memory_tools_and_trace_export",
        f"{W4}::test_w4_never_sends_after_reservation_when_a_recipient_grant_is_removed",
        f"{W4}::test_w4_feishu_rechecks_recipient_after_token_response",
    )),
    RegressionCase("da-chart-report-numeric-outlet", "analysis", "active_now", "DA-1", "pre_gray", (
        f"{DA1}::test_da1_main_background_html_and_numeric_outlet",
        f"{DA1}::test_da1_wrong_numbers_are_rejected",
        f"{DA1}::test_da1_rejects_query_from_prior_dataset_version_in_same_task",
        f"{DA1}::test_da1_report_fallback_matches_period_and_render_refuses_capped_queries",
        f"{DA1}::test_da1_concurrent_scopes_and_other_task_refs_are_isolated",
        f"{DA1}::test_da1_archive_cold_restart_and_explicit_metric_recompute",
    )),
    RegressionCase("main-fact-and-analysis-no-stale-numbers", "memory", "active_now", "S4b", "feature_enable", (
        f"{S4B}::test_s4b_fact_scope_and_feature_gate",
        f"{S4B}::test_s4b_compare_verifies_versions_and_preserves_model_submit",
        f"{S4B}::test_s4b_historical_does_not_pass_as_current",
        f"{S4B}::test_s4b_historical_brief_source_metadata",
        f"{S4B}::test_s4b_historical_version_labels_follow_the_cited_query",
        f"{S4B}::test_s4b_current_values_and_fact_publication",
        f"{S4B}::test_s4b_disabled_v5_sends_the_legacy_pack",
        f"{S4B}::test_s4b_restore_with_revoked_archive_keeps_wire_pairs",
    )),
    RegressionCase("inbox-incremental-cursor", "delivery", "active_now", "OPS-H2", "pre_gray", (
        f"{OPS_H2}::test_inbox_snapshot_ack_expiry_and_scope",
        f"{OPS_H2}::test_inbox_visibility_rechecked_on_retry",
        f"{OPS_H2}::test_inbox_offline_watch_delivery_while_main_runs",
        f"{OPS_H2}::test_inbox_crosses_obsolete_events_at_page_boundary",
        f"{OPS_H2}::test_inbox_cursor_survives_independent_api",
        f"{OPS_H2}::test_inbox_http_two_acks_cannot_commit_out_of_order",
        f"{OPS_H2}::test_runtime_status_terminal_failure_cancel_and_data_wait",
    )),
    RegressionCase("container-default-parsing", "storage", "active_now", "OPS-H2", "pre_gray", (
        f"{PARSER}::test_staging_copies_only_the_authorized_version",
        f"{PARSER}::test_staging_refuses_unregistered_or_changed_files",
        f"{PARSER}::test_worker_image_cannot_control_daemon_socket",
        f"{PARSER}::test_profile_keeps_parser_failure_codes",
    )),
    RegressionCase("capacity-concurrency-isolation", "storage", "active_now", "CAP-2", "pre_gray", (
        "tests/harness_runtime/unit/test_w7_parser_capacity.py::test_parser_reserves_foreground_while_background_waiters_cancel",
        "tests/harness_runtime/unit/test_w7_parser_capacity.py::test_default_slot_accepts_background_after_recovery",
        "tests/harness_runtime/unit/test_w7_parser_capacity.py::test_queued_parser_request_rechecks_liveness_and_grant",
        "tests/harness_runtime/unit/test_w7_parser_capacity.py::test_parser_rechecks_authorization_between_copy_and_launch",
        "tests/harness_runtime/unit/test_w7_parser_capacity.py::test_cleanup_retry_keeps_its_slot_and_preserves_other_inputs",
        "tests/harness_runtime/unit/test_w7_capacity_sampler.py::test_capacity_sample_contains_all_replicas",
    )),
    RegressionCase("de-sandbox-etl-and-lineage", "storage", "active_now", "DE-1", "pre_gray", (
        f"{SCENARIOS}/test_w7_data_transform.py::test_transform_corrects_within_the_parent_budget",
        f"{SCENARIOS}/test_w7_data_transform.py::test_registered_pipeline_recovers_same_content_revision",
        f"{SCENARIOS}/test_w7_data_transform.py::test_task_keeps_its_revision_when_identical_bytes_are_registered_again",
        f"{SCENARIOS}/test_w7_data_transform.py::test_two_sources_lock_parameters_and_all_revisions",
        f"{SCENARIOS}/test_w7_data_transform.py::test_prepared_output_stays_hidden_and_recovery_reaps_only_abandoned_bytes",
        f"{SCENARIOS}/test_w7_transform_watch.py::test_watch_reports_transform_failure_without_using_last_good_data",
        f"{SCENARIOS}/test_w7_watch_check.py::test_manual_watch_check_uses_the_registered_revision_once",
        f"{SCENARIOS}/test_w7_cascading_transform.py::test_watch_identifies_nested_failure_before_any_pending_sibling",
    )),
    RegressionCase("main-display-preferences-whitelist", "memory", "active_now", "S4a", "feature_enable", (
        f"{S4A}::test_display_whitelist_resolves_slots_and_temporary_overrides",
        f"{S4A}::test_display_invalid_preference_keeps_actual_sql_and_result",
        f"{S4A}::test_display_preferences_refresh_actual_model_input_on_resume",
        f"{S4A}::test_display_feature_leaves_watch_observation_and_proactive_memory_read_intact",
    )),
)

active_now = tuple(case for case in REGRESSION_MANIFEST if case.status == "active_now")
pending_by_card = tuple(case for case in REGRESSION_MANIFEST if case.status == "pending_by_card")


def count_active_passes(passed_case_ids: Collection[str]) -> int:
    """Count verified current cases by ID, regardless of any future cases in the input."""
    return sum(case.case_id in passed_case_ids for case in active_now)
