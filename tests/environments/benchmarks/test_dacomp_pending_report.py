"""Atomic repair through the real worker, with synthetic task data only."""
import json
import re
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from harness.contracts import Limits
from harness.results.checkers.analysis_evidence import QueryTable
from harness.runtime.analysis_cells import CellBindingError, PendingReport, compact_line, prepare_analysis, query_alias
from harness.runtime.models import ScriptedModelAdapter, result_step, tool_step
from harness.runtime.runner import _report_edit_view
from environments.benchmarks.harness_product.demo import tool_text
from environments.benchmarks.harness_product.native_data import QUERY_REF, _project
from environments.benchmarks.harness_product.product import RecordingModel


def _cell(alias, row=0):
    return "{{cell:" + alias + ":" + str(row) + ":2}}"


def test_pending_draft_rejects_stale_cross_task_and_unrelated_changes():
    ref = "art_" + "c"*32
    alias = query_alias("t", ref)
    assert alias != query_alias("other", ref)
    cell = _cell(alias)
    text = "one " + cell + "\r\ntwo " + _cell(alias, 3) + "\r\n"
    draft = PendingReport("t", "new", text, {2: "cell_preview"})
    fix = draft.header + "\n2|" + cell
    assert draft.repair("t", fix) == text.replace(_cell(alias, 3), cell)
    for task, bad in [("other", fix), ("t", fix.replace("new", "old")), ("t", fix + "\n2|" + cell),
                      ("t", fix.replace("2|", "1|")), ("t", fix + " and change the text")]:
        with pytest.raises(CellBindingError):
            draft.repair(task, bad)


@pytest.mark.asyncio
async def test_worker_two_failed_cells_out_of_fifty_two(tmp_path, monkeypatch):
    from environments.benchmarks.harness_product import native_data

    paths, refs, cells, original = [], [], [], []
    reports = []
    published = native_data.published_reply_text

    async def read_report(api, url, reply, ref):
        reports.append((await api.get(f"/artifacts/{ref}")).raise_for_status().text)
        return await published(api, url, reply, ref)

    monkeypatch.setattr(native_data, "published_reply_text", read_report)

    def draft(ctx):
        refs.extend(QUERY_REF.findall(tool_text(ctx)))
        alias, = re.findall(r"\{\{cell:(q[a-f0-9]{12}):", tool_text(ctx))
        cells.append(_cell(alias))
        original.extend("Observed 2026-01-01: " + cells[0] for _ in range(52))
        lines = original.copy()
        lines[6] = lines[6].replace(cells[0], _cell(alias, 2))
        lines[40] = lines[40].replace(cells[0], _cell(alias, 1))
        text = "## Question\nUnits?\n## Answer\n" + "\n".join(lines) + "\n## Evidence\n" + refs[0]
        return tool_step(("artifacts.write", {"name": "analysis", "content": text}))

    def repair(ctx):
        assert "wrote artifact" not in ctx.model_dump_json()
        write, = model.calls[-2]["analysis_writes"]
        assert not write["saved"] and not write["cells_bound"]
        assert write["bad_cells"] == [{"index": 7, "code": "cell_preview"},
                                      {"index": 41, "code": "cell_period_mismatch"}]
        header, = re.findall(r"\{\{repair:[a-f0-9]{16}\}\}", ctx.model_dump_json())
        patch = header + "\n7|" + cells[0] + "\n41|" + cells[0]
        return tool_step(("artifacts.write", {"name": "analysis", "content": patch}))

    def submit(ctx):
        inventory = [m["content"] for m in ctx.messages if m.get("kind") == "analysis_submission_receipts"]
        if inventory:
            artifacts = json.JSONDecoder().raw_decode(inventory[-1].split("Artifact IDs: ", 1)[1])[0]
        else:
            ref, = re.findall(r"wrote artifact 'analysis' as (art_[a-f0-9]+)", tool_text(ctx))
            artifacts = {"analysis": ref}
        return result_step("Ready.", artifacts, refs)

    steps = [lambda _: tool_step(("data.connect", {"path": paths[0]["path"], "name": "sales"})),
             tool_step(("data.query", {"sql": "SELECT period, units FROM sales ORDER BY period"})),
             draft, repair, submit]
    model = RecordingModel(ScriptedModelAdapter(steps, max_output_tokens=8192), len(steps), ())
    model.reserve_long_drafts()
    model.focus_report_edits = True
    root = tmp_path / "worker"
    root.mkdir()
    result = await _project(root.resolve(), model, "Report January units.",
                            [("sales.csv", b"period,units\n2026-01-01,83\n2026-02-01,91\n")], paths,
                            limits=Limits(max_model_calls=5, max_tool_calls=5, max_total_tokens=200_000))
    assert result["verified"], result["task"]["error"]
    assert result["answer"] == "\n".join(original).replace(cells[0], "83")
    report, = reports
    markers = [json.loads(text) for text in re.findall(r"<!-- da-ref: (.*?) -->", report)]
    assert markers == [dict(label=f"cell_{index}", query_ref=refs[0], column="units", row=0,
                            period="2026-01-01") for index in range(52)]
    write, = model.calls[-2]["analysis_writes"]
    assert write["saved"] and write["cells_bound"] == 52 and write["repair_tokens"] == 2


@pytest.mark.asyncio
async def test_mixed_edit_keeps_position_of_second_metric(monkeypatch):
    from harness.runtime import analysis_cells

    task = SimpleNamespace(id="t", scope_id="s", actor_id="a")
    ref, saved = "art_" + "f"*32, "art_" + "c"*32
    sources = {ref: {"id": query_alias("t", ref), "columns": ["period", "units"]}}
    marker = {"label": "n", "query_ref": ref, "row": 0, "column": "units", "period": "2026-01-01"}
    first = "83<!-- da-ref: " + json.dumps(marker) + " -->"
    line = "2026-01-01: " + first + " and 83 units"
    original = "## Answer\nOld line\n" + line + "\nKeep this."
    meta = SimpleNamespace(task_id="t", name="analysis")
    repos = SimpleNamespace(artifacts=SimpleNamespace(get=AsyncMock(return_value=meta)))
    store = SimpleNamespace(read=AsyncMock(return_value=SimpleNamespace(content=original.encode())))
    short, mapping = compact_line(line, sources)
    column, = mapping
    assert "da-ref" not in short and short.index("83 units") + 1 == column
    edit = "{{revise:" + saved + "}}\n1|New line\n2:" + str(column) + "|" + _cell(sources[ref]["id"])
    monkeypatch.setattr(analysis_cells, "bind_cells", AsyncMock(return_value=edit.replace(
        _cell(sources[ref]["id"]), first)))
    updated = await prepare_analysis(edit, task, repos, store, None, saved, {}, editable={1, 2},
                                     allow_points=True, sources=sources)
    assert updated == original.replace("Old line", "New line").replace("83 units", "83 units" + first[2:])


@pytest.mark.asyncio
async def test_unsaved_cells_require_current_visible_matching_sources(monkeypatch):
    from harness.runtime import analysis_cells

    task = SimpleNamespace(id="t", scope_id="s", actor_id="a")
    ref = "art_" + "c"*32
    record = SimpleNamespace(columns=["period", "units"], series_numeric_columns=["units"])
    sources = {ref: {"id": query_alias("t", ref), "columns": record.columns}}
    table = QueryTable(ref, record, [["2026-01-01", "25"], ["2026-01-01", "26"]])
    receipt = SimpleNamespace(data={"citation_rows": 1})
    evidence = SimpleNamespace(receipts=AsyncMock(return_value={ref: (None, receipt)}),
                               table=AsyncMock(return_value=table))
    monkeypatch.setattr(analysis_cells, "AnalysisEvidence", lambda *args: evidence)
    repos = SimpleNamespace(actions=SimpleNamespace(list_for_task=AsyncMock(return_value=[])), artifacts=None)
    text = "\n".join([_cell(query_alias("other", ref)), _cell(ref, 1), _cell(ref) + "%", "{{cell:invalid}}"])
    with pytest.raises(CellBindingError) as err:
        await prepare_analysis(text, task, repos, None, None, None, {}, sources=sources)
    pending = err.value.pending
    assert pending.errors == {1: "cell_receipt", 2: "cell_preview", 3: "cell_unit_mismatch", 4: "cell_format"}
    with pytest.raises(CellBindingError) as partial:
        await prepare_analysis(pending.header + "\n2|" + _cell(ref), task, repos, None, None, None, {},
                               sources=sources, pending=pending)
    assert partial.value.pending.key != pending.key
    assert set(partial.value.pending.errors) == {1, 3, 4}
    with pytest.raises(CellBindingError, match="latest"):
        partial.value.pending.repair("t", pending.header + "\n3|" + _cell(ref))


@pytest.mark.parametrize("stale_column,action", [(False, "cite"), (True, "rewrite")])
def test_compact_view_keeps_other_source_and_new_read_for_later_uncited_line(stale_column, action):
    first, second, saved = ("art_" + c*32 for c in "abc")
    line = first + " detail "*90 + " and share 25%"
    column = 315 if stale_column else line.index("25%") + 1
    sources = {ref: {"id": query_alias("t", ref), "columns": ["period", column]}
               for ref, column in ((first, "units"), (second, "share_pct"))}
    messages = []
    for ref in sources:
        preview = "| period | metric |\n|---|---|\n" + "| 2026-01-01 | 25 |\n"*40
        messages += [
            {"role": "assistant", "tool_calls": [{"name": "data.query", "id": ref, "args": {"sql": "S"*6000}}]},
            {"role": "tool", "tool_call_id": ref, "name": "data.query",
             "content": "status: succeeded\nquery_ref: " + ref + "\n" + preview}]
    messages += [
        {"role": "tool", "kind": "analysis_draft_feedback", "name": "artifacts.write",
         "content": f"status: succeeded\nwrote artifact 'analysis' as {saved} (400 bytes)\n"
                    "Draft check, Answer: line 1, column 1: [invalid_reference] [period_mismatch] "
                    f"Also check line 2, column {column} [uncited_percentage:ambiguous_cell]."},
        {"role": "assistant", "tool_calls": [{"name": "artifacts.read", "id": "read",
                                              "args": {"artifact_id": second}}]},
        {"role": "tool", "tool_call_id": "read", "name": "artifacts.read", "content": "new receipt"}]
    run = SimpleNamespace(messages=messages, focus_report=True, draft_issue_ref=saved, pending_report=None,
                          draft_lines={1: first, 2: line},
                          draft_uncited=True, report_sources=sources, report_rows={first: 40, second: 40})
    regular = _report_edit_view(run)
    minimal = _report_edit_view(run, minimal=True)
    assert len(json.dumps(minimal)) < len(json.dumps(regular)) < len(json.dumps(messages))
    packet = json.loads(minimal[0]["content"])
    assert [item["action"] for item in packet["lines"]] == ["rewrite", action]
    assert [item["ref"] for item in packet["queries"]] == [first, second]
    assert packet["follow_up"][0]["result"] == "new receipt"
    assert ("N:C|" in minimal[-1]["content"]) == (action == "cite")
    assert "S"*6000 in messages[0]["tool_calls"][0]["args"]["sql"]


@pytest.mark.asyncio
@pytest.mark.parametrize("fields,numeric,value,expected", [
    (["period", "region"], [], "North", "cell_non_metric"),
    (["period", "units", "units"], ["units"], "12", "cell_non_metric"),
    (["period", "units"], ["units"], "", "cell_non_numeric"),
])
async def test_selected_field_error_is_distinct_from_unavailable_evidence(fields, numeric, value, expected):
    from harness.runtime.analysis_cells import expand_cells

    ref = "art_" + "d" * 32
    table = QueryTable(ref, SimpleNamespace(columns=fields, series_numeric_columns=numeric),
                       [["East", *([value] * (len(fields) - 1))]])
    evidence = SimpleNamespace(table=AsyncMock(return_value=table))
    receipt = SimpleNamespace(data={"citation_rows": 1})
    task = SimpleNamespace(id="t")
    with pytest.raises(CellBindingError) as invalid:
        await expand_cells(_cell(ref), task, evidence, {ref: (None, receipt)}, stage=True)
    assert invalid.value.pending.errors == {1: expected}
    assert list(invalid.value.pending.problems())[0]["attempted"] == _cell(ref)
    if expected == "cell_non_metric":
        assert "column 2" in invalid.value.detail and "North" not in invalid.value.detail

    evidence.table = AsyncMock(side_effect=OSError("private store detail"))
    with pytest.raises(CellBindingError) as missing:
        await expand_cells(_cell(ref), task, evidence, {ref: (None, receipt)}, stage=True)
    assert missing.value.pending.errors == {1: "cell_evidence"}
    assert "private store detail" not in str(missing.value)


@pytest.mark.asyncio
async def test_conflicting_metric_shows_interpreted_column_and_still_requires_correction():
    from harness.runtime.analysis_cells import expand_cells

    ref = "art_" + "e" * 32
    columns = ["period", "channel", "shipments", "delays"]
    table = QueryTable(ref, SimpleNamespace(columns=columns, series_numeric_columns=columns[2:], sql=""),
                       [["East", "private-label", "24516", "14"]])
    evidence = SimpleNamespace(table=AsyncMock(return_value=table))
    receipt = SimpleNamespace(data={"citation_rows": 1})
    task = SimpleNamespace(id="t")
    args = (task, evidence, {ref: (None, receipt)})
    token = "{{cell:" + ref + ":0:4}}"
    with pytest.raises(CellBindingError) as invalid:
        await expand_cells("Shipments: " + token, *args, stage=True)
    pending = invalid.value.pending
    assert pending.errors == {1: "cell_metric_mismatch"}
    issue, = pending.problems()
    assert "column(s) 3" in issue["metric_hint"]
    assert "24516" not in str(issue) and "private-label" not in str(issue)
    # The author can correct the claim instead of accepting a different metric.
    assert "Delays: 14" in await expand_cells("Delays: " + token, *args, stage=True)
