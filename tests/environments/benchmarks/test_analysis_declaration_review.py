"""A saved draft should surface distant errors without losing table context."""
import json
import re
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from environments.benchmarks.harness_product.demo import tool_text
from environments.benchmarks.harness_product.native_data import QUERY_REF, _project
from environments.benchmarks.harness_product.product import RecordingModel
from harness.contracts import Limits
from harness.results.checkers.analysis_artifacts import draft_number_issue
from harness.results.checkers.analysis_evidence import AnalysisEvidenceError
from harness.results.checkers.analysis_numbers import verify_numbers
from harness.runtime.models import ScriptedModelAdapter, result_step, tool_step
from tests.environments.benchmarks.test_analysis_report_checks import _cell, _evidence, _row


@pytest.mark.asyncio
async def test_named_offsets_only_identify_the_verified_row():
    for label in ("Dispatch week -8 to -5", "Launch: days +2 to +5", "Yield quarter −3 – −1"):
        text = _row(label)
        evidence = _evidence(label)
        assert await verify_numbers(evidence, text) == ["retail"]
        for wrong in (text.replace(label, label + "0", 1), _row(label, other=True),
                      text.replace("period", "cost", 1), text.replace("8<!--", "5<!--"),
                      text + "\nThe fee was " + label):
            with pytest.raises(AnalysisEvidenceError):
                await verify_numbers(evidence, wrong)
    for label in ("Pilot USD 9 to 12", "Sale 5 week -1 to 0", "Invoice day 9 USD", "Fee week 4 to 7 units"):
        with pytest.raises(AnalysisEvidenceError):
            await verify_numbers(_evidence(label), _row(label))


@pytest.mark.asyncio
async def test_review_crosses_headings_without_rechecking_or_detaching_table_rows():
    period = "Dispatch week -8 to -5"
    data = _evidence(period)
    data.task = SimpleNamespace(id="work", scope_id="scope", goal="Review throughput.")
    data.actor = object()
    data.records = SimpleNamespace(get=AsyncMock(return_value=SimpleNamespace(task_id="work", name="analysis")))
    claim = "Proposal (unvalidated): visits > 4 based on " + _cell(period, "sessions", "8")
    answer = ("\n".join(["First estimate: 99", _row(period), ""] + [""] * 15 +
                        ["### Limitations", claim, 'Task condition: "at least 9 stores"']))
    document = "## Answer\n" + answer + "\n## Evidence\nUnrelated 71."
    data.artifacts = SimpleNamespace(read=AsyncMock(return_value=SimpleNamespace(content=document.encode())))
    issue = await draft_number_issue(data, "saved")
    assert len(issue) <= 300 and "99" not in issue and "visits" not in issue
    assert re.findall(r"line (\d+),", issue) == ["1", "22", "23"]
    assert "proposal_basis" in issue and "task_condition" in issue
    assert data.table.await_count == 2
    with pytest.raises(AnalysisEvidenceError, match="line 1, column"):
        await verify_numbers(data, answer)
    assert data.table.await_count == 2  # Final verification still fails immediately.


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["alias", "trailing", "pending"])
async def test_one_author_edit_can_separate_a_given_rule_from_a_measured_mean(tmp_path, case):
    paths, refs = [], []
    condition = 'Task condition: "wait above 12 minutes"'

    def write(text):
        return tool_step(("artifacts.write", {"name": "analysis", "content": text}))

    def cell():
        return "{{cell:" + refs[0] + ":0:2}}"

    def draft(ctx):
        preview = tool_text(ctx)
        refs.extend(QUERY_REF.findall(preview))
        table, = re.findall(r"\{\{table:q[a-f0-9]{12}\}\}", preview)
        name = "mean_wait_minutes" if case == "trailing" else "wait_minutes"
        wrong = "\nFirst period mean: " + cell().replace(":2}}", ":9}}") + " minutes." if case == "pending" else ""
        return write("## Question\nQueue delays?\n## Answer\n" + condition + "\n" + table +
                     "\nProposal (unvalidated): " + name + " > 12 minutes based on " + cell() +
                     " minutes — warning only" + wrong + "\n## Evidence\n" + refs[0])

    def edit(ctx):
        text = ctx.model_dump_json()
        assert "proposal_basis" in text and "inspect one ref" not in text
        assert ("trailing" if case == "trailing" else "same column") in text
        data, = [json.loads(m["content"]) for m in ctx.messages if m.get("kind") == "analysis_revision_excerpt"]
        edit = "6|The stated cutoff applies to individual waits. The first group mean was " + cell() + " minutes."
        if case == "pending":
            header, = re.findall(r"\{\{repair:[a-f0-9]{16}\}\}", text)
            first, second = data["repair_lines"]
            assert first["declaration_issue"] == "proposal_basis" and "uncited_columns" not in first
            assert (first["line"], second["line"]) == (6, 7)
            problem, = data["bad_cells"]
            return write(header + "\nL" + edit + "\n" + str(problem["index"]) + "|" + cell())
        line, = data["lines"]
        assert (line["line"], line["action"]) == (6, "rewrite")
        assert "comparison_columns" not in line
        header, = re.findall(r"\{\{revise:art_[a-f0-9]{32}\}\}", text)
        return write(header + "\n" + edit)

    def submit(ctx):
        small = next((m["content"] for m in ctx.messages if m.get("kind") == "analysis_submission_receipts"), None)
        if small:
            saved = json.JSONDecoder().raw_decode(small.split("Artifact IDs: ", 1)[1])[0]
        else:
            saved = {"analysis": re.findall(r"wrote artifact 'analysis' as (art_\w+)", tool_text(ctx))[-1]}
        return result_step("The group means are reported.", saved, refs)

    sql = "SELECT phase AS period, avg(wait_minutes) AS mean_wait_minutes FROM queue GROUP BY 1 ORDER BY 1 DESC"
    steps = [lambda _: tool_step(("data.connect", {"path": paths[0]["path"], "name": "queue"})),
             tool_step(("data.query", {"sql": sql})), draft, edit, submit]
    model = RecordingModel(ScriptedModelAdapter(steps, max_output_tokens=8192), len(steps), (), focus_report_edits=True)
    model.reserve_long_drafts()
    source = (b"phase,wait_minutes\nDispatch week -8 to -5,14\nDispatch week -8 to -5,2\n"
              b"Dispatch week -4 to -1,11\nDispatch week -4 to -1,7\n")
    base = tmp_path / "worker"
    base.mkdir()
    result = await _project(base.resolve(), model, "Show means and discuss wait above 12 minutes by phase.",
                            [("queue.csv", source)], paths, limits=Limits(max_model_calls=5, max_tool_calls=4,
                                                                         max_total_tokens=90_000))
    assert result["verified"], result["task"]["error"]
    assert "Dispatch week -8 to -5 | 8.0" in result["answer"] and result["answer"].count(condition) == 1
    assert "first group mean was 8.0 minutes." in result["answer"]
    # Failed binding blocks a write before it becomes a tool call.
    assert len(model.calls) == 5 and result["task"]["usage"]["tool_calls"] == (3 if case == "pending" else 4)
    assert model.calls[2]["analysis_writes"][0]["saved"] is (case != "pending")
