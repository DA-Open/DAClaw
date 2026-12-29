"""Exercise scoped Answer edits through the real Worker, artifact store and final checks."""
import json
import re

import pytest

from harness.contracts import Limits, Usage
from harness.runtime.analysis_cells import CellBindingError, describe_answer, replace_lines
from harness.runtime.models import ScriptedModelAdapter, result_step, tool_step
from environments.benchmarks.harness_product.data_delivery import verified_query_ref
from environments.benchmarks.harness_product.demo import tool_text
from environments.benchmarks.harness_product.native_data import QUERY_REF, _project
from environments.benchmarks.harness_product.product import RecordingModel


def test_only_addressed_answer_lines_can_change():
    original = ("## Question\r\n~~~\r\n## Answer\r\n~~~\r\n## Answer\r\n"
                "first\r\n\r\nthird\r\n## Evidence\r\nfirst\r\n")
    assert replace_lines(original, ["3|last | with pipes", "1|new"]) == original.replace(
        "first\r\n\r\nthird", "new\r\n\r\nlast | with pipes")
    for edits in ([], ["0|value"], ["4|value"], ["3|"], ["1|a", "1|b"], ["1|## Evidence"],
                  ["1|~~~"], ["1|hidden\n## Evidence"], ["3|# New heading"]):
        with pytest.raises(CellBindingError):
            replace_lines(original, edits)


def test_counts_are_syntax_only_and_exclude_dates_and_metadata():
    text = ('## Question\nWhich of 123 jobs?\n## Answer\n2026-04-01: 31<!-- da-ref: {"row":100} --> '
            'and 8%.\n## Evidence\n98765')
    assert describe_answer(text) == {"inline_citations": 1, "unmarked_candidates": 1}


@pytest.mark.asyncio
@pytest.mark.parametrize("scenario", [
    "text", "csv", "csv_marker", "csv_period", "bad_period", "stale", "compressed", "unfixed", "two_edits",
])
async def test_revision_receipts_and_final_check(tmp_path, scenario):
    paths, sources, drafts = [], [], []
    csv = scenario.startswith("csv")
    sql = ("SELECT units FROM sales ORDER BY period" if csv else
           "SELECT period, units, units AS stock FROM sales ORDER BY period")
    if scenario == "two_edits":
        sql = 'SELECT period, units AS "units{{cell:", units AS stock FROM sales ORDER BY period'
    goal = ('Export the units using full_csv=true.\nCSV output schema: {"columns":["units"]}' if csv
            else "Report daily counts and describe the scope.")
    if scenario == "csv_period":
        goal = "Deliver the requested table with full_csv=true."
    limits = Limits(max_model_calls=8, max_tool_calls=7, max_total_tokens=180_000)
    long = scenario == "compressed"

    def save(body):
        return tool_step(("artifacts.write", {"name": "analysis", "content": body}))

    def draft(ctx):
        query, = QUERY_REF.findall(tool_text(ctx))
        sources.append(query)
        if csv:
            assert "without repeating" in tool_text(ctx)
            assert "lacks a unique period" in tool_text(ctx)
        first = "Keep this scope."
        second = "2026-01-02: 98765"
        if scenario in ("csv_marker", "csv_period"):
            marker = json.dumps(dict(label="units", query_ref=query, row=1, column="units", period="2026-01-02"))
            if scenario == "csv_marker":
                second = "**98765**"
            second += "<!-- da-ref: " + marker + " -->"
        if not csv:
            first += " 2026-01-01: {{cell:" + query + ":0:2}}"
        step = save("## Question\nDaily counts?\n## Answer\n" + first + "\n" + second +
                    "\nKeep this caveat.\n## Evidence\n" + query)
        if long:
            used = ctx.remaining_budget.total_tokens - 22_000
            return step.model_copy(update={"usage": Usage(model_calls=1, input_tokens=used-1000, output_tokens=1000)})
        return step

    def fix(ctx):
        feedback, = [m["content"] for m in ctx.messages if m.get("kind") == "analysis_draft_feedback"]
        assert "{{revise:" in feedback and "line 2" in feedback and "98765" not in feedback
        if long:
            assert any(m.get("kind") == "analysis_draft_compression" for m in ctx.messages)
        ref, = re.findall(r"wrote artifact 'analysis' as (art_[a-f0-9]+)", tool_text(ctx))
        drafts.append(ref)
        if csv:
            assert "CSV columns unchanged" in feedback and "separate citable query" not in feedback
            if scenario == "csv_period":
                assert "[reference_period_column]" in feedback and "Use a query with one period column" not in feedback
            if scenario == "csv_marker":
                assert "[misplaced_reference]" in feedback and "directly after" in feedback
            text = "See the attached table."
        else:
            date = "2026-01-01" if scenario in ("bad_period", "two_edits") else "2026-01-02"
            text = date + ": {{cell:" + sources[0] + ":1:2}}"
        if scenario == "unfixed":
            return save("{{revise:" + ref + "}}\n3|Updated caveat.")
        return save("{{revise:" + ref + "}}\n2|" + text)

    def stale(ctx):
        return save("{{revise:" + drafts[0] + "}}\n2|Another change.")

    def fix_again(ctx):
        ref = re.findall(r"wrote artifact 'analysis' as (art_[a-f0-9]+)", tool_text(ctx))[-1]
        assert ref != drafts[0]
        return save("{{revise:" + ref + "}}\n2|2026-01-02: {{cell:" + sources[0] + ":1:3}}")

    def submit(ctx):
        if scenario == "stale":
            assert any(m.get("is_error") and "latest" in m["content"] for m in ctx.messages)
        inventory = [m["content"] for m in ctx.messages if m.get("kind") == "analysis_submission_receipts"]
        if inventory:
            refs = json.JSONDecoder().raw_decode(inventory[-1].split("Artifact IDs: ", 1)[1])[0]
        else:
            writes = re.findall(r"wrote artifact 'analysis' as (art_[a-f0-9]+)", tool_text(ctx))
            assert len(writes) == (3 if scenario == "two_edits" else 2)
            refs = {"analysis": writes[-1]}
        assert refs["analysis"] != drafts[0]
        return result_step("Report ready.", refs, sources)

    steps = [lambda _: tool_step(("data.connect", {"name": "sales", "path": paths[0]["path"]}),
                                 text="old " * 12_000 if long else ""),
             tool_step(("data.query", {"sql": sql, "full_csv": csv})), draft, fix]
    if scenario == "stale":
        steps.append(stale)
    if scenario == "two_edits":
        steps.append(fix_again)
    steps.append(submit)
    if scenario in ("bad_period", "unfixed"):
        limits = limits.model_copy(update={"max_model_calls": len(steps)})
    model = RecordingModel(ScriptedModelAdapter(steps, max_output_tokens=8192), limits.max_model_calls, ())
    model.reserve_long_drafts()
    root = tmp_path / "worker"
    root.mkdir()
    data = b"period,units\n2026-01-01,12345\n2026-01-02,98765\n"
    result = await _project(root.resolve(), model, goal, [("sales.csv", data)], paths, limits=limits)
    assert result["task"]["usage"]["model_calls"] == len(steps), result["task"]["error"]
    assert result["verified"] == (scenario not in ("bad_period", "unfixed")), result["task"]["error"]
    records = [w for c in model.calls for w in c.get("analysis_writes", [])]
    assert len(records) == (3 if scenario in ("stale", "two_edits") else 2)
    if scenario == "two_edits":
        assert records[1]["review"] == "period_mismatch" and records[2]["cells_bound"] == 1
    assert records[0]["unmarked_candidates"] == int(scenario != "csv_period")
    if scenario == "csv_marker":
        assert records[0]["review"] == "misplaced_reference"
    elif scenario == "csv_period":
        assert records[0]["review"] == "reference_period_column"
    elif not csv:
        assert records[0]["review"] == "ambiguous_cell"
    assert records[0]["cells_bound"] == int(not csv)
    assert records[1]["revision_lines"] == 1
    assert records[1]["unmarked_candidates"] == int(scenario == "unfixed")
    assert not any(s in str(records) for s in ("98765", "12345", "art_", "sales", "caveat"))
    if scenario == "stale":
        assert records[-1]["rejected"] == "revision_base"
    if not result["verified"]:
        assert result["task"]["error"]["code"] == "verification_failed" and not result["answer"]
        return
    assert "Keep this scope." in result["answer"] and "Keep this caveat." in result["answer"]
    assert "{{revise:" not in result["answer"] and "{{cell:art_" not in result["answer"]
    if scenario != "two_edits":
        assert "{{cell:" not in result["answer"]
    if csv:
        assert "98765" not in result["answer"] and verified_query_ref(result["task"]) == sources[0]
    else:
        assert "12345" in result["answer"] and "98765" in result["answer"]
