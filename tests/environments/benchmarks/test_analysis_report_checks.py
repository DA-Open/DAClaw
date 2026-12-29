"""Keep time-window keys, count grain and thresholds distinct in authored reports."""
import json
import re
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from environments.benchmarks.harness_product.demo import tool_text
from environments.benchmarks.harness_product.native_data import QUERY_REF, _project
from environments.benchmarks.harness_product.product import RecordingModel
from harness.contracts import Limits
from harness.results.checkers.analysis_evidence import AnalysisEvidenceError, NumberReference, QueryTable
from harness.results.checkers.analysis_numbers import verify_numbers
from harness.runtime.analysis_cells import unmarked_lines
from harness.runtime.models import ScriptedModelAdapter, result_step, tool_step


def _evidence(period, values=("8", "3")):
    sql = "SELECT phase AS period, COUNT(*) AS sessions, COUNT(DISTINCT shop) AS shops FROM visits GROUP BY phase"
    record = SimpleNamespace(columns=["period", "sessions", "shops"], series_numeric_columns=["sessions", "shops"],
                             csv_ref="data", sql=sql)
    table = QueryTable("retail", record, [[period, *values], ["Other", *values]])
    return SimpleNamespace(table=AsyncMock(return_value=table), use_columns=lambda *_: None,
                           valid_query_tables=AsyncMock(return_value=[table]))


def _cell(period, column, value, row=0):
    ref = NumberReference(label=column, query_ref="retail", column=column, row=row, period=period)
    return value + "<!-- da-ref: " + ref.model_dump_json() + " -->"


def _row(period, other=False):
    first = _cell(period, "sessions", "8")
    second = _cell("Other" if other else period, "shops", "3", int(other))
    return "| period | sessions | shops |\n|---|---|---|\n" + f"| {period} | {first} | {second} |"


@pytest.mark.asyncio
async def test_named_windows_require_an_exact_axis_and_one_row():
    for label in ("Pilot: first 4 trading weeks", "Review: last 4 working days", "Launch: 4 weeks before rollout"):
        evidence = _evidence(label)
        text = _row(label)
        assert await verify_numbers(evidence, text) == ["retail"]
        for wrong in [text.replace("4", "7", 1), _row(label, other=True), text.replace("period", "value", 1),
                      text + "\nWe sold 4 weeks of service.", text.replace("8<!--", "18<!--")]:
            with pytest.raises(AnalysisEvidenceError):
                await verify_numbers(evidence, wrong)
    for label in ("Pilot: 4 parcels", "Revenue: 4 USD", "Pilot: first 4 hours of 7 records",
                  "Pilot: first 4 USD weeks", "Pilot: 4 weeks above target", "Pilot: costs 4 days"):
        with pytest.raises(AnalysisEvidenceError):
            await verify_numbers(_evidence(label), _row(label))


@pytest.mark.asyncio
async def test_physical_rows_and_unique_entities_must_have_the_right_postfix():
    for rows, shops in [("8", "3"), ("3", "3")]:
        evidence = _evidence("Pilot", (rows, shops))
        a = _cell("Pilot", "sessions", rows)
        b = _cell("Pilot", "shops", shops)
        for unit in ("observations", "rows", "records"):
            assert await verify_numbers(evidence, f"Sample: {b} shops and {a} {unit}.") == ["retail"]
            assert await verify_numbers(evidence, f"Sample: {a} {unit} across {b} shops.") == ["retail"]
            for bad in (f"Sample: {a} shops and {b} {unit}.", f"Sample: {b} {unit} across {a} shops.",
                        f"Sample: {a} {unit} across {_cell('Other', 'shops', shops, 1)} shops."):
                with pytest.raises(AnalysisEvidenceError, match="metric_mismatch"):
                    await verify_numbers(evidence, bad)


def test_candidate_hints_exclude_template_positions_but_retain_unmarked_measures():
    text = ("## Answer\n{{table:q0123456789ab:2,3}}\n"
            "| period | busy_gt18 | shops |\n|---|---|---|\n"
            "| First 4 weeks | {{cell:q0123456789ab:0:2}} | 8 |\n"
            "Demand above 35% was rare.\n## Evidence\nSource.")
    assert unmarked_lines(text) == {4: ["8"], 5: ["35"]}


@pytest.mark.asyncio
@pytest.mark.parametrize("transposed", [False, True])
async def test_retail_report_can_repair_comparisons_and_counts_in_one_turn(tmp_path, transposed):
    paths, refs = [], []
    condition = 'Task condition: "wait above 9 minutes"'
    other = 'Task condition: "load above 35%"'

    def write(text):
        return tool_step(("artifacts.write", {"name": "analysis", "content": text}))

    def cell(col):
        return "{{cell:" + refs[0] + ":0:" + str(col) + "}}"

    def draft(ctx):
        preview = tool_text(ctx)
        refs.extend(QUERY_REF.findall(preview))
        table, = re.findall(r"\{\{table:q[a-f0-9]{12}\}\}", preview)
        pair = [2, 3] if transposed else [3, 2]
        return write("## Question\nCompare visits.\n## Answer\n" + condition + "\n" + other + "\n" + table +
                     "\nWait above 9 minutes: " + cell(4) + "%.\nLoad above 35%: " + cell(5) + "%.\n" +
                     cell(pair[0]) + " shops and " + cell(pair[1]) + " records.\n## Evidence\n" + refs[0])

    def repair(ctx):
        assert ctx.remaining_budget.model_calls == 2
        data, = [json.loads(m["content"]) for m in ctx.messages if m.get("kind") == "analysis_revision_excerpt"]
        text = ctx.model_dump_json()
        assert "the stated cutoff" in text
        rows = {r["line"]: r for r in data["repair_lines" if transposed else "lines"]}
        assert set(rows) == ({7, 8, 9} if transposed else {7, 8})
        for n, value in [(7, "9"), (8, "35")]:
            assert rows[n]["comparison_columns"] == [rows[n]["text"].index(value) + 1]
        if transposed:
            header, = re.findall(r"\{\{repair:[a-f0-9]{16}\}\}", text)
            assert [(r["index"], r["code"]) for r in data["bad_cells"]] == [
                (11, "cell_metric_mismatch"), (12, "cell_metric_mismatch")]
            changes = [header, "11|" + cell(3), "12|" + cell(2)]
        else:
            header, = re.findall(r"\{\{revise:art_[a-f0-9]{32}\}\}", text)
            changes = [header]
        prefix = "L" if transposed else ""
        changes += [prefix + "7|Wait above the stated cutoff: " + cell(4) + "%.",
                    prefix + "8|Load above the stated cutoff: " + cell(5) + "%.", "+|" + condition]
        return write("\n".join(changes))

    def submit(ctx):
        small = next((m["content"] for m in ctx.messages if m.get("kind") == "analysis_submission_receipts"), None)
        if small:
            saved = json.JSONDecoder().raw_decode(small.split("Artifact IDs: ", 1)[1])[0]
        else:
            saved = {"analysis": re.findall(r"wrote artifact 'analysis' as (art_\w+)", tool_text(ctx))[-1]}
        return result_step("Visits summarized.", saved, refs)

    sql = ("SELECT phase AS period, COUNT(*) AS sessions, COUNT(DISTINCT shop) AS shops, "
           "100.0*AVG(CASE WHEN wait_min>9 THEN 1 ELSE 0 END) AS wait_pct, "
           "100.0*AVG(CASE WHEN load_pct>35 THEN 1 ELSE 0 END) AS load_pct FROM visits GROUP BY 1 ORDER BY 1")
    steps = [lambda _: tool_step(("data.connect", {"path": paths[0]["path"], "name": "visits"})),
             tool_step(("data.query", {"sql": sql})), draft, repair, submit]
    model = RecordingModel(ScriptedModelAdapter(steps, max_output_tokens=8192), len(steps), (), focus_report_edits=True)
    model.reserve_long_drafts()
    source = (b"phase,shop,wait_min,load_pct\nPilot: first 4 trading weeks,A,12,51\n"
              b"Pilot: first 4 trading weeks,A,6,13\nPilot: first 4 trading weeks,B,3,57\n"
              b"Pilot: first 4 trading weeks,B,7,41\nReview: 4 weeks after rollout,C,1,1\n")
    base = tmp_path / "worker"
    base.mkdir()
    result = await _project(base.resolve(), model, "Show wait above 9 minutes and load above 35% by phase.",
                            [("visits.csv", source)], paths, limits=Limits(max_model_calls=5, max_tool_calls=5,
                                                                          max_total_tokens=120_000))
    assert result["verified"], result["task"]["error"]
    first, = model.calls[2]["analysis_writes"]
    assert first["cells_requested"] == 12
    if transposed:
        assert not first["saved"] and first["cells_bound"] == 0
    assert "2 shops and 4 records." in result["answer"] and result["answer"].count(condition) == 1
    assert "Pilot: first 4 trading weeks | 4 | 2 | 25.0 | 75.0" in result["answer"]
    assert len(model.calls) == 5 and result["task"]["usage"]["tool_calls"] <= 5
