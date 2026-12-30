"""Check identifiers, event coordinates and literal task quotes against independent sources."""
import re
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from environments.benchmarks.harness_product.demo import tool_text
from environments.benchmarks.harness_product.native_data import QUERY_REF, _project
from environments.benchmarks.harness_product.product import RecordingModel
from harness.contracts import Limits
from harness.results.checkers.analysis_claims import restore_task_quote
from harness.results.checkers.analysis_evidence import AnalysisEvidenceError, NumberReference, QueryTable
from harness.results.checkers.analysis_numbers import verify_numbers
from harness.runtime.models import ScriptedModelAdapter, result_step, tool_step


def source(periods):
    record = SimpleNamespace(columns=["period", "delay_days", "change_pp"],
                             series_numeric_columns=["delay_days", "change_pp"], csv_ref="f", sql="")
    rows = [[p, "7", "2"] for p in periods]  # Equal measurements must not make rows interchangeable.
    tables = {key: QueryTable(key, record, rows) for key in ("alpha", "beta")}
    return SimpleNamespace(table=AsyncMock(side_effect=tables.__getitem__), use_columns=lambda *_: None,
                           valid_query_tables=AsyncMock(return_value=list(tables.values())))


def cite(scope, index, column="delay_days", ref="alpha"):
    cell = NumberReference(label="measured", query_ref=ref, row=index, period=scope, column=column)
    return ("7" if column == "delay_days" else "2") + "<!-- da-ref: " + cell.model_dump_json() + " -->"


@pytest.mark.asyncio
async def test_adjacent_measures_and_cited_windows_are_proved_not_guessed():
    e = source(["W-3", "W-1", "W1"])
    first, last = cite("W-3", 0), cite("W1", 2)
    text = f"Change (W-3 to W+1)\nDelay {first} days at W-3 and {last} days at W+1."
    assert await verify_numbers(e, text) == ["alpha"]
    assert await verify_numbers(e, cite("W-1", 1, "change_pp") + " pp at W-1.") == ["alpha"]
    with pytest.raises(AnalysisEvidenceError, match="period_mismatch"):
        await verify_numbers(source(["W1", "W+1"]), cite("W1", 0) + " days at W+1.")
    with pytest.raises(AnalysisEvidenceError, match="period_mismatch"):
        await verify_numbers(e, f"Window (W-3 to W+1)\n{first} days at W-3.\n"
                             + cite("W1", 2, "change_pp") + " pp at W+1.")
    for wrong in [text.replace("at W-3", "at W-1"), text.replace("at W+1", "at W-1"),
                  text.replace("to W+1", "to W-1"), text.replace("to W+1", "to D+1"),
                  text.replace(last, cite("W1", 2, ref="beta")), text.replace("at W+1.", "at W+1 kg."),
                  text.replace("W-3 to W+1", "W+1 to W-3"), text.splitlines()[0],
                  text + "\nVolume W-1", text + " Extra 7.", text.replace("7<!--", "6<!--", 1)]:
        with pytest.raises(AnalysisEvidenceError):
            await verify_numbers(e, wrong)


@pytest.mark.asyncio
async def test_named_window_requires_one_cited_offset_series():
    e = source(["Week -3", "Week -1", "Week +1"])
    first, last = cite("Week -3", 0), cite("Week +1", 2)
    text = f"Dispatch (Week -3 to Week +1, relative to launch)\nDelay {first} days and {last} days."
    assert await verify_numbers(e, text) == ["alpha"]
    assert await verify_numbers(e, text.replace(" to Week +1,", " – Week 1,")) == ["alpha"]
    for wrong in [
        text.replace("Week -3 to Week +1", "Week +1 to Week -3"),
        text.replace(" to Week +1,", " to Week -1,"),
        text.replace(" to Week +1,", " to Month +1,"),
        text.replace(" to Week +1,", " to W+1,"),
        text.replace(" to Week +1,", " to,"),
        text.replace(" to Week +1,", " to Week +1 kg,"),
        text.replace(" to Week +1,", " to Week +1,000,"),
        text.replace("launch)", "launch, 8 kg)"),
        text.replace("launch)", "launch"),
        text.replace(first, cite("Week -3", 0, ref="beta")),
        text.replace(last, cite("Week +1", 2, "change_pp")).replace(" days.", " pp."),
        text.replace(last, ""),
        text.replace("7<!--", "8<!--", 1),
    ]:
        with pytest.raises(AnalysisEvidenceError):
            await verify_numbers(e, wrong)
    duplicate = source(["Week -3", "Week -1", "Week +1", "Week 1"])
    with pytest.raises(AnalysisEvidenceError, match="period_mismatch"):
        await verify_numbers(duplicate, text)


@pytest.mark.asyncio
async def test_key_must_exactly_describe_one_verified_row_and_not_a_currency():
    e = source(["BAY003", "BAY009", "USD38"])
    table = ("| period | delay_days | change_pp |\n|---|---|---|\n"
             f"| BAY003 | {cite('BAY003', 0)} | {cite('BAY003', 0, 'change_pp')} |")
    assert await verify_numbers(e, table) == ["alpha"]
    for wrong in [table.replace("BAY003", "BAY009", 1), table.replace("period |", "value |"),
                  table.replace("BAY003 |", "BAY003 % |"), table.replace("BAY003 |", "BAY003 7 |"),
                  table.replace(cite("BAY003", 0), cite("BAY009", 1)),
                  table.replace(cite("BAY003", 0), cite("BAY003", 0, ref="beta")),
                  table + "\nBAY003", table.replace("BAY003", "USD38").replace('"row":0', '"row":2')]:
        with pytest.raises(AnalysisEvidenceError):
            await verify_numbers(e, wrong)


@pytest.mark.asyncio
@pytest.mark.parametrize("key", ["P073", "004017.AX", "P019.AX"])
async def test_short_code_in_measurement_table_requires_same_row_even_if_listed_elsewhere(key):
    e = source([key, "SLOT911"])
    table = "| period | delay_days |\n|---|---|\n" + f"| {key} | {cite(key, 0)} |"
    assert await verify_numbers(e, table) == ["alpha"]
    with pytest.raises(AnalysisEvidenceError, match="unverified_identifier"):
        await verify_numbers(e, table + "\n" + key)
    catalog = SimpleNamespace(columns=["part_code"], series_numeric_columns=[])
    e.valid_query_tables.return_value.append(QueryTable("catalog", catalog, [[key]]))
    assert await verify_numbers(e, f"Part {key}\n" + table) == ["alpha"]
    with pytest.raises(AnalysisEvidenceError, match="period_mismatch"):
        await verify_numbers(e, table.replace(cite(key, 0), cite("SLOT911", 1)))


@pytest.mark.asyncio
async def test_restore_only_verbatim_code_and_bounded_task_words():
    e = source(["AM"])
    goal = ("Compare the `wait_hours` above 8 hours and frequency of late arrivals exceeding 9%. "
            "Check warehouse capacity.\n\nDara delivery instructions: leave 55 slots")
    e.task = SimpleNamespace(goal=goal)
    for unit in ["hours", "weeks", "days", "kg", "percent", "minutes", "个月", "小时"]:
        with pytest.raises(AnalysisEvidenceError, match="task_condition"):
            e.task.goal = "Check 8 " + unit + " before proceeding."
            await verify_numbers(e, 'Task condition: "8 ' + unit + '"')
    e.task.goal = goal
    before = 'Task condition: "wait_hours above 8 hours"'
    assert restore_task_quote(before, goal) == 'Task condition: "`wait_hours` above 8 hours"'
    assert restore_task_quote('Task condition: "the frequency of late arrivals exceeding 9%"', goal) == (
        'Task condition: "frequency of late arrivals exceeding 9%"')
    assert restore_task_quote('Task condition: "Check warehouse capacity"', goal) == (
        'Task excerpt: "Check warehouse capacity"')
    for bad in [before.replace("above", "below"), before.replace("8", "7"),
                before.replace("hours\"", "days\""), 'Task condition: "leave 55 slots"',
                'Task condition: "8 hours"', before + " and observed 7", before.replace("wait_", "cost_")]:
        assert restore_task_quote(bad, goal) == bad
        with pytest.raises(AnalysisEvidenceError):
            await verify_numbers(e, bad)


@pytest.mark.asyncio
async def test_logistics_delivery_round_trip_with_event_axis_and_codes(tmp_path):
    paths, refs = [], []

    def write(ctx):
        text = tool_text(ctx)
        refs.extend(QUERY_REF.findall(text))
        time, lanes = re.findall(r"\{\{table:q[0-9a-f]{12}\}\}", text)
        content = ("## Question\nCompare route delays.\n## Answer\n"
                   'Task condition: "delay_days above 8 days"\nCompare service (D-2 to D+1)\n' +
                   time + "\n\nRoute results\n" + lanes + "\n## Evidence\n" + "\n".join(refs))
        return tool_step(("artifacts.write", {"name": "analysis", "content": content}))

    def submit(ctx):
        text = tool_text(ctx)
        assert "Draft check, Answer:" not in text
        saved, = re.findall(r"wrote artifact 'analysis' as (art_\w+)", text)
        return result_step("Delivery checked.", {"analysis": saved}, refs)

    sql = "SELECT {} AS period, delay_days FROM parcels ORDER BY seq"
    steps = [lambda _: tool_step(("data.connect", {"path": paths[0]["path"], "name": "parcels"})),
             tool_step(("data.query", {"sql": sql.format("window_id")}),
                       ("data.query", {"sql": sql.format("lane")})), write, submit]
    model = RecordingModel(ScriptedModelAdapter(steps, max_output_tokens=8192), 6, (), focus_report_edits=True)
    model.reserve_long_drafts()
    root = tmp_path / "worker"
    root.mkdir()
    csv = b"seq,window_id,lane,delay_days\n1,D-2,SEA001,7\n2,D-1,SEA005,9\n3,D0,SEA010,8\n4,D1,SEA012,12\n"
    result = await _project(root.resolve(), model, "Compare routes with `delay_days` above 8 days.",
                            [("parcels.csv", csv)], paths,
                            limits=Limits(max_model_calls=6, max_tool_calls=6, max_total_tokens=160_000))
    assert result["verified"] and "| D-2 | 7 |" in result["answer"] and "| SEA012 | 12 |" in result["answer"]
    assert 'Task condition: "`delay_days` above 8 days"' in result["answer"]
    assert model.calls[2]["analysis_writes"][0]["cells_bound"] == 8
