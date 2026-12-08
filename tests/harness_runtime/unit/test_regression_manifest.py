from ..scenarios.regression_manifest import (
    BASE_REVISION,
    KNOWN_BASELINE_ISSUES,
    REGRESSION_MANIFEST,
    active_now,
    count_active_passes,
    pending_by_card,
)


def test_manifest_freezes_fifteen_distinct_targets_at_the_merge_base():
    assert BASE_REVISION == "accdc848"
    assert len(REGRESSION_MANIFEST) == len({case.case_id for case in REGRESSION_MANIFEST}) == 21
    assert len(active_now) == 21 and not pending_by_card
    da1, = [case for case in active_now if case.owner_card == "DA-1"]
    assert da1.case_id == "da-chart-report-numeric-outlet" and da1.gate_stage == "pre_gray"
    assert all(case.evidence_tests for case in active_now)
    hardened = [case for case in active_now if case.owner_card == "OPS-HARDEN"]
    assert {case.case_id for case in hardened} == {
        "postgres-atomic-version-race", "unknown-feishu-send-outcome", "revocation-artifact-export-recovery",
    }
    assert all(case.gate_stage == "pre_gray" and case.evidence_tests for case in hardened)
    feedback, = [case for case in active_now if case.owner_card == "FB-1"]
    assert feedback.case_id == "versioned-feedback-reasons-and-readback" and feedback.gate_stage == "pre_gray"
    simulation = [case for case in active_now if case.owner_card == "SIM-1"]
    assert {case.case_id for case in simulation} == {
        "three-persona-discrete-clock-replay", "real-feishu-http-receipt", "real-postgres-trajectory-export"
    }
    assert all(case.gate_stage == "pre_gray" and case.evidence_tests for case in simulation)
    assert all(case.gate_stage == "pilot_seams" for case in active_now if case.owner_card == "INT-1")
    display, = [case for case in active_now if case.owner_card == "S4a"]
    assert display.case_id == "main-display-preferences-whitelist" and display.gate_stage == "feature_enable"
    assert any(test.endswith("::test_next_watch_receives_explicit_feedback_in_actual_model_input")
               for test in feedback.evidence_tests)
    memory, = [case for case in active_now if case.owner_card == "S4b"]
    assert memory.case_id == "main-fact-and-analysis-no-stale-numbers" and memory.gate_stage == "feature_enable"
    ops = [case for case in active_now if case.owner_card == "OPS-H2"]
    assert {case.case_id for case in ops} == {"inbox-incremental-cursor", "container-default-parsing"}
    assert all(case.gate_stage == "pre_gray" for case in ops)
    transform, = [case for case in active_now if case.owner_card == "DE-1"]
    assert transform.case_id == "de-sandbox-etl-and-lineage" and transform.gate_stage == "pre_gray"
    capacity, = [case for case in active_now if case.owner_card == "CAP-2"]
    assert capacity.case_id == "capacity-concurrency-isolation" and capacity.gate_stage == "pre_gray"


def test_pass_count_excludes_pending_targets_even_if_reported_as_passing():
    pending_ids = {case.case_id for case in pending_by_card} | {"future-regression-case"}
    assert count_active_passes(pending_ids) == 0
    assert count_active_passes(pending_ids | {active_now[0].case_id}) == 1
    assert count_active_passes({case.case_id for case in REGRESSION_MANIFEST}) == 21


def test_scripted_d2_pass_does_not_change_the_real_model_baseline_failure():
    issue = KNOWN_BASELINE_ISSUES["D2"]
    assert issue["status"] == "fail"
    assert issue["scripted_status"].startswith("pass")
    assert "No baseline or Watch run" in issue["2026-12-03"]
