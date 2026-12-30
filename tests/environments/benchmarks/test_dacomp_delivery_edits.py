"""Exercise the focused report path without provider calls."""
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from harness.results.checkers.analysis_evidence import AnalysisEvidenceError, QueryTable
from harness.results.checkers.analysis_numbers import verify_numbers
from harness.runtime import analysis_cells as cells
from harness.runtime.runner import _compact_exploration, _query_revision_reserve, analysis_query_capacity, msg
from harness.runtime.analysis_cells import CellBindingError, PendingReport, expand_rows, _bind_preview_tables


def test_compact_diagnostic_only_no_checkpoint_mutation():
    rows = ["| k | v |", "|---|---|"] + [f"| {i} | {'x'*120} |" for i in range(15)]
    receipt = "query_ref: art_x\n" + "\n".join(rows) + "\nImportant warning."
    def pair(kind):
        return [{"role": "assistant"}, dict(role="tool", kind=kind, name="data.query", content=receipt)]
    original = pair("report_missing_period") + pair("report_bindable") + pair("report_missing_period") * 2
    view = _compact_exploration(original)
    assert "13 rows omitted" in view[1]["content"]
    assert rows[3] in view[1]["content"] and rows[4] not in view[1]["content"]
    assert view[1]["content"].endswith("Important warning.") and view[2:] == original[2:]
    assert original[1]["content"] == receipt


def test_long_report_holds_an_extra_repair_before_allowing_sql():
    run = SimpleNamespace(focus_report=True, csv_delivery=None, tools=[], report_rows={"qa": 1},
                          messages=[{"role": "assistant", "content": "x" * 45000}],
                          model=SimpleNamespace(max_draft_output_tokens=8192))
    spec = msg.CURRENT_ANALYSIS_SUBMIT_RESULT_SPEC
    single = _query_revision_reserve(run, spec)
    run.report_rows["qa"] = 5
    multiple = _query_revision_reserve(run, spec)
    remaining = SimpleNamespace(model_calls=10, tool_calls=10, seconds=550, total_tokens=100000)
    def capacity(reserve):
        return analysis_query_capacity(remaining, SimpleNamespace(max_model_calls=10),
                                       work_input=12000, submit_input=12000, draft_output=8192,
                                       receipt_tokens=1500, revision_submit=reserve, dispatched=True)
    remaining.total_tokens -= capacity(single) - 4096
    assert capacity(single) == 4096 and capacity(multiple) < 0
    run.messages[0]["content"] = "short"
    assert capacity(_query_revision_reserve(run, spec)) == 4096


def test_pending_line_correction_is_scoped_and_atomic():
    token = "{{cell:qaaaaaaaaaaaa:0:2}}"
    original = ("## Answer\r\n" + token + " ok.\r\n{{cell:bad:0:0}} unsupported.\r\n"
                "Rate above 14%.\r\nUnchanged.\r\n## Evidence\r\nKeep.")
    p = PendingReport("t", "key", original, {2: "cell_format"})
    assert set(p.repair_lines()) == {2, 3}
    patch = p.header + '\nL2|No comparable basis.\nL3|Rate above the cutoff.\n+|Task condition: "above 14%"'
    fixed = p.repair("t", patch, goal="Check above 14%.")
    assert token+" ok.\r\nNo comparable basis." in fixed
    assert fixed.endswith('Unchanged.\r\nTask condition: "above 14%"\r\n## Evidence\r\nKeep.')
    for bad in [patch.replace("L2", "L4"), patch.replace("14%", "15%"), patch.replace("key", "other"),
                patch + "\n2|" + token, patch + "\nL2|Repeated", patch + "\nL3|## Evidence"]:
        with pytest.raises(CellBindingError):
            p.repair("t", bad, goal="Check above 14%.")
    assert p.content == original


def test_row_expansion_requires_legal_distinct_positions():
    assert expand_rows("| West | {{row:qaaaaaaaaaaaa:0:4,2}} |") == (
        "| West | {{cell:qaaaaaaaaaaaa:0:4}} | {{cell:qaaaaaaaaaaaa:0:2}} |")
    for bad in ["2,2", "0,2", "2,9x", "3,"]:
        with pytest.raises(CellBindingError):
            expand_rows("{{row:qaaaaaaaaaaaa:0:" + bad + "}}")


def fixture(monkeypatch, rows, shown):
    ref = "art_" + "a"*32
    cols = ["period", "units", "share_pct"]
    task = SimpleNamespace(id="t", goal="Compare units and share.")
    record = SimpleNamespace(columns=cols, series_numeric_columns=cols[1:], sql="", csv_ref="csv")
    table = QueryTable(ref, record, rows)
    receipts = {ref: (None, SimpleNamespace(data={"citation_rows": shown}))}
    ev = SimpleNamespace(task=task, receipts=AsyncMock(return_value=receipts), table=AsyncMock(return_value=table),
                         valid_query_tables=AsyncMock(return_value=[table]), use_columns=lambda *args: None)
    monkeypatch.setattr(cells, "AnalysisEvidence", lambda *args: ev)
    repos = SimpleNamespace(artifacts=None, actions=SimpleNamespace(list_for_task=AsyncMock(return_value=[])))
    return ev, repos, {ref: {"columns": cols}}


@pytest.mark.asyncio
@pytest.mark.parametrize("period,values,shown,success", [
    ("South", "25 | 60%", 2, True), ("North", "25 | 60%", 2, False),
    ("South", "60 | 25%", 2, False), ("South", "25 | 60%", 1, False),
    ("South", "25 | 60%", 3, False), ("South", "25% | 60%", 2, False),
])
async def test_only_unique_visible_rows_can_bind(monkeypatch, period, values, shown, success):
    rows = [["North", "25", "10"], ["South", "25", "60"], ["South", "12", "40"]][:max(shown, 2)]
    ev, repos, sources = fixture(monkeypatch, rows, shown)
    original = f"## Answer\n| period | units | share_pct |\n|---|---|---|\n| {period} | {values} |\n## Evidence\nUnchanged."
    bound = await _bind_preview_tables(original, ev.task, repos, None, sources)
    if success:
        assert bound.count("<!-- da-ref:") == 2 and bound.count('"row":1') == 2
        assert await verify_numbers(ev, bound) == list(sources)
    else:
        assert bound == original


@pytest.mark.asyncio
async def test_axis_requires_proof_from_all_verified_cells(monkeypatch):
    ev, _, _ = fixture(monkeypatch, [["Month -2 relative to entry", "25", "60"],
                                     ["Month -1 relative to entry", "25", "60"]], 2)
    table = await ev.table("q")
    def value(row, col):
        _, v, marker = cells._resolve_cell(table, col, row, col)
        return v + marker
    text = "| Relative month | units | share_pct |\n|---|---|---|\n| −2 | " + value(0, 1) + " | " + value(0, 2) + " |"
    assert await verify_numbers(ev, text) == [table.ref]
    for bad in [text.replace("−2", "-1"), text.replace("month", "week"),
                text.replace(value(0, 2), value(1, 2)), text.replace("Relative month", "units"),
                text.replace("−2", "−2 and 99"), text.replace("Relative month", "Month relative to exit")]:
        with pytest.raises(AnalysisEvidenceError):
            await verify_numbers(ev, bad)


@pytest.mark.asyncio
async def test_freight_list_heading_uses_only_the_verified_band(monkeypatch):
    rows = [["20+", "36", "24"], ["<10", "14", "28"], ["10–19", "19", "22"]]
    ev, _, _ = fixture(monkeypatch, rows, len(rows))
    table = await ev.table("q")
    table.record.sql = "SELECT bucket AS period, sum(units), avg(share_pct) FROM freight GROUP BY bucket"
    table.record.row_count_capped, table.record.row_count = False, len(rows)

    def cited(row, column):
        _, value, marker = cells._resolve_cell(table, 1, row, column)
        return value + marker

    line = f"- Under 10 — units {cited(1, 1)} and share {cited(1, 2)}%"
    assert await verify_numbers(ev, line) == [table.ref]
    for sep in ("\n  ", "\n", "\n\n  ", "\n  more\n  "):
        wrapped = line.replace(" and ", sep + "and ")
        assert await verify_numbers(ev, wrapped) == [table.ref]
        with pytest.raises(AnalysisEvidenceError, match="period_mismatch"):
            await verify_numbers(ev, wrapped.replace(cited(1, 2), cited(0, 2)))
    for child in ("\n<strong>Child</strong> ", "\n  - ", "\n    * ", "\n  1. ", "\n\n  + ", "\n\t- ", "\n  > "):
        assert await verify_numbers(ev, line + child + "units " + cited(1, 1)) == [table.ref]
        with pytest.raises(AnalysisEvidenceError, match="period_mismatch"):
            await verify_numbers(ev, line + child + "units " + cited(0, 1))
    with pytest.raises(AnalysisEvidenceError, match="period_mismatch"):
        await verify_numbers(ev, line + "\n  - child\n    units " + cited(0, 1))
    for sep in ("\n- 20+: ", "\n\n", "\n## Totals\n"):
        assert await verify_numbers(ev, line + sep + "units " + cited(0, 1)) == [table.ref]
    for label, index in (("20+", 0), ("<10", 1), ("10–19", 2)):
        assert await verify_numbers(ev, f"* {label}: units {cited(index, 1)}") == [table.ref]
    for wrong in (line.replace("Under 10", "20+"), line.replace("Under 10", "Under 11"),
                  line.replace("Under 10", "Under 10 kg"), line.replace("Under 10", "10%"),
                  line.replace(cited(1, 2), cited(0, 2)), line + " and 86 on hold.",
                  "Under 10 units were delayed, " + line, line + "\n- Under 10 — units pending"):
        with pytest.raises(AnalysisEvidenceError):
            await verify_numbers(ev, wrong)


@pytest.mark.asyncio
@pytest.mark.parametrize("source,allowed", [
    ("SELECT f.*, t.name AS zone FROM freight f JOIN zones t ON f.area=t.area", True),
    ("SELECT f.band AS bucket, try_cast(f.weight AS DOUBLE) AS units, share_pct FROM freight f", True),
    ("SELECT bucket, units, cast(rate AS DECIMAL(10, 2)) AS share_pct FROM freight", True),
    ("SELECT cast(band AS VARCHAR) AS bucket, units, share_pct FROM freight", False),
    ("SELECT cast(band AS DOUBLE) AS bucket, units, share_pct FROM freight", False),
    ("SELECT band AS bucket, cast(weight + 1 AS DOUBLE) AS units, share_pct FROM freight", False),
    ("SELECT bucket, try_cast(weight AS FLOAT) AS BuCkEt, units, share_pct FROM freight", False),
    ("SELECT *, cast(weight AS DOUBLE) AS extra FROM freight", False),
    ("SELECT f.* REPLACE ('<10' AS bucket) FROM freight f", False),
    ("SELECT '20+' AS bucket, units, share_pct FROM freight", False),
    ("SELECT * FROM (SELECT * FROM freight)", False),
])
async def test_cte_matches_only_a_transparent_source_projection(monkeypatch, source, allowed):
    rows = [["20+", "36", "24"], ["<10", "14", "28"], ["10–19", "19", "22"]]
    ev, _, _ = fixture(monkeypatch, rows, len(rows))
    table = await ev.table("q")
    table.record.sql = (f"WITH dispatch AS ({source}) SELECT bucket AS period, sum(units), avg(share_pct) "
                        "FROM dispatch GROUP BY 1")
    table.record.row_count_capped, table.record.row_count = False, len(rows)
    _, value, marker = cells._resolve_cell(table, 1, 1, 1)
    line = f"| period | units |\n|---|---|\n| <10 | {value}{marker} |"
    if allowed:
        assert await verify_numbers(ev, line) == [table.ref]
    else:
        with pytest.raises(AnalysisEvidenceError):
            await verify_numbers(ev, line)


@pytest.mark.asyncio
async def test_cited_service_bands_are_row_keys_only(monkeypatch):
    rows = [["20+", "36", "24"], ["<10", "14", "28"], ["10–19", "19", "22"]]
    ev, _, sources = fixture(monkeypatch, rows, len(rows))
    table = await ev.table("q")
    table.record.sql = "SELECT delays AS period, sum(units), avg(share_pct) FROM freight GROUP BY delays"
    table.record.row_count_capped, table.record.row_count = False, len(rows)
    receipts = await ev.receipts()
    token = "{{table:" + cells.query_alias(ev.task.id, table.ref) + "}}"
    report = await cells.expand_cells(token, ev.task, ev, receipts, sources=sources, stage=True)
    assert "| <10 |" in report and report.count("<!-- da-ref:") == 6
    assert await verify_numbers(ev, report) == [table.ref]
    for bad in (report.replace("| <10 |", "| <11 |"), report.replace("| period |", "| excess |"),
                report.replace("| 10–19 |", "| 20+ |"), report + "\nUnverified spend: 10."):
        with pytest.raises(AnalysisEvidenceError):
            await verify_numbers(ev, bad)


@pytest.mark.asyncio
@pytest.mark.parametrize("query,keys,capped", [
    ("SELECT '<10' AS period, sum(units), avg(share_pct) FROM freight GROUP BY 1", ["<10", "10-19", "20+"], False),
    ("SELECT k AS period, sum(n), avg(v) FROM (VALUES ('<10',1,2)) t(k,n,v) GROUP BY 1", ["<10", "10-19", "20+"], False),
    ("SELECT k AS period, n, v FROM freight", ["<10", "10-19", "20+"], False),
    ("SELECT k AS period, sum(n), avg(v) FROM freight GROUP BY 1", ["<10", "10-19", "20+"], True),
    ("SELECT k AS period, sum(n), avg(v) FROM freight GROUP BY 1", ["<10", "10-19", "20-24"], False),
    ("SELECT k AS period, sum(n), avg(v) FROM freight GROUP BY 1", ["<10", "10-19", "<img>"], False),
])
async def test_unproved_numbers_never_become_table_keys(monkeypatch, query, keys, capped):
    rows = [[key, "14", "28"] for key in keys]
    ev, _, _ = fixture(monkeypatch, rows, len(rows))
    table = await ev.table("q")
    table.record.sql = query
    table.record.row_count_capped, table.record.row_count = capped, len(rows)
    _, value, marker = cells._resolve_cell(table, 1, 0, 1)
    line = "| period | units |\n|---|---|\n| <10 | " + value + marker + " |"
    with pytest.raises(AnalysisEvidenceError):
        await verify_numbers(ev, line)


@pytest.mark.asyncio
async def test_digit_in_metric_name_requires_local_column_evidence(monkeypatch):
    ev, _, _ = fixture(monkeypatch, [["West", "14", "28"], ["East", "11", "24"]], 2)
    table = await ev.table("q")
    table.columns[1] = "delayed_24h"
    table.record.series_numeric_columns[0] = table.columns[1]
    _, v, tag = cells._resolve_cell(table, 1, 0, 1)
    label = "the delayed_24h measure"
    report = f"Freight ({label}) reached {v}{tag}."
    assert await verify_numbers(ev, report) == [table.ref]
    for bad in (report.replace("24h", "48h", 1), report.replace(" measure", " late"),
                report + "\nExtra 24 parcels.", label + ".\n" + v + tag):
        with pytest.raises(AnalysisEvidenceError):
            await verify_numbers(ev, bad)


@pytest.mark.asyncio
async def test_metric_identifier_after_cited_table_stays_metadata_only(monkeypatch):
    ev, _, _ = fixture(monkeypatch, [["West", "14", "28"], ["East", "11", "24"]], 2)
    table = await ev.table("q")
    name = "delayed_24h"
    table.columns[1] = table.record.series_numeric_columns[0] = name
    header = f"| period | {name} |\n|---|---|\n"
    rows = []
    for i, key in enumerate(("West", "East")):
        _, value, tag = cells._resolve_cell(table, i + 1, i, 1)
        rows.append(f"| {key} | {value}{tag} |")
    body = "\n".join(rows)
    report = header + body + "\n\n"
    text = f"The {name} column covers delayed parcels."
    assert await verify_numbers(ev, report + text) == [table.ref]
    for bad in (text.replace("24h", "48h"), text.replace(" column", " parcels"), text + " Total 24.",
                "Other results.\n" + text, "## Margin\n" + text, f"Loss was {name} USD.",
                f"The other_{name} field is absent.", f"The pre-{name} field is missing.",
                f"The ${name} column.", f"The +{name} column.", f"The {name} column-rate.",
                f"| region | {name} column |\n|---|---|\n| North | N/A |",
                f"The {name} column shows 24 hours."):
        with pytest.raises(AnalysisEvidenceError):
            await verify_numbers(ev, report + bad)
    for wrong_table in (header.replace(name, "count") + body, body, header, report.replace("14<!--", "15<!--")):
        with pytest.raises(AnalysisEvidenceError):
            await verify_numbers(ev, wrong_table + "\n\n" + text)
