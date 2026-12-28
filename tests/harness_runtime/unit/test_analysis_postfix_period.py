"""Dates attached to the later amount in a comparison must not leak from the earlier one."""
from types import SimpleNamespace

import pytest

from harness.results.checkers.analysis_evidence import AnalysisEvidenceError, NumberReference, QueryTable
from harness.results.checkers.analysis_numbers import cite_draft_amounts, verify_numbers
from harness.results.checkers.analysis_periods import ReportPeriods
from harness.runtime.analysis_cells import CellBindingError, expand_cells


REF = "art_" + "7"*32
MONTHS = ("2025-04", "2025-05", "2025-06")


class Evidence:
    def __init__(self):
        self.task = SimpleNamespace(id="t", goal="")
        record = SimpleNamespace(columns=["period", "duration_days"], series_numeric_columns=["duration_days"],
                                 csv_ref="csv")
        # Identical values make a wrong period impossible to catch by value alone.
        self.data = QueryTable(REF, record, [[month, "18"] for month in MONTHS])

    async def table(self, ref):
        assert ref == REF
        return self.data

    async def valid_query_tables(self):
        return [self.data]

    def use_columns(self, ref, columns):
        assert ref == REF and columns == ["duration_days"]


def marked(row):
    cell = NumberReference(label="n", query_ref=REF, column="duration_days", row=row, period=MONTHS[row])
    return "18<!-- da-ref: " + cell.model_dump_json() + " -->"


@pytest.mark.asyncio
@pytest.mark.parametrize("period", ["mid-2025", "Early-2024", "late-2026"])
async def test_approximate_year_needs_a_supported_period_instead_of_an_amount(period):
    with pytest.raises(AnalysisEvidenceError, match=r"line 1, column 4: \[period_mismatch\]"):
        await verify_numbers(Evidence(), f"In {period}, repairs took {marked(2)} days.")


@pytest.mark.asyncio
async def test_a_matching_negative_reading_cannot_establish_a_year():
    evidence = Evidence()
    evidence.data = QueryTable(REF, evidence.data.record, [["2034-07-13", "-2034"]])
    assert await verify_numbers(evidence, "Change: -2034 days.") == [REF]
    with pytest.raises(AnalysisEvidenceError, match="period_mismatch"):
        await verify_numbers(evidence, "The outage began in early-2034.")


@pytest.mark.asyncio
@pytest.mark.parametrize("template", [
    "{a} days in 2025-04 → {b} days in 2025-05.",
    "From {a} days in April 2025 to {b} days in May 2025.",
    "In 2025-04 the duration was {a} days versus {b} days in 2025-05.",
    "In 2025-04 the duration was {a} days. Another sample took {b} days in 2025-05.",
    "From {a} thousand in 2025-04 to {b} thousand in 2025-05, then to {c} thousand by 2025-06.",
])
async def test_later_amount_uses_its_explicit_date_and_rejects_the_previous_row(template):
    text = template.format(a=marked(0), b=marked(1), c=marked(2))
    for kwargs in ({}, {"period_at": ReportPeriods(text).at}):
        assert await verify_numbers(Evidence(), text, **kwargs) == [REF]
        wrong = template.format(a=marked(0), b=marked(0), c=marked(2))
        with pytest.raises(AnalysisEvidenceError, match="period_mismatch"):
            await verify_numbers(Evidence(), wrong, **kwargs)


@pytest.mark.asyncio
async def test_visible_suffix_controls_preview_binding_and_point_repair():
    evidence = Evidence()
    receipts = {REF: (None, SimpleNamespace(data={"citation_rows": 3}))}

    def cell(row):
        return "{{cell:" + REF + ":" + str(row) + ":2}}"

    text = cell(0) + " days in 2025-04 to " + cell(1) + " days in 2025-05."
    bound = await expand_cells(text, evidence.task, evidence, receipts, stage=True)
    assert await verify_numbers(evidence, bound) == [REF]
    with pytest.raises(CellBindingError) as err:
        await expand_cells(text.replace(cell(1), cell(0)), evidence.task, evidence, receipts, stage=True)
    assert err.value.pending.errors == {2: "cell_period_mismatch"}
    prose = marked(0) + " days in 2025-04 to 18 days in 2025-05."
    point = prose.rindex("18 days") + 1
    repaired = cite_draft_amounts(prose, {point: marked(1)})
    assert await verify_numbers(evidence, repaired) == [REF]
    with pytest.raises(AnalysisEvidenceError, match="period"):
        cite_draft_amounts(prose, {point: marked(0)})


@pytest.mark.asyncio
@pytest.mark.parametrize("text", [
    "2025-04: " + marked(1) + " days. In 2025-05 there was a new trial.",
    "2025-04: " + marked(0) + " days in 2025-05.",
    "2025-04: " + marked(1) + " days in 2025-05.",
    "2025-04: duration fell to " + marked(1) + " days in 2025-05.",
    marked(0) + " days in 2025-04 to " + marked(1) + " days in May.",
    "2025-04: " + marked(1) + " days, then a change in 2025-05.",
    "| 2025-04 |\n|---|\n| " + marked(1) + " days in 2025-05 |",
    marked(0) + " days in 2025-04 → " + marked(1) + " days in 2025-05, "
    "another measure in the same month (" + marked(0) + " → " + marked(1) + ").",
])
async def test_do_not_transfer_unrelated_dates_or_infer_a_second_undated_pair(text):
    with pytest.raises(AnalysisEvidenceError, match="period_mismatch"):
        await verify_numbers(Evidence(), text)
