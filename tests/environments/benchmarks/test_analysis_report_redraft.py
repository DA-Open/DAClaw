"""Report-level revisions and independently cited arithmetic in ordinary analysis tasks."""
import json
import re
from types import SimpleNamespace

import pytest

from environments.benchmarks.harness_product.dacomp_diagnostics import DraftTrace, _rejected
from environments.benchmarks.harness_product.demo import tool_text
from environments.benchmarks.harness_product.native_data import QUERY_REF, _project
from environments.benchmarks.harness_product.product import RecordingModel
from harness.contracts import Limits
from harness.results.checkers.analysis_evidence import AnalysisEvidenceError, NumberReference, QueryTable
from harness.results.checkers.analysis_numbers import check_cell_context
from harness.runtime.analysis_cells import CellBindingError, PendingReport, redraft_view, replace_answer
from harness.runtime.models import ScriptedModelAdapter, result_step, tool_step


def _equation(values, last="visits", op="×", row=0):
    cols = ["period", "stores", "days", "visits"]
    rid = "art_" + "c"*32
    table = QueryTable(rid, SimpleNamespace(columns=cols, series_numeric_columns=cols[1:], sql=""),
                       [("West", *values), ("East", *values)])
    line = ""
    for i, name in enumerate(cols[1:]):
        ref = NumberReference(query_ref=rid, row=(row if i == 1 else 0), label=name, column=name,
                              period=("East" if row and i == 1 else "West"))
        offset = len(line)
        line += values[i] + "<!-- da-ref: " + ref.model_dump_json() + " -->"
        line += (" stores " + op + " ", " days = ", " " + last)[i]
    check_cell_context(line, offset, offset + len(values[-1]), ref, table)


def test_exact_arithmetic_separates_operand_labels_but_still_checks_each_column():
    _equation(["4", "8", "32"])
    _equation(["0.2", "0.1", "0.3"], op="+")
    for options in (dict(last="stores"), dict(row=1), dict(op="minus")):
        with pytest.raises(AnalysisEvidenceError, match="metric_mismatch"):
            _equation(["4", "8", "32"], **options)
    with pytest.raises(AnalysisEvidenceError, match="does not balance"):
        _equation(["4", "8", "33"])


def test_only_complete_unmixed_reports_can_follow_the_current_nonce():
    original = "## Question\nSales?\n## Answer\nUnusable {{cell:bad}}.\n## Evidence\nSource"
    pending = PendingReport("task", "nonce", original, {1: "cell_format"})
    new = "# Title\n## Question\nSales?\n## Answer\nCoverage varies.\n## Evidence\nSource"
    assert pending.repair("task", pending.header + "\n\n" + new) == new
    for invalid in [new.replace("## Evidence", "Sources"), "L1|Alternative\n"+new,
                    new.replace("Coverage varies.", "3|Also edit this."), new.replace("## Question", "Topic")]:
        with pytest.raises(CellBindingError):
            pending.repair("task", pending.header + "\n" + invalid)
    for task, header in [("alien", pending.header), ("task", "{{repair:other}}")]:
        with pytest.raises(CellBindingError):
            pending.repair(task, header + "\n" + new)


def test_redraft_cannot_overwrite_question_or_evidence():
    doc = "## Question\r\nSales?\r\n## Answer\r\nA 3\r\nB 4\r\nC 5\r\nD 6\r\n## Evidence\r\nKeep.\r\n"
    assert redraft_view(doc) == doc
    assert redraft_view(doc.replace("D 6", "D")) is None
    assert redraft_view(doc + "x"*17_000) is None
    updated = replace_answer(doc, "## Answer\n### Summary\nSales increased.")
    assert updated == doc.replace("A 3\r\nB 4\r\nC 5\r\nD 6", "### Summary\nSales increased.")
    for fragment in ("## Answer", "L1|Hidden", "## Answer\nText\n## Evidence\nModified",
                     "## Answer\nText\n### Evidence\nHidden", "## Answer\nText\n~~~\n", "## Answer\n## Question"):
        with pytest.raises(CellBindingError):
            replace_answer(doc, fragment)


def test_separate_list_items_do_not_backdate_a_previous_count():
    ref = SimpleNamespace(period="All", column="sites")
    for suffix, ok in [(". (b) A different audit ran in June 2025.", True),
                       (". (d) In June 2025.", False), (" in June 2025. (b) Other work.", False),
                       (", (b) in June 2025.", False)]:
        line = "Coverage. (a) We observed 8 sites" + suffix
        if ok:
            check_cell_context(line, line.index("8"), line.index("8")+1, ref)
        else:
            with pytest.raises(AnalysisEvidenceError, match="period_mismatch"):
                check_cell_context(line, line.index("8"), line.index("8")+1, ref)
    line = "June 2025. (a) Sample. (b) We observed 8 sites."
    with pytest.raises(AnalysisEvidenceError, match="period_mismatch"):
        check_cell_context(line, line.index("8"), line.index("8")+1, ref)


def test_full_report_keeps_only_valid_explicit_declaration_prefixes():
    original = "## Question\nBatches?\n## Answer\nStatus.\n## Evidence\n{{cell:bad}}"
    pending = PendingReport("t", "nonce", original, {1: "cell_format"})
    assert pending.needs_document() and redraft_view(original, outside=True) == original
    updated = ('## Question\nBatches?\n## Answer\nStatus.\n+|Task condition: "more than 14 batches"\n'
               '## Evidence\nDeclared criterion.')
    patch = pending.header + "\n" + updated
    goal = "Check orders with more than 14 batches."
    assert pending.repair("t", patch, goal=goal) == updated.replace("+|", "")
    with pytest.raises(CellBindingError):
        pending.repair("t", patch.replace("14", "15"), goal=goal)
    dense = original.replace("Status.", "Line 11, 12 and 13.\nLine 14, 15 and 16.")
    assert redraft_view(dense) == dense


@pytest.mark.asyncio
async def test_saved_edit_replay_preserves_table_and_revision_errors():
    base = "art_" + "b" * 32
    data = dict(task="t", goal="Report stock by store.", tables={})
    token = "{{table:qabcdef012345}}"
    draft = dict(base=base, editable=[1], sources=[], queries=[], points=[])
    for text in ("1|Stock: " + token, "{{revise:" + base + "}}\n1|" + token):
        assert await _rejected(data, dict(draft, attempt=text)) == {"code": "cell_format", "bad_cells": []}
    assert await _rejected(data, dict(draft, attempt="1|Stock unavailable.")) is None
    assert (await _rejected(data, dict(draft, attempt="2|" + token)))["code"] == "revision_hidden"
    stale = "{{revise:art_" + "c" * 32 + "}}\n1|" + token
    assert (await _rejected(data, dict(draft, attempt=stale)))["code"] == "revision_base"
    full = dict(draft, editable=None, base=None, attempt="## Answer\n" + token)
    assert (await _rejected(data, full))["code"] == "cell_preview"


@pytest.mark.asyncio
async def test_rejected_line_edit_replays_from_original_pending_scope(tmp_path):
    trace = DraftTrace(tmp_path)
    text = "## Question\nBuckets?\n## Answer\nBad {{cell:unknown}}.\n## Evidence\nKeep."
    pending = PendingReport("t", "nonce", text, {1: "cell_format"})
    trace.turns = [{"turn": 2}]
    stats = dict(rejected="revision_format")
    arg = pending.header + "\nL1|## Evidence"
    trace.write("t", stats, arg, [])
    trace.rejected(stats, arg, None, None, {}, pending=pending)
    first = dict(turn=1, stats={"bad_cells": [{"index": 1, "code": "cell_format"}]}, attempt=text)
    data = {"task": "t", "drafts": [first, *trace.drafts]}
    assert await _rejected(data, trace.drafts[0]) == {"code": "revision_format", "bad_cells": []}


@pytest.mark.asyncio
@pytest.mark.parametrize("pending", [False, True, "evidence", "repaired"])
async def test_fix_several_uncited_claims_in_one_author_call(tmp_path, pending):
    paths, refs = [], []

    def write(body):
        return tool_step(("artifacts.write", {"name": "analysis", "content": body}))

    def draft(ctx):
        refs.extend(QUERY_REF.findall(tool_text(ctx)))
        if pending == "evidence":
            return write("## Question\nWarehouse coverage?\n## Answer\nSamples: 32\n## Evidence\n"
                         + refs[0] + " {{cell:" + refs[0] + ":0:9}}")
        cell = "{{cell:" + refs[0] + ":0:" + ("9" if pending else "2") + "}}"
        if pending == "repaired":
            return write("## Question\nWarehouse coverage?\n## Answer\nSites: " + cell + "\n## Evidence\n" + refs[0])
        return write("## Question\nWarehouse coverage?\n## Answer\nObserved sites: " + cell +
                     "\nSites: 4\nDays: 8\nVisits: 32\nSamples: 32\n## Evidence\n" + refs[0])

    def repair(ctx):
        header, = re.findall(r"\{\{repair:[a-f0-9]{16}\}\}", ctx.model_dump_json())
        return write(header + "\n## Question\nWarehouse coverage?\n## Answer\n"
                     "Sites: 4\nDays: 8\nVisits: 32\nSamples: 32\nTotals: 32\n## Evidence\n" + refs[0])

    def rewrite(ctx):
        packet, = [json.loads(m["content"]) for m in ctx.messages if m.get("kind") == "analysis_revision_excerpt"]
        assert "Samples: 32" in packet["complete_draft"] and "## Evidence" in packet["complete_draft"]
        assert bool(packet["bad_cells"]) == (bool(pending) and pending != "repaired")
        if pending == "repaired":
            assert "Totals: 32" in packet["complete_draft"] and "{{repair:" not in packet["complete_draft"]
        q = packet["queries"][0]["id"]
        sites, days, visits = ["{{cell:" + q + ":0:" + str(i) + "}}" for i in (2, 3, 4)]
        answer = "## Answer\n### Coverage\n" + sites + " sites × " + days + " days = " + visits + " visits."
        if pending == "evidence":
            assert "Errors outside Answer" in ctx.model_dump_json()
            return write("## Question\nWarehouse coverage?\n" + answer + "\n## Evidence\n" + refs[0])
        assert "uncited_candidates_by_answer_line" in packet
        return write(answer)

    def submit(ctx):
        notes = [m["content"] for m in ctx.messages if m.get("kind") == "analysis_submission_receipts"]
        if notes:
            ids = json.JSONDecoder().raw_decode(notes[-1].split("Artifact IDs: ", 1)[1])[0]
        else:
            ids = {"analysis": re.findall(r"wrote artifact 'analysis' as (art_\w+)", tool_text(ctx))[-1]}
        return result_step("Report ready.", ids, refs)

    steps = [lambda _: tool_step(("data.connect", {"path": paths[0]["path"], "name": "sampling"})),
             tool_step(("data.query", {"sql": "SELECT region AS period, sites, days, visits FROM sampling"})),
             draft, rewrite, submit]
    if pending == "repaired":
        steps.insert(3, repair)
    model = RecordingModel(ScriptedModelAdapter(steps, max_output_tokens=8192), 8, (), focus_report_edits=True)
    model.reserve_long_drafts()
    worker = tmp_path / "worker"
    worker.mkdir()
    result = await _project(worker.resolve(), model, "Report warehouse coverage.",
                            [("visits.csv", b"region,sites,days,visits\nWest,4,8,32\n")], paths,
                            limits=Limits(max_model_calls=8, max_tool_calls=8, max_total_tokens=150_000))
    assert result["verified"] and "4 sites × 8 days = 32 visits." in result["answer"]
    assert len(model.calls) == len(steps)
    assert result["task"]["usage"]["tool_calls"] == (3 if pending in (True, "evidence") else 4)
