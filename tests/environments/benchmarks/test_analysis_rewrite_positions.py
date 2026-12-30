"""The stored HTML markers and visible edit tokens have different widths."""
import json
import re
from types import SimpleNamespace

import pytest

from environments.benchmarks.harness_product.demo import tool_text
from environments.benchmarks.harness_product.native_data import QUERY_REF, _project
from environments.benchmarks.harness_product.product import RecordingModel
from harness.contracts import Limits
from harness.runtime.analysis_cells import compact_line
from harness.runtime.models import ScriptedModelAdapter, result_step, tool_step
from harness.runtime.runner import _report_edit_view


def test_rewrite_candidates_use_visible_positions_without_reclassifying_scopes():
    ref, saved = ("art_" + c * 32 for c in "ab")
    sources = {ref: {"id": "q" + "a" * 12, "columns": ["period", "orders"]}}
    label = "Warehouse 137 capacity 10 items"
    marker = json.dumps(dict(query_ref=ref, row=0, column="orders", label="orders", period=label))
    cited = "7<!-- da-ref: " + marker + " -->"
    line = f"🟢 {cited} and {cited} shipped. Remaining 12, 23, 34 and 45."
    preview, positions = compact_line(line, sources)
    raw = list(positions.values())
    assert len(raw) == 4 and max(positions) < min(raw)
    msg = [
        {"role": "assistant", "tool_calls": [{"id": ref, "name": "data.query", "args": {"sql": "SELECT x"}}]},
        {"role": "tool", "tool_call_id": ref, "name": "data.query", "content": "query_ref: " + ref},
        {"role": "tool", "kind": "analysis_draft_feedback", "name": "artifacts.write",
         "content": f"status: succeeded\nwrote artifact 'analysis' as {saved} (999 bytes)\n"
                    f"Draft check, Answer: line 1, column {raw[0]}: [uncited_number:ambiguous_cell] "
                    f"Also check uncited numbers at columns {raw[1]}, {raw[2]}, {raw[3]} on this line. "
                    "Also check line 2, column 13 [uncited_number:ambiguous_cell]."},
    ]
    run = SimpleNamespace(messages=msg, focus_report=True, draft_issue_ref=saved, pending_report=None,
                          draft_lines={1: line, 2: f"| {label} | {cited} |"}, draft_uncited=True,
                          report_sources=sources, report_rows={ref: 1})
    snapshot = json.dumps(msg)
    for minimal in (False, True):
        view = _report_edit_view(run, minimal=minimal)
        first, scope = json.loads(view[0]["content"])["lines"]
        assert first["action"] == scope["action"] == "rewrite"
        assert first["text"] == preview
        found = [preview.index(str(x), preview.index("Remaining")) + 1 for x in (12, 23, 34, 45)]
        assert first["uncited_columns"] == found
        assert f'line 1, column {first["uncited_columns"][0]}:' in view[1]["content"]
        assert "Also check uncited numbers at columns" not in view[1]["content"]
        assert "uncited_columns" not in scope and "scope label" in scope["note"]
        assert "N:C|" not in view[-1]["content"]
    first_only = _report_edit_view(run, minimal=True, first_only=True)
    assert len(json.loads(first_only[0]["content"])["lines"]) == 1
    assert "line 2" not in first_only[1]["content"]
    assert json.dumps(msg) == snapshot
    msg[-1]["content"] = msg[-1]["content"].replace("ambiguous_cell", "no_same_period_cell")
    same_period = _report_edit_view(run)
    for item in json.loads(same_period[0]["content"])["lines"]:
        assert item["action"] == "rewrite" and "uncited_columns" not in item
    assert f"line 1, column {found[0]}:" in same_period[1]["content"]
    assert json.loads(same_period[0]["content"])["lines"][0]["check_at"]["from_here"].startswith("12,")

    # A code or label can be flagged before a different, point-editable amount.
    run.draft_lines = {1: f"Shipped {cited} to dock A-27, pending 12."}
    column = run.draft_lines[1].index("-27") + 1
    msg[-1]["content"] = msg[-1]["content"].partition("Answer: ")[0] + (
        f"Answer: line 1, column {column}: [uncited_number:ambiguous_cell]")
    for retry in (False, True):
        view = _report_edit_view(run, minimal=retry, first_only=retry)
        row, = json.loads(view[0]["content"])["lines"]
        assert row["action"] == "rewrite" and "uncited_columns" not in row
        assert row["check_at"]["before"].endswith("dock A")
        assert row["check_at"]["from_here"].startswith("-27")
        assert f'line 1, column {row["text"].index("-27") + 1}:' in view[1]["content"]


@pytest.mark.asyncio
async def test_rewrite_three_warehouse_lines_from_real_ambiguous_feedback(tmp_path):
    paths, refs = [], []
    limits = Limits(max_model_calls=5, max_tool_calls=4, max_total_tokens=100_000, timeout_sec=180)

    def write(text):
        return tool_step(("artifacts.write", {"name": "analysis", "content": text}))

    def line(ref, i, pending):
        return f"Station {chr(65 + i)} received " + "{{cell:" + ref + f":{i}:2" + "}} and pending " + pending

    def draft(ctx):
        ref, = QUERY_REF.findall(tool_text(ctx))
        refs.append(ref)
        text = "\n".join(line(ref, i, str(21 + i)) for i in range(3))
        return write("## Question\nWarehouse counts?\n## Answer\n" + text + "\n## Evidence\n" + ref)

    def edit(ctx):
        packet, = [json.loads(m["content"]) for m in ctx.messages if m.get("kind") == "analysis_revision_excerpt"]
        feedback, = [m["content"] for m in ctx.messages if m.get("kind") == "analysis_draft_feedback"]
        header, = re.findall(r"\{\{revise:art_[0-9a-f]{32}\}\}", feedback)
        assert len(packet["lines"]) == 3
        edits = [header]
        for i, item in enumerate(packet["lines"]):
            assert item["action"] == "rewrite" and item["line"] == i + 1
            col, = item["uncited_columns"]
            assert item["text"][col - 1:] == str(21 + i)
            assert f"line {i + 1}, column {col}" in feedback
            # Fix only the uncited value. The displayed prefix must survive verbatim.
            assert f"Station {chr(65 + i)} received {42 + i}" in json.dumps(item)
            replacement = item["text"][:col - 1] + "{{cell:" + refs[0] + f":{i}:3" + "}}"
            edits.append(f"{i + 1}|{replacement}")
        return write("\n".join(edits))

    def submit(ctx):
        saved = re.findall(r"wrote artifact 'analysis' as (art_[a-f0-9]{32})", tool_text(ctx))
        return result_step("Ready.", {"analysis": saved[-1]}, refs)

    steps = [lambda _: tool_step(("data.connect", {"path": paths[0]["path"], "name": "stock"})),
             tool_step(("data.query", {"sql": "SELECT period, received, pending FROM stock ORDER BY period"})),
             draft, edit, submit]
    model = RecordingModel(ScriptedModelAdapter(steps), len(steps), ())
    model.reserve_long_drafts()
    model.focus_report_edits = True
    root = tmp_path / "runtime"
    root.mkdir()
    result = await _project(root.resolve(), model, "Report received and pending counts per station.",
                            [("stock.csv", b"period,received,pending\nA,42,21\nB,43,22\nC,44,23\n")],
                            paths, limits=limits)
    assert result["verified"] and result["task"]["usage"]["model_calls"] == 5
    assert result["task"]["usage"]["tool_calls"] == 4
    assert model.calls[2]["analysis_writes"][0]["review"] == "ambiguous_cell"
    assert model.calls[3]["analysis_writes"][0]["revision_lines"] == 3
    assert model.calls[3]["analysis_writes"][0]["inline_citations"] == 6
    assert all(check["status"] == "passed" for check in result["task"]["verification"][-1]["checks"])
