"""Offline SQL scope, numeric preview projection, and calendar evidence."""
from types import SimpleNamespace
from unittest.mock import AsyncMock

import duckdb
import pytest

from harness.results.checkers.analysis_evidence import AnalysisEvidenceError, QueryTable
from harness.results.checkers.analysis_numbers import verify_numbers
from harness.results.checkers.analysis_preview import scoped_total
from harness.runtime.analysis_cells import CellBindingError, expand_cells, query_alias
from harness.tools.connectors.data import run_readonly
from harness.tools.connectors.data_sql import _calendar_grain, _query_review


@pytest.mark.parametrize("sql", [
    "SELECT count(DISTINCT CAST(day AS VARCHAR)) AS n_dates, count(*) AS n FROM events",
    "SELECT sum(CASE WHEN cost > 0 THEN 1 ELSE 0 END) AS paid, avg(cost) AS mean FROM events",
    "SELECT count(DISTINCT CASE WHEN cost > 0 THEN CAST(day AS DATE) END) AS paid_days FROM events",
])
def test_scoped_expressions_preserve_results(sql):
    with duckdb.connect(':memory:') as con:
        con.execute("CREATE TABLE events(day DATE, cost INTEGER)")
        con.execute("INSERT INTO events VALUES ('2025-01-10',4),('2025-01-10',0),('2025-03-01',3),(NULL,NULL)")
        raw = con.execute(sql).fetchall()
        scoped = scoped_total(sql)
        rows = con.execute(scoped).fetchall()
        assert scoped != sql and scoped_total(scoped) == scoped
        assert [r[:-1] for r in rows] == raw
        assert con.description[-1][0] == 'period' and rows[0][-1].endswith("rows of events")


@pytest.mark.parametrize("expr", [
    "sum(CASE WHEN x > 0 THEN (SELECT 1) END)", "sum(1)", "sum(cast(7 as int))",
    "count(distinct random())", "count(cast(x as int)) filter(where x>0)",
    "max(x) over ()", "count(case when x>0 then uuid() end)",
])
def test_do_not_label_unproven_totals(expr):
    sql = f"select {expr} as n from inventory"
    assert scoped_total(sql) == sql


def test_complete_results_distinguish_rows_observations_and_calendar_months():
    sample = SimpleNamespace(columns=['event'], capped=False, rows=[('2025-01-01',),('2025-01-01',),
                                                                    ('2025-01-30',),('2025-03-31',)])
    assert _calendar_grain(sample)['calendar_grain'] == dict(column=1, dates=3, months=2, missing_months=1)
    sample.capped = True
    assert not _calendar_grain(sample)
    sample.capped = False
    sample.rows = [('2025-01-01',), ('2025-02-28',)]
    assert not _calendar_grain(sample)
    sample.rows += [('unknown',), ('2025-05-20',)]
    assert not _calendar_grain(sample)


def test_calendar_review_is_not_spent_on_a_preview_of_dispatches():
    with duckdb.connect(':memory:') as con:
        con.execute("CREATE TABLE dispatches(d DATE, units INT)")
        con.execute("INSERT INTO dispatches VALUES ('2025-01-01',2), ('2025-01-20',4), ('2025-03-01',6)")

        def review(sql):
            return _query_review(con, sql, full_csv=False, result=run_readonly(con, sql))

        ordered = "SELECT d, lag(units, 2) OVER (ORDER BY d) FROM dispatches ORDER BY d"
        for clause in ("LIMIT 2", "FETCH FIRST 2 ROWS ONLY", "OFFSET 1", "LIMIT 70 PERCENT"):
            facts = review(ordered + " " + clause)
            assert facts["lag_depth"] == 2
            assert "calendar_grain" not in facts
        for clause in ("USING SAMPLE 3 ROWS", "TABLESAMPLE RESERVOIR (3 ROWS)"):
            assert "calendar_grain" not in review("SELECT d FROM dispatches " + clause)

        expected = dict(column=1, dates=3, months=2, missing_months=1)
        for clause in ("", " LIMIT 30", " LIMIT ALL", " OFFSET 0", " /* LIMIT 2 */"):
            assert review(ordered + clause)["calendar_grain"] == expected
        assert review("WITH unused AS (SELECT 1 LIMIT 1) " + ordered)["calendar_grain"] == expected
        assert review("SELECT d, 'sample' AS \"limit\" FROM dispatches")["calendar_grain"] == expected


@pytest.mark.asyncio
async def test_rejected_tables_point_to_original_answer_lines_without_expanding_valid_rows():
    from harness.runtime.analysis_cells import PendingReport

    ref = "art_" + "a"*32
    task = SimpleNamespace(id="queue", goal="Requests by week")
    rec = SimpleNamespace(columns=["period", "opened"], row_count=2, row_count_capped=False,
                          series_numeric_columns=["opened"], csv_ref="queue.csv", sql="")
    table = QueryTable(ref, rec, [["Monday", "3"], ["Tuesday", "7"]])
    ev = SimpleNamespace(task=task, table=AsyncMock(return_value=table))
    receipt = SimpleNamespace(data={"citation_rows": 2})
    alias = query_alias(task.id, ref)
    valid = "{{table:" + alias + "}}"
    other = "{{table:art_" + "b"*32 + "}}"
    text = "## Question\nQueue\n## Answer\n" + valid + "\nInline " + valid + "\n" + other + "\n## Evidence\nSource"
    async def expand(value):
        return await expand_cells(value, task, ev, {ref:(None,receipt)}, sources={ref:{}}, stage=True)

    with pytest.raises(CellBindingError) as caught:
        await expand(text)
    message = str(caught.value)
    assert "Answer L2: malformed or inline" in message and "Answer L3: no bindable" in message
    assert "Answer L1" not in message and other not in message
    draft = PendingReport(task.id, "key", text, {}, message)
    corrected = draft.repair(task.id, draft.header + "\nL2|Requests by day.\nL3|No detail available.")
    assert (await expand(corrected)).count("<!-- da-ref:") == 2
    with pytest.raises(CellBindingError, match="Answer L3: no bindable"):
        await expand(draft.repair(task.id, draft.header + "\nL2|Requests by day."))


@pytest.mark.asyncio
async def test_complete_numeric_table_uses_actual_rows_and_checks_axis_and_headers():
    ref = "art_" + "a"*32
    task = SimpleNamespace(id="stock", goal="Orders by window")
    cols = ["sold", "period", "returns_gt5"]
    record = SimpleNamespace(columns=cols, row_count=2, row_count_capped=False, csv_ref="stock.csv",
                             series_numeric_columns=['sold','returns_gt5'],sql="")
    table = QueryTable(ref, record, [["20","3_weeks_before_entry","4"],["20","2_weeks_after_entry","1"]])
    ev = SimpleNamespace(task=task, table=AsyncMock(return_value=table), valid_query_tables=AsyncMock(return_value=[table]),
                         use_columns=lambda *args: None)
    receipt = SimpleNamespace(data={"citation_rows":2})
    key = query_alias(task.id,ref)
    async def render(alias=key):
        return await expand_cells("{{table:"+alias+"}}", task, ev, {ref:(None,receipt)}, sources={ref:{}},stage=True)
    answer = await render()
    assert answer.count("<!-- da-ref:") == 4 and answer.startswith("| period | sold | returns_gt5 |")
    assert await verify_numbers(ev,answer) == [ref]
    projected = "{{table:"+key+"}}"
    explicit = "{{cell:"+key+":0:1}}\n"
    with pytest.raises(CellBindingError, match="adds 4 cells, reaching 129 of 128") as rejected:
        await expand_cells(explicit*125 + projected, task, ev, {ref:(None,receipt)}, sources={ref:{}}, stage=True)
    assert rejected.value.code == "cell_preview"
    with pytest.raises(CellBindingError, match="reaching 133 of 128"):
        await expand_cells(explicit*125 + projected + "\n" + projected, task, ev,
                           {ref:(None,receipt)}, sources={ref:{}}, stage=True)
    allowed = await expand_cells(explicit*124 + projected, task, ev, {ref:(None,receipt)}, sources={ref:{}}, stage=True)
    assert allowed.count("<!-- da-ref:") == 128
    for bad in [answer.replace('returns_gt5','returns_gt9',1),answer.replace('3_weeks','7_weeks',1),
                answer.replace('| 20<!--','| 23<!--',1),answer.replace('sold |','sold 70 |',1)]:
        with pytest.raises(AnalysisEvidenceError):
            await verify_numbers(ev,bad)
    with pytest.raises(CellBindingError):
        await render(query_alias('other',ref))
    receipt.data['citation_rows']=1
    with pytest.raises(CellBindingError):
        await render()
    receipt.data['citation_rows']=2
    record.row_count_capped=True
    with pytest.raises(CellBindingError):
        await render()
    record.row_count_capped=False
    table.rows[1][2]=""
    missing = await render()
    assert " | — |" in missing and missing.count("<!-- da-ref:") == 3
    assert await verify_numbers(ev,missing) == [ref]
    table.rows.reverse()
    table.rows[0][1] = "All rows of inventory2024"
    first_gap = await render()
    assert await verify_numbers(ev,first_gap) == [ref]
    for bad in (first_gap.replace("inventory2024", "inventory2025", 1),
                first_gap.replace("returns_gt5", "returns_gt6", 1)):
        with pytest.raises(AnalysisEvidenceError):
            await verify_numbers(ev, bad)
    table.rows.reverse()
    table.rows[1][1] = "2_weeks_after_entry"
    table.rows[1][2]="nan"
    with pytest.raises(CellBindingError):
        await render()
    table.rows[1][2]="1"
    for value in ["hidden|cell","{{cell:qaaaaaaaaaaaa:0:1}}","3_weeks_before_entry"]:
        table.rows[1][1]=value
        with pytest.raises(CellBindingError):
            await render()


@pytest.mark.asyncio
async def test_price_inline_selection_and_explicit_cells_before_author_retries():
    ref = "art_" + "c"*32
    task = SimpleNamespace(id="water", goal="Meter readings")
    record = SimpleNamespace(columns=["period", "usage", "flow"], row_count=2, row_count_capped=False,
                             series_numeric_columns=["usage", "flow"], csv_ref="meter.csv", sql="")
    table = QueryTable(ref, record, [["Morning", "8", "3"], ["Night", "5", ""]])
    ev = SimpleNamespace(task=task, table=AsyncMock(return_value=table))
    receipt = SimpleNamespace(data={"citation_rows": 2})
    alias = query_alias(task.id, ref)
    token = "{{table:" + alias + ":2,3}}"
    explicit = ("{{cell:" + alias + ":0:2}}\n") * 125

    async def expand(text):
        return await expand_cells(text, task, ev, {ref: (None, receipt)}, sources={ref: {}}, stage=True)

    with pytest.raises(CellBindingError) as caught:
        await expand("## Answer\nReadings " + token + "\n" + explicit)
    assert caught.value.requested == 129
    assert "Answer L1: malformed or inline" in str(caught.value)
    assert "125 individual cells" in str(caught.value) and "2 rows × 2 columns" in str(caught.value)
    with pytest.raises(CellBindingError, match="129 of 128"):
        await expand(token + "\n" + explicit)
    limited = await expand(token.replace(":2,3", ":2") + "\n" + explicit)
    assert limited.count("<!-- da-ref:") == 127
