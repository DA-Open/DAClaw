"""Regression coverage for authored counts, compound labels and the last editable turn."""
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
from harness.runtime.analysis_cells import CellBindingError, replace_answer
from harness.runtime.models import ScriptedModelAdapter, result_step, tool_step


def _data():
    columns = ["worker_days", "workers", "alarm_instances", "alarm_pct", "records", "event_rate", "case_cost"]
    record = SimpleNamespace(columns=["period", *columns], series_numeric_columns=columns, csv_ref="data", sql="")
    data = QueryTable("work", record, [[name, *(["7"] * len(columns))] for name in ["A", "B"]])
    return SimpleNamespace(table=AsyncMock(return_value=data), use_columns=lambda *_: None,
                           valid_query_tables=AsyncMock(return_value=[data]))


def _amount(name, row=0, unit=""):
    ref = NumberReference(label=name, query_ref="work", row=row, column=name, period=["A", "B"][row])
    return "7" + unit + "<!-- da-ref: " + ref.model_dump_json() + " -->"


@pytest.mark.asyncio
async def test_explicit_postfix_pair_requires_both_metrics_and_one_scope():
    e = _data()
    a, b = _amount("worker_days"), _amount("workers")
    correct = [f"{a} worker-days from {b} workers.", f"{b} workers and {a} worker-days.",
               f"{a} worker-days ({b} workers).", f"{a} worker-days across {b} workers."]
    for text in correct:
        assert await verify_numbers(e, text) == ["work"]
        for bad in [text.replace(a, b), text.replace(b, a), text.replace(b, _amount("workers", 1)),
                    text.replace(a, a.replace("7<!--", "8<!--"))]:
            with pytest.raises(AnalysisEvidenceError):
                await verify_numbers(e, bad)
    with pytest.raises(AnalysisEvidenceError, match="metric_mismatch"):
        await verify_numbers(e, "Workers: " + a)


@pytest.mark.asyncio
async def test_score_points_require_the_original_scale_and_the_cited_baseline():
    name = "jury_score"
    basis = _amount(name)
    line = f"Proposal (unvalidated): {name} >= 8 points based on {basis} points"

    def evidence(expr="round(avg(panel_rating), 2)", column=name):
        record = SimpleNamespace(columns=["period", column], series_numeric_columns=[column], csv_ref="data",
                                 sql=f"SELECT heat AS period, {expr} AS {column} FROM heats GROUP BY heat")
        table = QueryTable("work", record, [["A", "7"]])
        return SimpleNamespace(table=AsyncMock(return_value=table), use_columns=lambda *_: None,
                               valid_query_tables=AsyncMock(return_value=[table]))

    for sql in ("max(panel_score)", "round(avg(panel_rating), 2)", "min(CAST(jury_points AS DOUBLE))"):
        assert await verify_numbers(evidence(sql), line) == ["work"]
    assert await verify_numbers(evidence(), line.replace(" points", "")) == ["work"]
    assert await verify_numbers(evidence("avg(panel_rating)"), basis + " points.") == ["work"]
    for expr in ("count(*)", "avg(panel_pct)", "avg(rating_count)", "avg(score_pp)", "8", "avg(sales)"):
        with pytest.raises(AnalysisEvidenceError):
            await verify_numbers(evidence(expr), line)
    for bad in (line.replace("8 points", "8 percentage points"), line.replace("points", "percentage points"),
                line.replace("7<!--", "9<!--"), line.replace(">= 8", ">= 8 hours"),
                line.replace("jury_score >=", "team_score >="), line + " weekly"):
        with pytest.raises(AnalysisEvidenceError):
            await verify_numbers(evidence(), bad)
    for name2 in ("score_count", "score_pct", "pct_points", "score_pp", "amount"):
        with pytest.raises(AnalysisEvidenceError):
            await verify_numbers(evidence(column=name2), line.replace(name, name2))


@pytest.mark.asyncio
async def test_count_basis_is_not_a_duration_or_rate():
    e = _data()
    assert await verify_numbers(e, _amount("event_rate") + "%") == ["work"]
    assert await verify_numbers(e, _amount("case_cost") + " USD") == ["work"]
    name = "alarm_instances"
    proposal = "Proposal (unvalidated): alarm_instances > 9 instances based on "
    example = proposal + _amount(name) + " instances"
    assert await verify_numbers(e, example) == ["work"]
    assert await verify_numbers(e, proposal + _amount(name, unit=" instances")) == ["work"]
    for bad in [proposal + _amount(name) + " days", proposal + _amount("records") + " instances",
                proposal + "7 instances", proposal.replace("9 instances", "9 %") + _amount(name) + " %",
                proposal.replace("alarm_instances", "alarm_pct") + _amount("alarm_pct") + " instances",
                _amount(name) + " minutes", _amount(name) + " %"]:
        with pytest.raises(AnalysisEvidenceError):
            await verify_numbers(e, bad)


def test_answer_only_echo_preserves_original_section_and_line_endings():
    old = "## Question\r\nWhich routes?\r\n## Answer\r\nBefore.\r\n## Evidence\r\nSigned source.\r\n"
    edit = "## Answer\nAfter.\n\n## Evidence\nSigned source."
    assert replace_answer(old, edit) == old.replace("Before.", "After.")
    for wrong in [edit.replace("Signed", "Changed"), edit + "\nNew claims", edit + "\n## Evidence\nOther",
                  edit.replace("After.", "## Question\nHidden"), edit.replace("After.", "")]:
        with pytest.raises(CellBindingError):
            replace_answer(old, wrong)


@pytest.mark.asyncio
async def test_last_repair_has_no_read_offer_and_uses_updated_report(tmp_path):
    paths, refs = [], []

    def write(content):
        return tool_step(("artifacts.write", {"name": "analysis", "content": content}))

    def draft(ctx):
        refs.extend(QUERY_REF.findall(tool_text(ctx)))
        cell = "{{cell:" + refs[0] + ":0:2}}"
        return write("## Question\nDispatch alerts?\n## Answer\n"
                     "Proposal (unvalidated): alarm_instances > 9 days based on " + cell +
                     " instances\n## Evidence\n" + refs[0])

    def edit(ctx):
        text = ctx.model_dump_json()
        assert ctx.remaining_budget.model_calls == 2
        assert "Final edit." in text and "inspect one ref" not in text
        assert "proposal_basis" in text and "N|replacement" not in text
        excerpt, = [json.loads(m["content"]) for m in ctx.messages if m.get("kind") == "analysis_revision_excerpt"]
        line, = excerpt["lines"]
        assert line["prefix"] == "1|"
        header, = re.findall(r"\{\{revise:art_[0-9a-f]{32}\}\}", text)
        return write(header + "\n" + line["prefix"] + "Proposal (unvalidated): alarm_instances > 9 instances based on "
                     "{{cell:" + refs[0] + ":0:2}} instances")

    def submit(ctx):
        compact = next((m["content"] for m in ctx.messages if m.get("kind") == "analysis_submission_receipts"), None)
        if compact:
            saved = json.JSONDecoder().raw_decode(compact.split("Artifact IDs: ", 1)[1])[0]
        else:
            saved = {"analysis": re.findall(r"wrote artifact 'analysis' as (art_\w+)", tool_text(ctx))[-1]}
        assert [t.name for t in ctx.tool_specs] == ["submit_result"]
        return result_step("Recommendation documented.", saved, refs)

    base = tmp_path / "worker"
    base.mkdir()
    steps = [lambda _: tool_step(("data.connect", {"path": paths[0]["path"], "name": "alerts"})),
             tool_step(("data.query", {"sql": "SELECT route AS period, alarm_instances FROM alerts ORDER BY route"})),
             draft, edit, submit]
    model = RecordingModel(ScriptedModelAdapter(steps, max_output_tokens=8192), len(steps), (), focus_report_edits=True)
    model.reserve_long_drafts()
    result = await _project(base.resolve(), model, "Propose a candidate alert rule for the first route.",
                            [("alerts.csv", b"route,alarm_instances\nBlue,7\nGreen,11\n")], paths,
                            limits=Limits(max_model_calls=5, max_tool_calls=5, max_total_tokens=120_000))
    assert result["verified"] and "9 instances based on 7 instances" in result["answer"]
    assert model.calls[-2]["analysis_writes"][0]["revision_lines"] == 1
    assert len(model.calls) == 5 and result["task"]["usage"]["tool_calls"] == 4
