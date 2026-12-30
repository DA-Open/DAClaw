"""A saved chart or report is evidence for the first draft, not a written analysis."""
from copy import deepcopy

import pytest

from harness.runtime import context_sizes, messages as msg
from harness.runtime.runner import _analysis_receipt_ids, _draft_context


TOOLS = [msg.CURRENT_ANALYSIS_SUBMIT_RESULT_SPEC]
CAP = 4096
Q1, Q2, Q3, CHART, REPORT = ["art_" + c * 32 for c in "123ab"]


def _round(key, name, text, **args):
    call = msg.ToolCallPart(id=key, name=name, args=args)
    return [msg.Message(role="assistant", tool_calls=[call]).to_dict(),
            msg.tool_result(key, name, "status: succeeded\n" + text)]


def _query(key, ref):
    return _round(key, "data.query", f"query_ref: {ref}\nitem | units\nx | 2")


def _history():
    return [msg.system("Analyse current data."), msg.user("Summarize current sales."),
            *_round("d", "data.connect", "prior " * 4500), *_query("s", Q1)]


@pytest.mark.parametrize("name,receipt", [("charts.render", f"chart_ref: {CHART}"),
                                          ("reports.render", f"report_ref: {REPORT}")])
def test_render_receipt_does_not_prevent_first_draft(name, receipt):
    messages = _history() + _round("c", name, receipt)
    original = deepcopy(messages)
    assert context_sizes.measure(messages, TOOLS).est_tokens > CAP
    view = _draft_context(messages, TOOLS, CAP)
    assert view and context_sizes.measure(view, TOOLS).est_tokens <= CAP
    assert view[:2] == original[:2] and messages == original
    assert [m for m in view if m["role"] in ("assistant", "tool")] == messages[-4:]
    assert _analysis_receipt_ids(view) == _analysis_receipt_ids(messages)
    assert view[-1]["kind"] == "analysis_draft_compression"


def test_keep_render_sources_and_all_selected_csv_queries_across_unrelated_turns():
    chart = _round("chart", "charts.render", f"chart_ref: {CHART}", query_ref=Q1)
    report = _round("report", "reports.render", f"report_ref: {REPORT}",
                    sections=[{"type": "chart", "chart_ref": CHART}, {"type": "table", "query_ref": Q2}])
    correction = msg.user("Use revised units.")
    csv_refs = ("art_" + "c" * 32, "art_" + "d" * 32)
    csv = [m for key, ref in zip(("csv1", "csv2"), csv_refs) for m in _query(key, ref)]
    prior = [*_history(), *chart, *_query("table", Q2), correction, *csv, *report]
    latest = _query("latest", Q3)
    messages = [*prior, *_round("noise", "data.profile", "obsolete " * 2500), *latest]
    view = _draft_context(messages, TOOLS, CAP, required_query_refs=csv_refs)
    assert view and correction in view and context_sizes.measure(view, TOOLS).est_tokens <= CAP
    assert _analysis_receipt_ids(view) == ({"chart": CHART, "report": REPORT}, [Q1, Q2, *csv_refs, Q3])
    assert [m for m in view if m["role"] in ("assistant", "tool")] == [
        m for m in [*prior[4:], *latest] if m["role"] in ("assistant", "tool")]


@pytest.mark.parametrize("conflict", ["memory", "analysis", "missing_source", "large_render", "unpaired"])
def test_compression_never_discards_required_context(conflict):
    messages = _history() + _round("chart", "charts.render", f"chart_ref: {CHART}",
                                   query_ref=Q2 if conflict == "missing_source" else Q1)
    if conflict == "memory":
        messages += _round("m", "memory.read", "not available")
    if conflict == "analysis":
        messages += _round("a", "artifacts.write", f"wrote artifact 'analysis' as {Q2} (101 bytes)")
    if conflict == "large_render":
        messages[-2]["tool_calls"][0]["args"]["title"] = "oversize " * 2000
    if conflict == "unpaired":
        del messages[-2]
    assert _draft_context(messages, TOOLS, CAP) is None


def test_missing_csv_receipt_does_not_fall_back_to_another_query():
    assert _draft_context(_history(), TOOLS, CAP, required_query_refs=(Q1, Q2)) is None


def test_truncated_revision_keeps_saved_draft_feedback_and_earlier_cited_query():
    draft = _round("w", "artifacts.write", f"wrote artifact 'analysis' as {REPORT} (101 bytes)",
                   content=f"## Answer\nCount\n## Evidence\n{Q1}")
    draft[0]["tool_calls"][0]["args"]["name"] = "analysis"
    seq = [*_history(), *_round("unused", "data.profile", "x" * 20_000), *_query("other", Q2), *draft]
    assert _draft_context(seq, TOOLS, CAP, revision_ref=REPORT) is None
    draft[-1].update(kind="analysis_draft_feedback", content=draft[-1]["content"] + "\nDraft check, Answer: issue")
    original = deepcopy(seq)
    view = _draft_context(seq, TOOLS, CAP, revision_ref=REPORT)
    assert view and seq == original
    assert _analysis_receipt_ids(view) == ({"analysis": REPORT}, [Q1, Q2])
    assert [m for m in view if m["role"] in ("assistant", "tool")] == seq[4:6] + seq[-4:]
    assert view[-1]["kind"] == "analysis_draft_compression" and "shorter" in view[-1]["content"]
    assert _draft_context(seq, TOOLS, CAP, revision_ref=CHART) is None
    del seq[4:6]  # a missing cited receipt must never be replaced with Q2
    assert _draft_context(seq, TOOLS, CAP, revision_ref=REPORT) is None


def test_older_chart_used_by_report_keeps_its_whole_batch_and_numeric_sources():
    newer_chart = "art_" + "e" * 32
    numbers = [dict(query_ref=Q2, column="units", row=0, period="day", label="total")]
    batch = _round("c1", "charts.render", f"chart_ref: {CHART}", query_ref=Q1, number_refs=numbers)
    batch[0]["tool_calls"].append(dict(id="failed", name="data.query", args={}))
    batch.append(msg.tool_result("failed", "data.query", "syntax error", is_error=True))
    sources = [*_query("q1", Q1), *_query("q2", Q2), *batch]
    seq = [msg.system("System"), msg.user("Request"), *sources, *_round("large", "data.profile", "x" * 20_000),
           *_query("q3", Q3), *_round("c2", "charts.render", f"chart_ref: {newer_chart}", query_ref=Q3),
           *_round("r", "reports.render", f"report_ref: {REPORT}", sections=[dict(type="chart", chart_ref=CHART)])]
    view = _draft_context(seq, TOOLS, CAP)
    assert view and [m for m in view if m["role"] in ("assistant", "tool")] == [*sources, *seq[-6:]]
    # The source linked only by the chart's numeric title must also fit.
    seq[5]["content"] += "x" * 20_000
    assert _draft_context(seq, TOOLS, CAP) is None
