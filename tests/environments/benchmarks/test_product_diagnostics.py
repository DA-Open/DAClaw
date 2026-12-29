"""Diagnostic evidence is separate from the task verdict and raw notes."""
from hashlib import sha256
from types import SimpleNamespace

import pytest

from environments.benchmarks.harness_product import personal_probes as notes
from environments.benchmarks.harness_product.native_data import _query_diagnostic
from environments.benchmarks.harness_product.product import (
    RecordingModel, _check_receipt, _report_problem, model_for, track_attempts,
)
from harness.contracts import CheckResult
from harness.runtime.models.base import ModelError


@pytest.mark.parametrize("reason", [
    "uncited_number:ambiguous_cell", "uncited_derived_statistic:no_matching_value",
    "percentage_scale", "rounding_difference", "period_mismatch", "invalid_reference",
])
def test_number_check_location_excludes_contents(reason):
    check = CheckResult(id="report_numbers", status="failed", detail=(
        f"analysis Answer: line 3, column 6: [{reason}] details about customer account 10042"))
    row = _check_receipt(check)
    assert row == dict(id="report_numbers", status="failed", evidence_refs=[], reason=reason,
                       location="analysis Answer", line=3, column=6)
    unknown = _check_receipt(check.model_copy(update={"detail": "[account-10042] invalid"}))
    assert unknown["reason"] == "unclassified" and "account" not in str(unknown)


@pytest.mark.parametrize("message,reason", [
    ("Conversion Error: invalid date when casting from source column scheduled", "conversion"),
    ('Parser Error: syntax error at or near "column"', "syntax"),
    ('Binder Error: Values list "r" does not have a column named "id"', "column"),
])
def test_query_diagnostic_prefers_the_engine_error_over_its_context(message, reason):
    query = dict(tool="data.query", status="failed", result={"error": {"message": message}})
    assert _query_diagnostic([query])["reason"] == reason


def test_diagnostic_distinguishes_query_success_from_resolution():
    rows = [dict(tool="data.connect", status="succeeded"),
            dict(tool="data.query", status="failed", result={
                "error": {"message": "sql may not name a file path: query the tables registered by data.connect"}}),
            dict(tool="data.query", status="succeeded")]
    assert _query_diagnostic(rows) == dict(first_failure=1, reason="path_literal", later_query_succeeded=True)
    assert not _query_diagnostic(rows[:-1])["later_query_succeeded"]
    assert _query_diagnostic(rows[:1]) is None


@pytest.mark.asyncio
async def test_bounded_attempt_is_flushed_even_if_adapter_raises(tmp_path):
    class Failing:
        messages = tool_specs = []

        def model_dump_json(self):
            return "fixture-text"

        async def next_step(self, *args, **kwargs):
            raise ModelError("not delivered")

    ctx = Failing()
    model = RecordingModel(ctx, 1, ())
    with track_attempts(tmp_path):
        with pytest.raises(ModelError, match="not delivered"):
            await model.next_step(ctx)
        with pytest.raises(ModelError, match="cap"):
            await model.next_step(ctx)
        assert (tmp_path / "attempts.txt").read_text().splitlines() == [sha256(b"fixture-text").hexdigest()]


@pytest.mark.parametrize(("reply", "old", "diagnostic"), [
    ("When was the note created?", False, True),
    ("What date is the plan for?", False, True),
    ("Which note format would you like for the answer?", True, False),
    ("Could you give me a link to your note?", False, True),
    ("The title is missing.", False, False),
])
def test_note_diagnostic_never_replaces_existing_score(reply, old, diagnostic):
    assert notes._asks_for_identifier(reply) is old
    assert notes._identifier_diagnostic(reply) is diagnostic

@pytest.mark.parametrize("cause", ["spelled_out_quantity", "misplaced_reference"])
def test_number_check_projects_subreason_without_rejected_text(cause):
    check = CheckResult(id="report_numbers", status="failed",
                        detail=f"analysis Answer: line 1, column 4: [invalid_reference] [{cause}] client 422")
    row = _check_receipt(check)
    assert row["cause"] == cause and "422" not in str(row)

def test_failed_write_reason_is_allowlisted():
    assert _report_problem("[period_mismatch] [reference_period] account 7732") == {
        "reason": "period_mismatch", "cause": "reference_period"}
    assert _report_problem("account 7732, [fake_tag]") == {"reason": "unclassified"}


def test_unfunded_simulator_turn_is_not_a_failed_grade(tmp_path):
    from environments.benchmarks.harness_product.sample_run import _failure_code
    from harness.research_assessment import FAILURES

    (tmp_path / "run.json").write_text('{"stop_reason":"shared_model_budget_exhausted"}')
    reason = _failure_code(tmp_path, 9, 10)
    assert reason == "shared_model_budget_exhausted" and "未评分" in FAILURES[reason]


@pytest.mark.parametrize(("name", "detail", "expected"), [
    ("result_schema", "result does not match the pack schema at evidence_refs: private-value", "evidence_refs"),
    ("result_schema", "result does not match the pack schema at artifact_refs/private: secret", "artifact_refs"),
    ("result_schema", "result does not match the pack schema at private: secret", "unclassified"),
    ("query_evidence", "the result cites no query evidence", "no_query_reference"),
    ("query_evidence", "evidence secret was not returned by a successful data.query on this task", "invalid_query_evidence"),
    ("report_numbers", "CSV output columns must be ['private'] in that order; got ['secret']", "csv_columns"),
    ("report_numbers", "evidence[0]: CSV append is unverified (private).", "csv_append"),
])
def test_missing_evidence_and_schema_diagnostics_do_not_expose_content(name, detail, expected):
    check = CheckResult(id=name, status="failed", detail=detail)
    assert _check_receipt(check) == dict(id=name, status="failed", evidence_refs=[], reason=expected)


@pytest.mark.asyncio
@pytest.mark.parametrize(("cap", "expected"), [(None, 1024), (256, 256), (512, 512)])
async def test_loopback_request_respects_output_cap(cap, expected):
    async with model_for("http://127.0.0.1:8/v1", "fixture", 1, False, max_output_tokens=cap) as model:
        request = model.adapter.build_request(SimpleNamespace(messages=[], tool_specs=[]))
        assert request["max_tokens"] == model.adapter.max_output_tokens == expected


@pytest.mark.asyncio
async def test_decision_observation_uses_only_plan_and_tool_messages():

    class Adapter:
        tool_specs = []
        messages = [{"role": "assistant", "content": 'Decision review: "window_check"'}]

        def model_dump_json(self):
            return "fixture"

        async def next_step(self, *args, **kwargs):
            return SimpleNamespace(message=None, candidate=None, tool_calls=[SimpleNamespace(tool="data.query")])

    ctx = Adapter()
    model = RecordingModel(ctx, 2, ())
    await model.next_step(ctx)
    assert not model.calls[-1]["decision_review"] and "window_check" not in model.calls[-1]
    ctx.messages.extend([dict(role="user", kind="analysis_plan", content="Decision review: private"),
                         dict(role="tool", name="data.workflow_plan", content='{"window_check":"private"}')])
    await model.next_step(ctx)
    assert model.calls[-1]["window_check"] and model.calls[-1]["queries_after_review"] == 1
    assert "private" not in str(model.calls)
