"""Exercise a single remaining write slot with no tools between draft and final submission."""
import json
import re

import pytest

from environments.benchmarks.harness_product.demo import tool_text
from environments.benchmarks.harness_product.native_data import QUERY_REF, _project
from environments.benchmarks.harness_product.product import RecordingModel
from harness.contracts import Limits, Usage
from harness.runtime.models import ScriptedModelAdapter, result_step, tool_step


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["correct", "repeat", "missing", "valid", "last_call", "short_tokens", "csv",
                                  "csv_change", "csv_change_bad", "csv_repeat"])
async def test_final_write_keeps_one_bounded_correction(tmp_path, mode):
    paths, refs = [], []
    limit = 4 if mode == "last_call" else 6
    sql = "SELECT depot AS period, dispatched FROM parcels ORDER BY depot"
    csv = mode.startswith("csv")
    if mode == "missing" or csv:
        sql = "SELECT depot, dispatched FROM parcels ORDER BY depot"

    def write(answer):
        body = "## Question\nDispatches?\n## Answer\n" + answer + "\n## Evidence\n" + refs[0]
        return tool_step(("artifacts.write", {"name": "analysis", "content": body}))

    def draft(ctx):
        refs.extend(QUERY_REF.findall(tool_text(ctx)))
        assert ctx.remaining_budget.tool_calls == 1
        if csv:
            assert len(refs) == 2
            return write("East<!-- da-ref: {} --> ships 31.")
        assert len(refs) == 1
        if mode == "short_tokens":
            used = ctx.remaining_budget.total_tokens - 6200
            return write("31").model_copy(update={
                "usage": Usage(model_calls=1, input_tokens=used - 500, output_tokens=500)})
        return write("{{cell:" + refs[0] + ":0:2}}" if mode == "valid" else "31")

    def correct(ctx):
        assert ctx.remaining_budget.tool_calls == 1
        assert "wrote artifact 'analysis'" not in tool_text(ctx)
        if csv:
            assert "misplaced_reference" in tool_text(ctx)
            assert all(ref in tool_text(ctx) for ref in refs)
            if mode == "csv_repeat":
                return write("West<!-- da-ref: {} --> ships 42.")
            if mode.startswith("csv_change"):
                return write("East: 32")
            return write("Dispatches are in the requested export.")
        reason = "no_same_period_cell" if mode == "missing" else "ambiguous_cell"
        assert reason in tool_text(ctx) and "line 1, column 1" in tool_text(ctx)
        return write("{{cell:" + refs[0] + ":0:2}}" if mode == "correct" else "31")

    def revise(ctx):
        assert ctx.remaining_budget.tool_calls == 1
        assert "no_same_period_cell" in tool_text(ctx)
        assert "wrote artifact 'analysis'" not in tool_text(ctx)
        return write("Dispatches are in the requested export." if mode == "csv_change" else "East: 32")

    def submit(ctx):
        notes = [m["content"] for m in ctx.messages if m.get("kind") == "analysis_submission_receipts"]
        if notes:
            saved = json.JSONDecoder().raw_decode(notes[-1].split("Artifact IDs: ", 1)[1])[0]
        else:
            ref, = re.findall(r"wrote artifact 'analysis' as (art_[a-f0-9]+)", tool_text(ctx))
            saved = {"analysis": ref}
        return result_step("Report ready.", saved, refs[:1])

    queries = [("data.query", {"sql": sql})]
    if csv:
        queries = [("data.query", {"sql": sql + direction, "full_csv": True}) for direction in ("", " DESC")]
    steps = [lambda _: tool_step(("data.connect", {"path": paths[0]["path"], "name": "parcels"})),
             tool_step(*queries), draft]
    if mode not in ("valid", "last_call", "short_tokens"):
        steps.append(correct)
    if mode.startswith("csv_change"):
        steps.append(revise)
    steps.append(submit)
    model = RecordingModel(ScriptedModelAdapter(steps, max_output_tokens=4096), limit, (), focus_report_edits=not csv)
    root = tmp_path / "worker"
    root.mkdir()
    goal = "How many parcels were dispatched in the East?"
    if csv:
        goal = ('Save output.csv with full_csv=true ordered by depot.\n'
                'CSV output schema: {"columns":["depot","dispatched"]}')
    report = await _project(root.resolve(), model, goal,
                            [("parcels.csv", b"depot,dispatched\nEast,31\nWest,42\n")], paths,
                            limits=Limits(max_model_calls=limit, max_tool_calls=2 + len(queries), max_total_tokens=140_000),
                            query_columns=("depot", "dispatched") if csv else ())
    assert [entry["tool"] for entry in report["tool_results"]] == (
        ["data.connect"] + ["data.query"] * len(queries) + ["artifacts.write"])
    assert report["task"]["usage"]["tool_calls"] == 2 + len(queries) and len(model.calls) == len(steps)
    if csv and mode not in ("csv_repeat", "csv_change_bad"):
        assert report["verified"] and report["query_component"]["query_ref"] == refs[0]
        assert report["query_component"]["csv"].splitlines() == ["depot,dispatched", "East,31", "West,42"]
    elif mode in ("valid", "correct"):
        assert report["verified"] and report["answer"] == "31"
    else:
        assert not report["verified"] and not report["answer"]
        assert report["task"]["verification"][-1]["checks"][-1]["id"] == "report_numbers"
