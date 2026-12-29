"""Choose a saved edit from actual review feedback, not the number of syntactic candidates."""
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from harness.results.checkers.analysis_artifacts import draft_text_issue
from harness.results.checkers.analysis_evidence import QueryTable
from harness.runtime.analysis_cells import flagged_lines, redraft_view
from harness.runtime.runner import _report_edit_view


@pytest.mark.asyncio
@pytest.mark.parametrize("errors", [1, 2, 7])
async def test_saved_dispatch_report_retains_unique_period_values(errors):
    ref, saved = ("art_" + c * 32 for c in "ab")
    record = SimpleNamespace(columns=["period", "shipments"], series_numeric_columns=["shipments"])
    rows = [[f"2025-0{i}", str(20 + i)] for i in range(1, 5)]
    table = QueryTable(ref, record, rows)
    evidence = SimpleNamespace(task=SimpleNamespace(goal="Review dispatch counts."),
                               valid_query_tables=AsyncMock(return_value=[table]), use_columns=lambda *_: None)
    # Each dated amount has exactly one source. Only the undated amounts are ambiguous.
    body = "\n".join([f"{day}: {n} shipments" for day, n in rows] + ["Shipments: 22"] * errors)
    doc = f"## Question\nShipments?\n## Answer\n{body}\n## Evidence\n{ref}"
    assert redraft_view(doc)
    issue = await draft_text_issue(evidence, doc)
    lines = flagged_lines(doc, issue)
    assert list(lines) == list(range(5, 5 + min(errors, 5)))
    messages = [
        {"role": "assistant", "tool_calls": [{"id": ref, "name": "data.query"}]},
        {"role": "tool", "name": "data.query", "tool_call_id": ref, "content": "query_ref: " + ref},
        {"role": "assistant", "tool_calls": [{"id": saved, "name": "artifacts.write", "args": {"content": doc}}]},
        {"role": "tool", "name": "artifacts.write", "tool_call_id": saved, "kind": "analysis_draft_feedback",
         "content": f"ok\nwrote artifact 'analysis' as {saved} ({len(doc)} bytes)\nDraft check, Answer: {issue}"},
    ]
    run = SimpleNamespace(messages=messages, focus_report=True, pending_report=None, draft_issue_ref=saved,
                          draft_lines=lines, draft_uncited=True, report_sources={}, report_rows={})
    view = _report_edit_view(run)
    packet = json.loads(view[0]["content"])
    if errors == 1:
        assert "complete_draft" not in packet
        assert [item["line"] for item in packet["lines"]] == [5]
        assert "{{revise:" + saved + "}}" in view[1]["content"]
    else:
        assert packet["complete_draft"] == doc
