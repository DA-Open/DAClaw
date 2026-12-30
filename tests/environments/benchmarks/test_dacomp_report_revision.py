"""Budgeted report edits with the real worker and synthetic, versioned data."""
import json
import re

import pytest

from harness.contracts import Limits, Usage
from harness.results.checkers.analysis_evidence import AnalysisEvidenceError
from harness.results.checkers.analysis_numbers import cite_draft_amounts, draft_amounts, draft_marker_hints
from harness.runtime.analysis_cells import CellBindingError, _append_declarations, prepare_analysis, scoped_revision
from harness.runtime.models import ScriptedModelAdapter, result_step, tool_step
from environments.benchmarks.harness_product.demo import tool_text
from environments.benchmarks.harness_product.native_data import QUERY_REF, _project
from environments.benchmarks.harness_product.product import RecordingModel


@pytest.mark.asyncio
@pytest.mark.parametrize("body,code", [
    ("## Question\nReport\n## Answer\nOverwrite", "revision_whole"),
    ("1|Hidden\n3|Shown", "revision_hidden"), ("not a line", "revision_syntax"),
])
async def test_excerpt_cannot_replace_whole_report_or_hidden_lines(body, code):
    ref = "art_" + "b"*32
    content = "{{revise:" + ref + "}}\n" + body if "|" in body else body
    with pytest.raises(CellBindingError) as error:
        await prepare_analysis(content, None, None, None, None, ref, {}, editable={3})
    assert error.value.code == code


def _bound(value, column="share", period="2026-01-01"):
    ref = dict(label="n", row=0, query_ref="art_" + "a"*32, period=period, column=column)
    return value + "<!-- da-ref: " + json.dumps(ref) + " -->"


def test_point_edit_preserves_existing_citations_units_and_user_chosen_columns():
    prefix = "1. 2026-01-01: " + _bound("12", "count")
    line = prefix + " share **25.00%**, margin 25％."
    first, second = line.index("25.00") + 1, line.index("25％") + 1
    assert list(draft_amounts(line)) == [first, second]
    bound = cite_draft_amounts(line, {first: _bound("25"), second: _bound("25", "margin")})
    assert bound == prefix + " share **" + _bound("25.00%") + "**, margin " + _bound("25％", "margin") + "."
    assert not draft_amounts(bound)
    with pytest.raises(AnalysisEvidenceError, match="position"):
        cite_draft_amounts(bound, {first: _bound("25")})


@pytest.mark.parametrize("cell,reason", [
    (_bound("0.25"), "percentage_scale"), (_bound("25", period="2026-02-01"), "period"),
    (_bound("24.999"), "rounding_difference"), (_bound("24"), "percentage_value_mismatch"),
])
def test_point_edit_rejects_a_different_amount_or_period(cell, reason):
    line = "2026-01-01: 25%"
    with pytest.raises(AnalysisEvidenceError, match=reason):
        cite_draft_amounts(line, {line.index("25%") + 1: cell})


@pytest.mark.asyncio
async def test_point_edit_requires_the_displayed_draft_and_no_line_overwrite():
    ref = "art_" + "a"*32
    edit = "3:9|{{cell:" + ref + ":0:2}}"
    header = "{{revise:" + ref + "}}\n"
    for content in (edit, header.replace("aaa", "bbb") + edit, header + edit + "\n3|Overwrite",
                    header + edit.replace("3:", "4:"), header + edit + " extra"):
        with pytest.raises(CellBindingError):
            await prepare_analysis(content, None, None, None, None, ref, {}, editable={3}, allow_points=True)
    with pytest.raises(CellBindingError):
        await prepare_analysis(header + edit, None, None, None, None, ref, {}, editable={3})


def test_marker_help_is_local_and_does_not_echo_report_data():
    marker = '<!-- da-ref: {"label":"private_label"} -->'
    first = "8" + marker + " and **32**" + marker + " then label" + marker
    hints = draft_marker_hints({4: first, 9: "4<!-- da-ref: broken -->"})
    assert len(hints) == 3
    assert f"Line 4, column {first.index(marker, 2)+1}:" in hints[0] and "closing" in hints[0]
    assert "text label" in hints[1] and "Line 9" in hints[2] and "delimiters" in hints[2]
    assert "private_label" not in str(hints) and "broken" not in str(hints)
    assert len(draft_marker_hints({1: ("text " + marker) * 20})) == 6


def test_scoped_patch_preserves_row_pipes_and_rejects_stale_header():
    ref = "art_" + "b"*32
    text = "3 |new | evidence\n\n  7|more"
    header = "{{revise:" + ref + "}}"
    assert scoped_revision(text, ref, frozenset([3, 7])) == header + "\n3|new | evidence\n7|more"
    with pytest.raises(CellBindingError, match="latest"):
        scoped_revision(header + "\n" + text, "art_" + "a"*32, frozenset([3, 7]))


def test_declarations_require_current_explicit_base_and_displayed_edit():
    ref = "art_" + "b"*32
    header = "{{revise:" + ref + "}}\n"
    addition = '+|Task condition: "wait above 5 days"'
    edit = "2|See the wait cutoff."
    assert scoped_revision(header + edit + "\n" + addition, ref, {2}) == header + edit + "\n" + addition
    for invalid in (addition, edit + "\n" + addition, header + addition,
                    header + "1|hidden\n" + addition, header + edit + "\n" + addition + "\n" + addition,
                    header.replace("bbb", "aaa") + edit + "\n" + addition):
        with pytest.raises(CellBindingError):
            scoped_revision(invalid, ref, {2})


def test_append_only_typed_conditions_before_evidence_without_replacing_hidden_lines():
    original = "## Answer\r\nKeep.\r\n## Evidence\r\nKeep this too."
    goal = "Report wait above 5 days.\n\nDara delivery instructions: Keep 2 copies."
    condition = 'Task condition: "wait above 5 days"'
    proposal = "Proposal (unvalidated): wait_days > 7 days based on " + _bound("4", "wait_days") + " days"
    expected = original.replace("## Evidence", condition + "\r\n" + proposal + "\r\n## Evidence")
    assert _append_declarations(original, [condition, proposal], goal) == expected
    assert _append_declarations("## Answer\nKeep.", [condition], goal) == "## Answer\nKeep.\n" + condition + "\n"
    for line in (condition + " and 99 measured", condition.replace("5", "6"), "## Evidence",
                 'Task condition: "Keep 2 copies"', "Unsupported 7", proposal.replace("7 days", "7 pp"),
                 proposal.replace("wait_days >", "sales >"), "Proposal (unvalidated): wait_days > 7 days"):
        with pytest.raises(CellBindingError) as error:
            _append_declarations(original, [line], goal)
        assert error.value.code == "revision_declaration"


@pytest.mark.asyncio
@pytest.mark.parametrize("recover", [True, False])
async def test_report_advice_depends_on_successful_previews(tmp_path, recover):
    paths, refs = [], []

    def corrective_query(ctx):
        notes = [m["content"] for m in ctx.messages if m["role"] == "user"]
        assert sum("AS period (exact lowercase alias)" in note for note in notes) == 1
        sql = ("SELECT observed AS period, units FROM sales" if recover else "SELECT observed, units FROM sales")
        return tool_step(("data.query", {"sql": sql}))

    def draft(ctx):
        refs.extend(QUERY_REF.findall(tool_text(ctx)))
        notes = [m["content"] for m in ctx.messages if m["role"] == "user"]
        assert sum("AS period (exact lowercase alias)" in note for note in notes) == 1
        assert not any("data.query" in note for note in notes if "[budget]" in note)
        assert ("copy the preview cell token" in notes[-1]) == recover
        assert ("Do not use cell placeholders" in notes[-1]) != recover
        assert len(refs) == 2
        text = ("Observed {{cell:" + refs[-1] + ":0:2}}" if recover
                else "The result lacks a period column for quantitative reporting.")
        body = "## Question\nUnits?\n## Answer\n" + text + "\n## Evidence\n" + refs[-1]
        return tool_step(("artifacts.write", {"name": "analysis", "content": body}))

    def submit(ctx):
        artifact, = re.findall(r"wrote artifact 'analysis' as (art_[a-f0-9]+)", tool_text(ctx))
        return result_step("Report ready.", {"analysis": artifact}, [refs[-1]])

    steps = [lambda _: tool_step(("data.connect", {"name": "sales", "path": paths[0]["path"]})),
             tool_step(("data.query", {"sql": "SELECT units FROM sales"})), corrective_query, draft, submit]
    model = RecordingModel(ScriptedModelAdapter(steps), len(steps) + 1, ())
    model.reserve_long_drafts()
    model.focus_report_edits = True
    root = tmp_path / "worker"
    root.mkdir()
    result = await _project(root.resolve(), model, "Report observed units.",
                            [("sales.csv", b"observed,units\n2026-01-01,83\n")], paths,
                            limits=Limits(max_model_calls=6, max_tool_calls=5, max_total_tokens=180_000))
    assert len(model.calls) == len(steps), result["task"]["error"]
    if recover:
        assert result["verified"] and "Observed 83" in result["answer"]
    else:
        assert not model.calls[-2]["analysis_writes"][0]["cells_requested"]


@pytest.mark.asyncio
@pytest.mark.parametrize("scenario", ["bound", "uncited", "wrong_period", "ample", "read", "mixed", "point",
                                      "rejected", "forced"])
async def test_report_line_budget(tmp_path, scenario):
    paths, refs = [], []
    mixed = scenario in ("mixed", "point")
    ample = scenario in ("ample", "read", "rejected")
    limits = Limits(max_model_calls=7 if scenario in ("read", "rejected", "forced") else 6, max_tool_calls=8,
                    max_total_tokens=240_000, timeout_sec=600)

    def profile(ctx):
        assert "exactly one column named period" in tool_text(ctx)
        assert model.calls[-1]["report_bindable"] == (2 if mixed else 1)
        assert model.calls[-1]["report_missing_period"] == (0 if mixed else 1)
        if not mixed:
            assert "cannot support an inline amount" in tool_text(ctx)
        # Match the last two work-turn balances in the failing run, without replaying its answers.
        step = tool_step(("data.profile", {"path": paths[0]["path"]}), text="old-context " * 4400)
        if ample:
            return step
        cost = ctx.remaining_budget.total_tokens - (80_356 if scenario == "forced" else 65_526)
        return step.model_copy(update={"usage": Usage(model_calls=1, input_tokens=cost-500, output_tokens=500)})

    def draft(ctx):
        if not ample:
            assert "copy the preview cell token" in ctx.model_dump_json()
        if not refs:
            refs.extend(QUERY_REF.findall(tool_text(ctx)))
        assert len(refs) == 2
        if not ample or scenario == "rejected":
            assert refs[-1] + " rows 0-0" in ctx.model_dump_json()
            assert (refs[0] + " rows 0-0" in ctx.model_dump_json()) == mixed
        if scenario == "rejected":
            assert "Cell token #2: this query has no bindable preview" in tool_text(ctx)
            assert "wrote artifact" not in tool_text(ctx)
        first_cap = model.calls[-1]["max_output_tokens"]
        if scenario == "forced":
            # The rejected extra query leaves just the two original successful receipts;
            # compression may omit the refusal message itself.
            assert first_cap == 8192
        elif scenario == "read":
            assert first_cap == 4096  # An extra turn remains before the reserved writing stage.
        elif ample:
            assert first_cap == 8192
        else:
            assert 4096 <= first_cap <= 6144
        ref = refs[-1]
        bad = "2026-02-01: 83"
        if scenario != "uncited":
            bad += "<!-- da-ref: " + json.dumps(dict(label="units", row=0, period="2026-01-01",
                                                      column="units", query_ref=ref)) + " -->"
        if mixed:
            bad = bad.replace("2026-02-01", "2026-01-01") + " and share 25%"
        if scenario == "point":
            bad += " and margin **25.00%**."
        body = ("## Question\nSales?\n## Answer\n" + "Keep my scope. " * 290 +
                "\n\n" + bad + "\nKeep my limitations.\n## Evidence\n" + ref)
        step = tool_step(("artifacts.write", {"name": "analysis", "content": body}))
        if ample:
            return step
        return step.model_copy(update={"usage": Usage(model_calls=1, input_tokens=27_500, output_tokens=3592)})

    def repair(ctx):
        assert ctx.remaining_budget.total_tokens == 34_434 or ample
        assert model.calls[-1]["max_output_tokens"] == 8192
        excerpt, = [m for m in ctx.messages if m.get("kind") == "analysis_revision_excerpt"]
        assert excerpt["role"] == "assistant"
        if scenario == "read":
            read, = json.loads(excerpt["content"])["follow_up"]
            assert read["name"] == "artifacts.read" and read["artifact_id"] == refs[-1]
            assert "series_numeric_columns" in read["result"] and "status: succeeded" in read["result"]
        text = ctx.model_dump_json()
        assert "Summarize the January count." in text
        if mixed:
            assert "uncited_percentage:ambiguous_cell" in text and "and share 25%" in text
            assert refs[0] in text and "share_percent" in text
        else:
            assert "2026-02-01: 83" in text
        assert "Keep my scope." not in text and "Keep my limitations." not in text and "old-context" not in text
        assert refs[-1] in text and ("2026-01-01" in text)
        if not mixed and scenario != "uncited":
            assert refs[0] not in text and "irrelevant_column" not in text
        assert "line 3" in text and model.calls[-1]["draft_feedback"]
        saved, = re.findall(r"\{\{revise:(art_[a-f0-9]{32})\}\}", text)
        date = "2026-02-01" if scenario == "wrong_period" else "2026-01-01"
        body = "{{revise:" + saved + "}}\n3|" + date + ": {{cell:" + refs[-1] + ":0:2}}"
        if scenario == "uncited":
            body = "\n 3 |" + body.split("|", 1)[1] + "\n"
        if scenario == "mixed":
            body += " and share {{cell:" + refs[0] + ":0:2}}%"
        if scenario == "point":
            line, = json.loads(excerpt["content"])["lines"]
            assert "N:C|" in text
            first, second = line["uncited_columns"]
            assert first == line["text"].index("25%") + 1
            assert second == line["text"].index("25.00%") + 1
            body = ("{{revise:" + saved + "}}\n3:" + str(first) + "|{{cell:" + refs[0] + ":0:2}}"
                    "\n3:" + str(second) + "|{{cell:" + refs[0] + ":0:3}}")
        return tool_step(("artifacts.write", {"name": "analysis", "content": body}))

    def submit(ctx):
        inventory = [m["content"] for m in ctx.messages if m.get("kind") == "analysis_submission_receipts"]
        if inventory:
            artifacts = json.JSONDecoder().raw_decode(inventory[-1].split("Artifact IDs: ", 1)[1])[0]
        else:
            artifacts = {"analysis": re.findall(r"wrote artifact 'analysis' as (art_[a-f0-9]+)", tool_text(ctx))[-1]}
        return result_step("Report ready.", artifacts, refs if mixed else [refs[-1]])

    other = ("SELECT period, share_percent, margin_percent FROM sales" if mixed
             else "SELECT units AS irrelevant_column FROM sales")
    steps = [lambda _: tool_step(("data.connect", {"name": "sales", "path": paths[0]["path"]})),
             tool_step(("data.query", {"sql": other}),
                       ("data.query", {"sql": "SELECT period, units FROM sales ORDER BY period"})),
             profile, draft, repair, submit]
    if scenario == "read":
        steps.insert(4, lambda _: tool_step(("artifacts.read", {"artifact_id": refs[-1]})))
    if scenario == "forced":
        extra = tool_step(("data.query", {"sql": "SELECT units FROM sales LIMIT 1"}))
        steps.insert(3, extra.model_copy(update={"usage": Usage(model_calls=1, input_tokens=14_400,
                                                               output_tokens=430)}))
    if scenario == "rejected":
        def reject(ctx):
            refs.extend(QUERY_REF.findall(tool_text(ctx)))
            body = "## Answer\n{{cell:" + refs[-1] + ":0:2}} and {{cell:" + refs[0] + ":0:2}}"
            return tool_step(("artifacts.write", {"name": "analysis", "content": body}))
        steps.insert(3, reject)
    model = RecordingModel(ScriptedModelAdapter(steps, max_output_tokens=8192), len(steps), ())
    model.reserve_long_drafts()
    model.focus_report_edits = True
    root = tmp_path / "worker"
    root.mkdir()
    data = (b"period,units,share_percent,margin_percent\n2026-01-01,83,25,25\n" if mixed
            else b"period,units\n2026-01-01,83\n")
    result = await _project(root.resolve(), model, "Summarize the January count.",
                            [("sales.csv", data)], paths, limits=limits)
    assert len(model.calls) == len(steps), result["task"]["error"]
    assert result["task"]["usage"]["total_tokens"] <= limits.max_total_tokens
    assert model.calls[-2]["analysis_writes"][0]["revision_lines"] == 1
    assert model.calls[-2]["analysis_writes"][0]["cells_bound"] == (2 if mixed else 1)
    if scenario == "point":
        assert model.calls[-2]["analysis_writes"][0]["point_citations"] == 2
        assert "and margin **25.00%" in result["answer"]
    if mixed:
        assert "and share 25" in result["answer"]
    if scenario == "wrong_period":
        assert not result["verified"] and "period_mismatch" in str(result["task"]["verification"])
    else:
        assert result["verified"], result["task"]["error"]
        assert "Keep my limitations." in result["answer"] and result["answer"].count("Keep my scope.") == 290
        assert "2026-01-01: 83" in result["answer"]
