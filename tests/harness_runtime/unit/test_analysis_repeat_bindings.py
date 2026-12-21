"""Visible reuse, draft integrity and repair diagnostics for explicit references."""
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from harness.results.checkers.analysis_artifacts import bind_markdown
from harness.results.checkers.analysis_evidence import AnalysisEvidenceError, NumberReference, QueryTable
from harness.results.checkers.analysis_numbers import CitationProblem

pytestmark = pytest.mark.asyncio


def monthly():
    record = SimpleNamespace(columns=["period", "sku", "net", "unit"], series_numeric_columns=["net"],
                             csv_ref="csv", row_count_capped=False)
    rows = [["2025-01", "AC43", "1753", "USD"], ["2025-02", "AC48", "1753", "CNY"]]
    table = QueryTable("query", record, rows)
    reader = SimpleNamespace(task=SimpleNamespace(goal="Summarize revenue."),
                             table=AsyncMock(return_value=table), valid_query_tables=AsyncMock(return_value=[table]),
                             use_columns=Mock())
    return reader, NumberReference(label="net", query_ref="query", column="net", row=0, period="2025-01")


@pytest.mark.parametrize("extra,reason", [
    ("February {{net}} USD.", "period_mismatch"),
    ("Revenue {{net}} CNY.", "unit_mismatch"),
    ("SKU AC48: {{net}} USD.", "identifier_mismatch"),
    ("SKU FA99: {{net}} USD.", "identifier_mismatch"),
    ("SKU AC43: {{net}} USD.\nMargin 1753.", "ambiguous_cell"),
    ("{{net}} {{net}}", "placeholder_binding"),
    ("## Evidence\n{{net}}", "placeholder_binding"),
    ("~~~\n{{net}}\n~~~", "placeholder_binding"),
    ("<!--\n{{net}}\n-->", "placeholder_binding"),
    ("{{net}}\n" * 50, "placeholder_binding"),
])
async def test_repeat_does_not_change_the_claim_or_expand_hidden_slots(extra, reason):
    evidence, ref = monthly()
    with pytest.raises(AnalysisEvidenceError, match=reason):
        await bind_markdown(evidence, "## Answer\nJanuary {{net}} USD.\n" + extra, [ref])


@pytest.mark.parametrize("line", ["Net {{net}} USD. February was excluded.", "净额 {{net}} USD。二月未纳入。"])
async def test_following_sentence_does_not_redate_a_claim(line):
    evidence, ref = monthly()
    assert "da-ref:" in await bind_markdown(evidence, "## Answer\n" + line, [ref])


@pytest.mark.parametrize("line", [
    "Net {{net}} USD in February.", "February: net {{net}} USD. January was excluded.",
    "Net {{net}} USD vs. February.", "二月的净额为 {{net}} USD。下月未纳入。",
])
async def test_same_sentence_mismatch_remains_blocked(line):
    evidence, ref = monthly()
    with pytest.raises(AnalysisEvidenceError, match="period_mismatch"):
        await bind_markdown(evidence, "## Answer\n" + line, [ref])


@pytest.mark.parametrize("line,valid", [
    ("Using sales-812.sqlite, January {{net}} USD.", True),
    ("来源：sales-812.sqlite。January {{net}} USD.", True),
    ("Using sales-811.sqlite, January {{net}} USD.", False),
    ("Using sales-812.sqlite.extra, January {{net}} USD.", False),
    ("Using sales-812.sqlite, January {{net}} USD. Other sales 999.", False),
    ("Using sales-812.sqlite, February {{net}} USD.", False),
])
async def test_source_name_does_not_create_or_hide_a_measure(line, valid):
    evidence, ref = monthly()
    evidence.connected_filenames = AsyncMock(return_value={"sales-812.sqlite"})
    write = bind_markdown(evidence, "## Answer\n" + line, [ref])
    if valid:
        assert "sales-812.sqlite" in await write
    else:
        with pytest.raises(AnalysisEvidenceError, match="uncited_number|period_mismatch"):
            await write


async def test_question_with_a_cited_criterion_keeps_answer_scope_separate():
    evidence, ref = monthly()
    later = ref.model_copy(update={"label": "later", "row": 1, "period": "2025-02"})
    template = "## Question\nCompare January {{net}} USD?\n## Answer\nFebruary {{later}} CNY."
    report = await bind_markdown(evidence, template, [ref, later])
    assert report.count("da-ref:") == 2 and "{{" not in report
    for wrong in ("February {{net}} USD", "January {{net}} CNY", "January <!--{{net}}--> USD",
                  "January {{later}} USD", "January {{missing}} USD", "January {{net}} USD, 2468"):
        with pytest.raises(AnalysisEvidenceError):
            await bind_markdown(evidence, template.replace("January {{net}} USD", wrong), [ref, later])


async def test_column_error_and_independent_draft_problems_are_visible_together():
    evidence, ref = monthly()
    invalid = ref.model_copy(update={"label": "expense", "column": "missing"})
    template = "## Answer\nExpenses {{expense}}.\nFebruary {{net}} USD.\nScenario 123.\n{{overview}}"
    with pytest.raises(CitationProblem) as failure:
        await bind_markdown(evidence, template, [ref, invalid],
                            tables=[{"label": "overview", "query_ref": "query", "columns": ["not_found"]}])
    detail = str(failure.value) + failure.value.write_hint
    for reason in ("table_columns", "reference_column", "period_mismatch", "ambiguous_cell"):
        assert reason in detail, detail
    assert "1753" not in detail and "AC48" not in detail


@pytest.mark.parametrize("other, reason", [
    ("January {{rows.0.net}} CNY.", "unit_mismatch"),
    ("SKU AC48: {{rows.0.net}} USD.", "identifier_mismatch"),
    ("February {{rows.0.net}} USD.", "period_mismatch"),
])
async def test_displayed_table_cell_cannot_be_reused_out_of_context(other, reason):
    evidence, ref = monthly()
    template = "## Answer\nJanuary {{rows.0.net}} USD.\n{{rows}}\n" + other
    with pytest.raises(AnalysisEvidenceError, match=reason):
        await bind_markdown(evidence, template, [], tables=[{"label": "rows", "query_ref": ref.query_ref}])


async def test_reuse_does_not_repair_an_ambiguous_declaration():
    evidence, ref = monthly()
    other = ref.model_copy(update={"row": 1, "period": "2025-02"})
    with pytest.raises(CitationProblem, match="placeholder_binding"):
        await bind_markdown(evidence, "## Answer\nJanuary {{net}}.\nFebruary {{net}}.", [ref, other])


async def test_a_missing_measure_unit_does_not_allow_conflicting_scales_for_one_cell():
    evidence, ref = monthly()
    evidence.table.return_value.rows[0][-1] = ""
    good = "## Answer\nJanuary {{net}} USD.\nMonthly net {{net}} USD."
    assert (await bind_markdown(evidence, good, [ref])).count("1753<!-- da-ref:") == 2
    with pytest.raises(AnalysisEvidenceError, match="unit_mismatch"):
        await bind_markdown(evidence, good.replace("net}} USD.", "net}} CNY.", 1), [ref])


async def test_reused_value_cannot_be_joined_to_extra_digits_or_a_hidden_target():
    for suffix in ("{{net}}0", "{{net}}e3", "[read](https://example.org/{{net}})", "<!-- {{net}} -->"):
        evidence, ref = monthly()
        with pytest.raises(AnalysisEvidenceError):
            await bind_markdown(evidence, "## Answer\nJanuary {{net}}.\n" + suffix, [ref])
