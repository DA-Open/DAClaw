"""Assignment of dates and labels to evidence, and last-window patching."""
import json
import re
from types import SimpleNamespace

import pytest

from harness.contracts import Limits, Usage
from harness.results.checkers.analysis_evidence import AnalysisEvidenceError
from harness.results.checkers.analysis_numbers import check_cell_context
from harness.runtime import context_sizes
from harness.runtime.analysis_cells import PendingReport
from harness.runtime.models import ScriptedModelAdapter, result_step, tool_step
from harness.runtime.models.base import ModelError
from harness.runtime.runner import _edit_preview
from environments.benchmarks.harness_product.demo import tool_text
from environments.benchmarks.harness_product.native_data import QUERY_REF, _project
from environments.benchmarks.harness_product.product import RecordingModel


def test_parenthesized_period_group_requires_distinct_claim_boundaries():
    text = ("Coverage (2025-01-02 to 2025-03-04): 33 visits and 22 orders at baseline (2025-01-02), "
            "and 44 visits and 55 orders at follow-up (2025-03-04).")
    for value in ("33", "22", "44", "55"):
        start = text.index(value)
        expected, wrong = ("2025-01-02", "2025-03-04") if value in ("33", "22") else ("2025-03-04", "2025-01-02")
        check_cell_context(text, start, start+2, SimpleNamespace(period=expected, column="visits"))
        with pytest.raises(AnalysisEvidenceError, match="period_mismatch"):
            check_cell_context(text, start, start+2, SimpleNamespace(period=wrong, column="visits"))
    text = "On 2025-02-03 orders 44 at baseline (2025-03-04)."
    with pytest.raises(AnalysisEvidenceError, match="period_mismatch"):
        check_cell_context(text, text.index("44"), text.index("44")+2,
                           SimpleNamespace(period="2025-03-04", column="orders"))


def test_measure_names_do_not_cross_a_completed_measure_and_unit():
    table = SimpleNamespace(projections={},
                            record=SimpleNamespace(series_numeric_columns=["load_pct", "wait_days", "service_days"]))
    ref = SimpleNamespace(period="All", column="wait_days")
    text = "Load 45% and waiting time 36 days."
    check_cell_context(text, text.index("36"), text.index("36")+2, ref, table)
    for text in ("Load 45% and service 36 days.", "Load 45% and 36 days."):
        with pytest.raises(AnalysisEvidenceError, match="metric_mismatch"):
            check_cell_context(text, text.index("36"), text.index("36")+2, ref, table)


def test_pending_edit_exposes_unbound_counts_but_not_cell_indices_or_dates():
    line = "12 depots on 2025-03-15, {{cell:q123456abc789:17:2}} orders across 6 regions."
    draft = "## Question\nOrders?\n## Answer\n" + line + "\n## Evidence\nVerified sources"
    pending = PendingReport("task", "key", draft, {1: "cell_period_mismatch"})
    entry, = pending.review_lines()
    assert entry["text"] == line and entry["uncited_columns"] == [1, line.index("6 regions") + 1]


def test_review_prioritizes_disputed_preview_rows_without_renumbering():
    rows = [f"| {i:02} |" for i in range(20)]
    errors = [{"attempted": "{{cell:q123:16:2}}"}, {"attempted": "{{cell:other:4:3}}"}]
    assert _edit_preview(rows, 18, errors, "ref", "q123") == [f"{i}: {rows[i]}" for i in (15, 16, 17)]
    assert _edit_preview(rows, 6, errors, "ref", "q123") == ["16: | 16 |"]


@pytest.mark.asyncio
@pytest.mark.parametrize("dense", [False, True], ids=["single-line", "full-answer"])
async def test_last_pending_retry_preserves_submission_window(tmp_path, dense):
    paths, refs, caps = [], [], []

    def write(content):
        return tool_step(("artifacts.write", {"name": "analysis", "content": content}))

    def draft(ctx):
        refs.extend(QUERY_REF.findall(tool_text(ctx)))
        body = "Orders on 2025-02-01: {{cell:" + refs[0] + ":0:2}}"
        if dense:
            # More uncited claims than can be corrected in the line excerpt.
            body += "".join(f"\nUnverified estimate for store {i}: {100+i} orders" for i in range(1, 15))
        return write("## Question\nOrders?\n## Answer\n" + body + "\n## Evidence\n" + refs[0])

    def repair(ctx):
        cap = model.calls[-1]["max_output_tokens"]
        caps.append(cap)
        if len(caps) == 1:
            size = context_sizes.measure(ctx.messages, ctx.tool_specs).est_tokens
            raise ModelError("no action", retryable=True, usage=Usage(model_calls=1, input_tokens=size, output_tokens=cap))
        assert ctx.remaining_budget.model_calls == 2
        if dense:
            excerpt, = [json.loads(m["content"]) for m in ctx.messages if m.get("kind") == "analysis_revision_excerpt"]
            assert "store 14: 114 orders" in excerpt["complete_draft"]
            return write("## Answer\nOrders on 2025-02-01: {{cell:" + refs[0] + ":1:2}}")
        header, = re.findall(r"\{\{repair:[a-f0-9]{16}\}\}", ctx.model_dump_json())
        return write(header + "\n1|{{cell:" + refs[0] + ":1:2}}")

    def submit(ctx):
        notes = [m["content"] for m in ctx.messages if m.get("kind") == "analysis_submission_receipts"]
        if notes:
            ids = json.JSONDecoder().raw_decode(notes[-1].split("Artifact IDs: ", 1)[1])[0]
        else:
            ids = {"analysis": re.findall(r"wrote artifact 'analysis' as (art_\w+)", tool_text(ctx))[-1]}
        return result_step("Report ready.", ids, refs)

    steps = [lambda _: tool_step(("data.connect", {"path": paths[0]["path"], "name": "visits"})),
             tool_step(("data.query", {"sql": "SELECT period, orders FROM visits ORDER BY period"})),
             draft, repair, repair, submit]
    model = RecordingModel(ScriptedModelAdapter(steps, max_output_tokens=8192), 6, (), focus_report_edits=True)
    model.reserve_long_drafts()
    root = tmp_path / "worker"
    root.mkdir()
    result = await _project(root.resolve(), model, "Report February orders.",
                            [("visits.csv", b"period,orders\n2025-01-01,18\n2025-02-01,31\n")], paths,
                            limits=Limits(max_model_calls=6, max_tool_calls=8, max_total_tokens=140_000))
    assert caps == [8192, 8192 if dense else 4096]
    assert result["verified"] and result["answer"] == "Orders on 2025-02-01: 31"
