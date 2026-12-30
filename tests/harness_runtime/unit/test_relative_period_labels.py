"""Relative dates in prose must refer to the cell beside them."""
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from harness.results.checkers.analysis_evidence import AnalysisEvidenceError, NumberReference, QueryTable
from harness.results.checkers.analysis_numbers import verify_numbers


@pytest.mark.asyncio
async def test_shipping_delays_use_the_adjacent_week_even_when_values_repeat():
    periods = ["Week -1", "Week +0", "Week +1", "Week 1"]
    record = SimpleNamespace(columns=["period", "delay_days"], series_numeric_columns=["delay_days"], csv_ref="f")
    table = QueryTable("route", record, [[period, "7"] for period in periods])
    evidence = SimpleNamespace(table=AsyncMock(return_value=table), use_columns=lambda *_: None,
                               valid_query_tables=AsyncMock(return_value=[table]))

    def delay(row):
        ref = NumberReference(label="delay", query_ref="route", row=row, period=periods[row], column="delay_days")
        return "7<!-- da-ref: " + ref.model_dump_json() + " --> days"

    before, at, after = delay(0), delay(1), delay(2)
    text = f"Delay was {before} at Week −1 and {at} at Week 0."
    assert await verify_numbers(evidence, text) == ["route"]
    assert await verify_numbers(evidence, f"{before} and {before} at Week −1.") == ["route"]
    assert await verify_numbers(evidence, f"{before}. Delay was {at} at Week 0.") == ["route"]
    assert await verify_numbers(evidence, f"{before} versus {at} at Week 0.") == ["route"]
    for connector in (" and ", ", ", " and transit took "):
        with pytest.raises(AnalysisEvidenceError, match="period_mismatch"):
            await verify_numbers(evidence, before + connector + at + " at Week 0.")
    for bad in (text.replace(before, after), text.replace("Week −1", "Month −1"),
                text.replace("at Week −1", "at Week −1 kg"), after + " in Week 1."):
        with pytest.raises(AnalysisEvidenceError, match="period_mismatch"):
            await verify_numbers(evidence, bad)
    for bad in (text.replace("Week −1", "Week –1"), text + "\nAt Week −1", text + " Extra 55."):
        with pytest.raises(AnalysisEvidenceError):
            await verify_numbers(evidence, bad)


@pytest.mark.asyncio
async def test_percentage_of_items_binds_only_its_adjacent_verified_offset():
    periods = ["Week -1", "Week +1", "Week 1"]
    record = SimpleNamespace(columns=["period", "late_pct"], series_numeric_columns=["late_pct"], csv_ref="f")
    table = QueryTable("route", record, [[period, "7"] for period in periods])
    evidence = SimpleNamespace(table=AsyncMock(return_value=table), use_columns=lambda *_: None,
                               valid_query_tables=AsyncMock(return_value=[table]))

    def marker(row):
        ref = NumberReference(label="late", query_ref="route", row=row, period=periods[row], column="late_pct")
        return "<!-- da-ref: " + ref.model_dump_json() + " -->"

    share = "7" + marker(0) + "%"
    for text in (share + " of parcels at Week −1.", "7%" + marker(0) + " of shipments in Week -1."):
        assert await verify_numbers(evidence, text) == ["route"]

    for text in (share + " of parcels at Week +1.", share + " of parcels at Month -1.",
                 share + " of parcels at Week -1 kg.", "7" + marker(1) + "% of parcels at Week 1.",
                 "7" + marker(1) + "% and " + share + " of parcels at Week -1."):
        with pytest.raises(AnalysisEvidenceError, match="period_mismatch"):
            await verify_numbers(evidence, text)
    for text in (share + " of parcels at Week -1 plus 44.", share + " of 44 parcels in Week -1.",
                 share + " of 7" + marker(0) + " parcels at Week -1.",
                 share + " of parcels. At Week -1.", "8" + marker(0) + "% of parcels at Week -1.",
                 "7" + marker(0) + " of parcels at Week -1."):
        with pytest.raises(AnalysisEvidenceError):
            await verify_numbers(evidence, text)


def _shipments(periods):
    record = SimpleNamespace(columns=["period", "delay_days"], series_numeric_columns=["delay_days"], csv_ref="f")
    table = QueryTable("route", record, [[period, "7"] for period in periods])
    evidence = SimpleNamespace(table=AsyncMock(return_value=table), use_columns=lambda *_: None,
                               valid_query_tables=AsyncMock(return_value=[table]))

    def delay(row):
        ref = NumberReference(label="delay", query_ref="route", row=row, period=periods[row], column="delay_days")
        return "7<!-- da-ref: " + ref.model_dump_json() + " -->"

    return evidence, delay


@pytest.mark.asyncio
async def test_described_event_uses_unique_offsets_from_one_time_axis():
    periods = ["Baseline", "T-2 weeks before departure", "T-1 week before departure", "T+1 week after departure"]
    evidence, delay = _shipments(periods)
    text = f"Delay was {delay(1)} days at T-2, {delay(2)} days at T−1 and {delay(3)} days at T+1."
    assert await verify_numbers(evidence, text) == ["route"]
    for bad in (text.replace(delay(1), delay(2)), text.replace("at T-2", "at T+2"),
                text.replace("at T-2", "at W-2"), text.replace("at T-2", "at T-2%"),
                text.replace("at T-2", "at T-2 days"), text + " T-2.", text + " 23."):
        with pytest.raises(AnalysisEvidenceError):
            await verify_numbers(evidence, bad)


@pytest.mark.parametrize("extra", [
    "T-1", "T−1 week before departure", "T-2 months before departure", "T-2 weeks before booking",
    "T-2 weeks after departure", "T-2 weeks before departure 23", "T-2 USD",
])
@pytest.mark.asyncio
async def test_ambiguous_described_event_requires_a_full_label(extra):
    periods = ["T-1 week before departure", extra]
    if extra == "T-1":
        periods += ["T-2 week after departure"]
    evidence, delay = _shipments(periods)
    with pytest.raises(AnalysisEvidenceError, match="period_mismatch"):
        await verify_numbers(evidence, f"Delay was {delay(0)} days at T-1.")


@pytest.mark.asyncio
async def test_named_window_requires_the_entire_period_from_one_row():
    label = "Shipping window (3 weeks before departure)"
    evidence, delay = _shipments([label, "Return window (3 weeks after departure)"])
    text = f"| Period | Delay | Delay |\n|---|---|---|\n| {label} | {delay(0)} | {delay(0)} |"
    assert await verify_numbers(evidence, text) == ["route"]
    for bad in (text.replace("3 weeks", "4 weeks", 1), text.replace("Shipping", "Return", 1),
                text.replace(delay(0), delay(1), 1), text + " 35.", f"{label} {delay(0)}"):
        with pytest.raises(AnalysisEvidenceError):
            await verify_numbers(evidence, bad)
    for bogus in ("Revenue (3 dollars)", "Demand (3 weeks before departure 15)", "Load (3 weeks before launch) 8%"):
        sample, value = _shipments([bogus])
        with pytest.raises(AnalysisEvidenceError):
            await verify_numbers(sample, f"| Period | Delay |\n|---|---|\n| {bogus} | {value(0)} |")


async def _period_row_check(label):
    evidence, delay = _shipments([label])
    text = f"| Period | Delay |\n|---|---|\n| {label} | {delay(0)} |"
    return await verify_numbers(evidence, text)


@pytest.mark.asyncio
async def test_declared_offsets_require_a_consistent_direction_and_a_cited_table_key():
    assert await _period_row_check("Week -3 before departure") == ["route"]
    assert await _period_row_check("Day +2 after arrival") == ["route"]
    for bad in ("Week -3 after departure", "Week +3 before departure", "Week -3 before departure 42",
                "Week -3 before departure 4%", "Week -3 EUR", "Day 0 before launch"):
        with pytest.raises(AnalysisEvidenceError):
            await _period_row_check(bad)
    evidence, delay = _shipments(["Week -3 before dispatch"])
    with pytest.raises(AnalysisEvidenceError):
        await verify_numbers(evidence, f"| Period | Delay |\n|---|---|\n| Week -3 before launch | {delay(0)} |")


@pytest.mark.parametrize("label", [
    "Week -8 to -5 before port closure", "Day +1 to +4 after arrival", "Week 0 to +4 (port closure)",
])
@pytest.mark.asyncio
async def test_described_range_is_a_period_in_its_cited_row(label):
    assert await _period_row_check(label) == ["route"]


@pytest.mark.parametrize("label", [
    "Week -5 to -8 before port closure", "Week -5 to +2 before port closure",
    "Day -2 to +4 after arrival", "Day 0 to +4 after arrival",
    "Week +4 to 0 (port closure)", "Week -8 to -5 (after port closure)",
    "Week 0 to +4 (kg)", "Day +1 to +4 USD after arrival",
    "Week -8 to -5 before port closure 35", "Week 0 to +4 (port closure 35%)",
])
@pytest.mark.asyncio
async def test_range_words_cannot_hide_a_bad_period_or_quantity(label):
    with pytest.raises(AnalysisEvidenceError):
        await _period_row_check(label)


@pytest.mark.asyncio
async def test_described_range_requires_the_exact_period_and_one_source_row():
    label = "Week -8 to -5 before port closure"
    evidence, delay = _shipments([label, label])
    text = f"| Period | Delay | Delay |\n|---|---|---|\n| {label} | {delay(0)} | {delay(0)} |"
    for bad in (text.replace("Week", "Day", 1), text.replace("-5", "-4", 1),
                text.replace("port", "depot", 1), text.replace(delay(0), delay(1), 1),
                text.replace("Period", "Route"), text.replace(delay(0), delay(0) + " plus 35", 1)):
        with pytest.raises(AnalysisEvidenceError):
            await verify_numbers(evidence, bad)
    assert await verify_numbers(evidence, text) == ["route"]


@pytest.mark.asyncio
async def test_single_cited_value_cannot_license_a_range_in_prose():
    label = "Week 0 to +4 (port closure)"
    evidence, delay = _shipments([label])
    with pytest.raises(AnalysisEvidenceError):
        await verify_numbers(evidence, f"{label} delay was {delay(0)} days.")
