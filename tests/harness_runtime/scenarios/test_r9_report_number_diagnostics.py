"""Exercise figure detection with synthetic data and the actual verification/repair path."""
import json
from types import SimpleNamespace

import pytest

from environments.benchmarks.harness_product.product import _check_receipt
from harness.contracts import CheckResult, TaskStatus, VerificationStatus
from harness.results.checkers.analysis_evidence import AnalysisEvidenceError, NumberReference, QueryTable
from harness.results.checkers.analysis_numbers import fill_numbers, verify_numbers
from harness.runtime.models import result_step, tool_step
from harness.tools.connectors.data import _citation_guide

from .test_analysis_output_contracts import run_analysis
from .test_data_analysis_end_to_end import query_refs, written_artifact


@pytest.fixture
def evidence():
    record = SimpleNamespace(columns=["period", "opaque_identifier", "opaque_name", "reading"],
                             series_numeric_columns=["reading"], csv_ref="art_authorized_fixture")
    table = QueryTable("local_query", record, [["2025-04-15", "QR-773", "三元里", "12.345"],
                                              ["2025-04-16", "ZZ-401", "Sample 43 kg", "0.25"]])

    class Evidence:
        async def table(self, ref):
            if ref != table.ref:
                raise AnalysisEvidenceError("raw fixture error")
            return table

        async def valid_query_tables(self):
            return [table]

        def use_columns(self, ref, columns):
            assert ref == table.ref
            assert columns == ["reading"]

    return Evidence()


def reference(**updates):
    return NumberReference.model_validate(
        {"label": "reading", "query_ref": "local_query", "column": "reading", "row": 0, "period": "2025-04-15"} | updates
    )


def marker(**updates):
    return f"<!-- da-ref: {reference(**updates).model_dump_json()} -->"


@pytest.mark.asyncio
@pytest.mark.parametrize("variant", ["plain_unit", "china_date", "english_date", "english_day_first",
                                     "identifiers", "numbered_list", "headings", "leading_decimal"])
async def test_report_counting_keeps_numeric_claims_alongside_metadata(evidence, variant):
    valid = {
        "plain_unit": "Sensor: 12.345 kg" + marker(),
        "china_date": "2025年4月15日读数是12.345千克" + marker(),
        "english_date": "On April 15, 2025, mass was 12.345 kg" + marker(),
        "english_day_first": "On 15 April 2025, mass was 12.345" + marker() + " kg.",
        "identifiers": "Device ID QR-773；地区“三元里”。日读数 12.345" + marker(),
        "numbered_list": "7. Daily reading was 12.345" + marker(),
        "headings": "Section 2.1 reports a reading of 12.345" + marker(),
        "leading_decimal": ".25 percent" + marker(row=1, period="2025-04-16"),
    }
    assert await verify_numbers(evidence, valid[variant]) == ["local_query"]


@pytest.mark.asyncio
@pytest.mark.parametrize(("case", "coarse", "specific"), [
    ("spelled", "invalid_reference", "spelled_out_quantity"),
    ("after_emphasis", "invalid_reference", "misplaced_reference"),
    ("missing_delimiter", "invalid_reference", "misplaced_reference"),
    ("unknown_field", "invalid_reference", "Invalid da-ref JSON"),
    ("foreign_receipt", "invalid_reference", "query_evidence_unavailable"),
    ("wrong_column", "invalid_reference", "reference_column"),
    ("wrong_date", "period_mismatch", "stated date"),
    ("wrong_precision", "rounding_difference", "displayed precision"),
    ("wrong_percent", "percentage_scale", "stated percentage unit"),
    ("unverified_claim", "uncited_number:ambiguous_cell", "exactly one"),
    ("unknown_id", "uncited_number:ambiguous_cell", "exactly one"),
    ("code_with_quantity_unit", "uncited_number:ambiguous_cell", "exactly one"),
    ("invalid_date", "uncited_number:ambiguous_cell", "exactly one"),
    ("numeric_text_as_label", "uncited_number:ambiguous_cell", "exactly one"),
])
async def test_checker_returns_redacted_reason_and_position(evidence, case, coarse, specific):
    statements = {
        "spelled": "共支出二十二元。",
        "after_emphasis": "**12.345 kg**" + marker(),
        "missing_delimiter": "12.345 " + marker().replace("da-ref:", "da-ref"),
        "unknown_field": "12.345 " + marker().replace("} -->", ',"private_injected_field":"hidden"} -->'),
        "foreign_receipt": "12.345 " + marker(query_ref="private_receipt"),
        "wrong_column": "12.345 " + marker(column="opaque_name"),
        "wrong_date": "On April 16, 2025, mass was 12.345 " + marker(),
        "wrong_precision": "12.3 kg " + marker(),
        "wrong_percent": "25 percent " + marker(row=1, period="2025-04-16"),
        "unverified_claim": "Device ID QR-773；地区“三元里”：读数为 86 kg。",
        "unknown_id": "Device ID RM-848",
        "code_with_quantity_unit": "Device ID QR-773 kg",
        "invalid_date": "On 2025-04-31, mass was 12.345" + marker(),
        "numeric_text_as_label": '产品“Sample 43 kg”。',
    }
    with pytest.raises(AnalysisEvidenceError) as failure:
        await verify_numbers(evidence, statements[case])
    detail = str(failure.value)
    assert specific in detail
    assert all(secret not in detail for secret in ("private_injected_field", "private_receipt", "opaque_name", "二十二元"))
    public = _check_receipt(CheckResult(id="report_numbers", status=VerificationStatus.FAILED,
                                        detail="analysis Answer: " + detail))
    cause = {"cause": specific} if specific in {
        "spelled_out_quantity", "misplaced_reference", "query_evidence_unavailable", "reference_column"
    } else {}
    assert public == {"id": "report_numbers", "status": "failed", "evidence_refs": [], "reason": coarse,
                      "location": "analysis Answer", "line": 1, "column": public["column"], **cause}


@pytest.mark.asyncio
async def test_html_placeholder_uses_the_exact_cell_and_preserves_unit(evidence):
    displayed, refs = await fill_numbers(evidence, "Reading: {{reading}} kg", [reference()])
    assert displayed == "Reading: 12.345 kg"
    assert refs == ["local_query"]


def test_preview_citation_coordinates_preserve_schema_and_limit():
    columns = ["period", "quantity", "group", "measure"]
    hint = _citation_guide(columns, ["quantity", "measure"], 700, 3)
    assert "rows 0–2" in hint and "columns (1-based): 2, 4." in hint
    assert "quantity" not in hint and "measure" not in hint
    assert "row 0." in _citation_guide(columns, ["quantity", "measure"], 1, 8)
    assert not _citation_guide(columns, ["quantity"], 1, 8)
    assert not _citation_guide(columns, ["quantity"], 0, 8)
    assert not _citation_guide(["tag", "amount"], ["amount"], 2, 8)
    assert not _citation_guide(["period", "x", "x"], ["x"], 2, 8)


@pytest.mark.asyncio
async def test_ambiguous_values_only_locate_other_literals_without_citing_for_the_author(evidence):
    # Only one cell contains 12.345, but two cells are eligible for this month.
    line = "2025-04: 12.345 / 0.25, 12.345" + marker() + ", 73 kg."
    with pytest.raises(AnalysisEvidenceError, match="uncited_number:ambiguous_cell") as problem:
        await verify_numbers(evidence, line)
    detail = str(problem.value)
    assert f"column {line.index('12.345') + 1}:" in detail
    assert f"columns {line.index('0.25') + 1}, {line.index('73 kg') + 1} on this line." in detail
    assert len("analysis Answer: " + detail) <= 300
    assert all(item not in detail for item in ("12.345", "0.25", "73 kg", "local_query", "reading", "QR-773"))
    assert await verify_numbers(evidence, "2025-04-15: 12.345") == ["local_query"]
    with pytest.raises(AnalysisEvidenceError, match="no_matching_value"):
        await verify_numbers(evidence, "2025-04-15: 0.25")
    with pytest.raises(AnalysisEvidenceError, match="value_mismatch"):
        await verify_numbers(evidence, "12.345" + marker(row=1, period="2025-04-16"))


@pytest.mark.asyncio
async def test_missing_period_requires_evidence_and_discloses_no_values(evidence):
    with pytest.raises(AnalysisEvidenceError, match="no_same_period_cell") as issue:
        await verify_numbers(evidence, "2025-05-15: 12.345")
    tip = str(issue.value)
    assert "one period column" in tip and "same-period evidence" in tip
    assert not any(x in tip for x in ("12.345", "2025", "local_query", "reading"))
    assert len("analysis Answer: " + tip) <= 300
    assert await verify_numbers(evidence, "2025-04-15: 12.345" + marker()) == ["local_query"]


def _submit(ctx):
    return result_step("Analysis ready.", {"analysis": written_artifact(ctx)}, query_refs(ctx))


@pytest.mark.asyncio
@pytest.mark.parametrize("budget", [4, 6])
async def test_reference_placement_repair_stays_within_fixed_budget(tmp_path, budget):
    seed = tmp_path / "readings.csv"
    seed.write_bytes(b"period,value\n2025-04-15,12.345\n")

    def write(ctx, *, repaired=False):
        ref, = query_refs(ctx)
        comment = marker(query_ref=ref, column="value")
        answer = f"12.345 kg{comment}" if repaired else f"**12.345 kg**{comment}"
        body = f"## Question\nVerify the reading.\n## Answer\n{answer}\n## Evidence\n{ref}"
        return tool_step(("artifacts.write", {"name": "analysis", "media_type": "text/markdown", "content": body}))

    def repair(ctx):
        detail, = [m["content"] for m in ctx.messages if m.get("kind") == "analysis_preflight"]
        assert "analysis Answer: line 1" in detail and "misplaced_reference" in detail
        assert "12.345" not in detail
        return write(ctx, repaired=True)

    script = [tool_step(("data.connect", {"path": str(seed), "name": "readings"})),
              tool_step(("data.query", {"sql": "SELECT period, value FROM readings"})), write, _submit]
    if budget == 6:
        script.extend([repair, _submit])
    task, verdict, _ = await run_analysis(tmp_path, seed, script, goal="Verify the reading.",
                                           required=["analysis"], model_calls=budget)
    check = next(row for row in verdict.checks if row.id == "report_numbers")
    assert task.usage.model_calls == budget
    if budget == 4:
        assert task.status is TaskStatus.FAILED and "misplaced_reference" in check.detail
    else:
        assert task.status is TaskStatus.SUCCEEDED
        assert check.status is VerificationStatus.PASSED


@pytest.mark.asyncio
@pytest.mark.parametrize("budget", [4, 6])
async def test_multiple_amounts_require_explicit_cells_and_a_real_repair(tmp_path, budget):
    seed = tmp_path / "readings.csv"
    seed.write_bytes(b"period,value,counted\n2025-04-15,12.345,27\n")

    def write(ctx, *, fixed=False):
        ref, = query_refs(ctx)
        assert any("Numeric columns (1-based): 2, 3." in m.get("content", "")
                   for m in ctx.messages if m.get("role") == "tool")
        answer = "Reading 12.345 kg, count 27."
        if fixed:
            detail, = [m["content"] for m in ctx.messages if m.get("kind") == "analysis_preflight"]
            assert "analysis Answer: line 1, column 9" in detail
            assert "uncited_number:ambiguous_cell" in detail
            assert f"columns {answer.index('27') + 1} on this line" in detail
            assert "12.345" not in detail
            answer = ("Reading 12.345" + marker(query_ref=ref, column="value")
                      + " kg, count 27" + marker(query_ref=ref, column="counted", label="count") + ".")
        body = f"## Question\nReview readings.\n## Answer\n{answer}\n## Evidence\n{ref}"
        return tool_step(("artifacts.write", {"name": "analysis", "media_type": "text/markdown", "content": body}))

    script = [tool_step(("data.connect", {"path": str(seed), "name": "readings"})),
              tool_step(("data.query", {"sql": "SELECT period, value, counted FROM readings"})), write, _submit]
    if budget == 6:
        script.extend([lambda ctx: write(ctx, fixed=True), _submit])
    task, verdict, _ = await run_analysis(tmp_path, seed, script, goal="Report the reading and count.",
                                         required=["analysis"], model_calls=budget)
    check = next(row for row in verdict.checks if row.id == "report_numbers")
    assert task.usage.model_calls == budget
    if budget == 4:
        assert task.status is TaskStatus.FAILED and "ambiguous_cell" in check.detail
    else:
        assert task.status is TaskStatus.SUCCEEDED and check.status is VerificationStatus.PASSED


@pytest.mark.asyncio
async def test_modal_may_does_not_impose_or_replace_a_citation_month(evidence):
    measure = "12.345" + marker()
    await verify_numbers(evidence, f"Reading {measure}. The gap may be seasonal.")
    await verify_numbers(evidence, f"In April the difference may reflect noise. Reading {measure}.")
    for text in ("In May", "in may have changed", "May 2025", "On 15 may 2025", "In June this may be noise"):
        with pytest.raises(AnalysisEvidenceError, match="period_mismatch"):
            await verify_numbers(evidence, f"{text}: {measure}.")


def test_table_repair_diagnostics_keep_only_codes():
    for code in ("table_label", "table_columns", "table_size"):
        result = _check_receipt(CheckResult(id="report_numbers", status=VerificationStatus.FAILED,
                                            detail=f"[{code}] sensitive table contents"))
        assert result["reason"] == code and "sensitive" not in str(result)


@pytest.mark.asyncio
async def test_period_repair_suggests_indices_without_copying_values(evidence):
    from harness.results.checkers.analysis_numbers import CitationProblem

    prefix = "On April 16, 2025, mass was "
    with pytest.raises(CitationProblem) as problem:
        await verify_numbers(evidence, prefix + "12.345" + marker())
    assert "period_mismatch" in str(problem.value) and "indices [1]" in problem.value.write_hint
    assert "0.25" not in problem.value.write_hint and "12.345" not in str(problem.value)
    correct = marker(row=1, period="2025-04-16")
    assert await verify_numbers(evidence, prefix + "0.25" + correct) == ["local_query"]
    with pytest.raises(AnalysisEvidenceError):
        await verify_numbers(evidence, prefix + "12.345" + correct)
