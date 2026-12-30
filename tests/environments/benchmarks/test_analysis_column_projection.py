"""Column selection preserves every period, the original indexes and the verification boundary."""
import re
from types import SimpleNamespace
from unittest.mock import AsyncMock

import duckdb
import pytest

from environments.benchmarks.harness_product.demo import tool_text
from environments.benchmarks.harness_product.native_data import QUERY_REF, _project
from environments.benchmarks.harness_product.product import RecordingModel
from harness.contracts import Limits
from harness.results.checkers.analysis_artifacts import draft_text_issue
from harness.results.checkers.analysis_evidence import AnalysisEvidenceError, QueryTable
from harness.results.checkers.analysis_numbers import verify_numbers
from harness.results.checkers.analysis_preview import scoped_total
from harness.runtime.analysis_cells import CellBindingError, expand_cells, query_alias, replace_lines
from harness.runtime.models import ScriptedModelAdapter, result_step, tool_step
from harness.tools.connectors.data_sql import _query_review


@pytest.mark.parametrize("predicate", ["IS NULL", "IS NOT NULL"])
def test_null_diagnostic_does_not_change_distinct_scope(predicate):
    with duckdb.connect(":memory:") as db:
        db.execute("CREATE TABLE orders AS SELECT * FROM (VALUES ('A',1), ('A',NULL), ('B',7)) v(vendor,qty)")
        sql = ("SELECT count(distinct vendor) AS n, sum(case when qty " + predicate +
               " then 1 else 0 end) AS checked from orders")
        rewritten = scoped_total(sql)
        assert rewritten != sql
        assert db.execute(rewritten).fetchone() == (*db.execute(sql).fetchone(), "Input rows of orders")
        for bad in [sql + " WHERE qty IS NULL", sql.replace("qty ", "(SELECT 2) "), sql + " GROUP BY vendor",
                    sql.replace("qty ", "random() "), sql + " JOIN vendors USING(vendor)"]:
            assert scoped_total(bad) == bad


def test_restrict_rank_warning_to_a_filtered_scalar_subquery():
    with duckdb.connect(":memory:") as db:
        db.execute("CREATE TABLE bookings AS SELECT * FROM (VALUES (5), (7), (12)) AS b(day)")
        filtered = "SELECT row_number() over(order by day) AS position FROM bookings WHERE day=12"
        scalar = "SELECT (" + filtered + ")"
        measured = "SELECT seq FROM (SELECT day,row_number() over(order by day) AS seq FROM bookings) WHERE day=12"
        assert db.execute(scalar).fetchone() == (1,) and db.execute(measured).fetchone() == (3,)
        assert _query_review(db, scalar, full_csv=False).get("filtered_row_number")
        for sql in [filtered, measured, "SELECT (" + measured + ")", "SELECT '" + scalar + "'",
                    scalar.replace("row_number()", "avg(day)")]:
            assert not _query_review(db, sql, full_csv=False).get("filtered_row_number")


@pytest.mark.asyncio
async def test_selected_table_reorders_positions_and_still_enforces_provenance():
    task, ref = SimpleNamespace(id="t", goal="Compare traffic"), "art_" + "d"*32
    cols = ["cars", "location", "period", "buses", "trucks"]
    rows = [["3", "E", "Morning", "2", ""], ["7", "W", "Night", "1", "4"]]
    record = SimpleNamespace(columns=cols, row_count=2, row_count_capped=False, csv_ref="file.csv",
                             series_numeric_columns=["cars", "buses", "trucks"], sql="")
    ev = SimpleNamespace(task=task, table=AsyncMock(return_value=QueryTable(ref, record, rows)),
                         use_columns=lambda *args: None)
    token = "{{table:" + query_alias(task.id, ref)
    receipt = SimpleNamespace(data={"citation_rows": 2})

    async def render(text):
        return await expand_cells(text, task, ev, {ref: (None, receipt)}, sources={ref: {}}, stage=True)

    selected = token + ":5,1}}"
    value = await render(selected)
    assert value.startswith("| period | trucks | cars |\n|---|---|---|\n| Morning | — | 3<!--")
    assert await verify_numbers(ev, value) == [ref] and value.count("<!-- da-ref:") == 3
    with pytest.raises(AnalysisEvidenceError):
        await verify_numbers(ev, value.replace("| 7<!--", "| 9<!--"))
    for bad in ("}}", ":1,1}}", ":1,3}}", ":1,2}}", ":0}}", ":6}}", ":5}}", ":}}", ":2|3}}"):
        with pytest.raises(CellBindingError):
            await render(token + bad)
    with pytest.raises(CellBindingError, match="129 of 128"):
        await render(("{{cell:" + ref + ":0:1}}\n") * 125 + selected)
    record.row_count_capped = True
    with pytest.raises(CellBindingError):
        await render(selected)
    record.row_count_capped = False
    rows[1][2] = rows[0][2]
    with pytest.raises(CellBindingError):
        await render(selected)


@pytest.mark.asyncio
async def test_redundant_period_points_to_each_matching_verified_offer():
    task = SimpleNamespace(id="t", goal="Compare traffic.")
    cols = ["cars", "period", "buses"]
    record = SimpleNamespace(columns=cols, row_count=1, row_count_capped=False, csv_ref="file.csv",
                             series_numeric_columns=["cars", "buses"], sql="")
    refs = ["art_" + letter * 32 for letter in "ab"]
    rows = [["3", "AM", "8"]]
    ev = SimpleNamespace(task=task, table=AsyncMock(side_effect=lambda key: QueryTable(key, record, rows)),
                         use_columns=lambda *_: None)
    receipts = {ref: (None, SimpleNamespace(data={"citation_rows": 1})) for ref in refs}
    first, second = ["{{table:" + query_alias(task.id, ref) for ref in refs]
    whole, partial = first + "}}", second + ":3}}"
    sources = {refs[0]: {"table": whole}, refs[1]: {"table": partial}}

    async def render(text):
        return await expand_cells(text, task, ev, receipts, sources=sources, stage=True)

    original = "\n".join(["## Answer", "Traffic", first + ":1,2,3}}", "Buses", second + ":2,3}}", "## Evidence", *refs])
    with pytest.raises(CellBindingError) as failure:
        await render(original)
    pending = failure.value.pending
    assert re.findall(r"Answer (L\d+): [^{}]*?(\{\{table:[^{}]+\}\})", pending.table_issue) == [
        ("L2", whole), ("L4", partial)]
    fixed = pending.repair(task.id, pending.header + "\nL2|" + whole + "\nL4|" + partial)
    assert await verify_numbers(ev, await render(fixed)) == refs

    for bad in (first + ":2}}", first + ":2,3}}", first + ":2,3,1}}", first + ":1,2,2,3}}",
                first + ":1,2,3,4}}", second + ":2,1}}"):
        with pytest.raises(CellBindingError) as failure:
            await render(bad)
        assert "{{table:" not in str(failure.value)
    with pytest.raises(CellBindingError, match="129 of 128") as failure:
        await render(("{{cell:" + refs[0] + ":0:1}}\n") * 126 + original)
    assert whole not in str(failure.value) and partial not in str(failure.value)
    for missing in ({}, {"table": None}, {"table": second + "}}"}):
        sources[refs[0]] = missing
        with pytest.raises(CellBindingError, match="Period is included automatically") as failure:
            await render(first + ":1,2,3}}")
        assert "{{table:" not in str(failure.value)


@pytest.mark.asyncio
async def test_query_warns_about_a_misleading_result_unit_before_authoring(tmp_path):
    paths, refs = [], []
    sql = ("WITH d AS (SELECT lane, late_pct FROM parcels) SELECT 'All lanes' AS period, "
           "max(late_pct) AS max_late_pct, "
           "count(distinct case when late_pct > 8 then lane end) AS lanes_over_8pct FROM d")

    def revise(ctx):
        text = tool_text(ctx)
        assert "Unit conflict in preview columns (1-based): 3." in text
        assert "{{table:" not in text
        refs.extend(QUERY_REF.findall(text))
        return tool_step(("data.query", {"sql": sql.replace("lanes_over_8pct", "lanes_over_8pct_count")}))

    def draft(ctx):
        text = tool_text(ctx)
        assert text.count("Unit conflict in preview columns") == 1
        token, = re.findall(r"\{\{table:q[0-9a-f]{12}\}\}", text)
        refs.extend(QUERY_REF.findall(text))
        body = "## Question\nCompare lanes.\n## Answer\n" + token + "\n## Evidence\n" + refs[-1]
        return tool_step(("artifacts.write", {"name": "analysis", "content": body}))

    def submit(ctx):
        saved, = re.findall(r"wrote artifact 'analysis' as (art_\w+)", tool_text(ctx))
        return result_step("Report ready.", {"analysis": saved}, [refs[-1]])

    steps = [lambda _: tool_step(("data.connect", {"path": paths[0]["path"], "name": "parcels"})),
             tool_step(("data.query", {"sql": sql})), revise, draft, submit]
    model = RecordingModel(ScriptedModelAdapter(steps, max_output_tokens=8192), 7, (), focus_report_edits=True)
    model.reserve_long_drafts()
    root = tmp_path / "worker"
    root.mkdir()
    data = b"lane,late_pct\nNorth,10\nNorth,14\nEast,2\nWest,11\n"
    result = await _project(root.resolve(), model, "Compare late shipments across lanes.",
                            [("parcels.csv", data)], paths,
                            limits=Limits(max_model_calls=7, max_tool_calls=7, max_total_tokens=160_000))
    assert result["verified"] and "| All lanes | 14 | 2 |" in result["answer"]


@pytest.mark.asyncio
async def test_wide_warehouse_selects_own_columns_without_slicing_rows(tmp_path):
    paths, refs = [], []

    def draft(ctx):
        text = tool_text(ctx)
        refs.extend(QUERY_REF.findall(text))
        alias, = re.findall(r"\{\{table:(q[0-9a-f]{12}):2,3,4,5,6,7,8,9\}\}", text)
        assert "Whole verified preview" not in text
        body = ("## Question\nCompare sites.\n## Answer\nDaily shipments\n{{table:" + alias +
                ":10,2}}\n## Evidence\n" + refs[0])
        return tool_step(("artifacts.write", {"name": "analysis", "content": body}))

    def submit(ctx):
        saved, = re.findall(r"wrote artifact 'analysis' as (art_\w+)", tool_text(ctx))
        return result_step("Report ready.", {"analysis": saved}, refs)

    sql = "SELECT day AS period," + ",".join("shipment_" + chr(97+i) for i in range(9)) + " FROM parcels ORDER BY day"
    steps = [lambda _: tool_step(("data.connect", {"path": paths[0]["path"], "name": "parcels"})),
             tool_step(("data.query", {"sql": sql})), draft, submit]
    model = RecordingModel(ScriptedModelAdapter(steps, max_output_tokens=8192), 6, (), focus_report_edits=True)
    model.reserve_long_drafts()
    root = tmp_path / "worker"
    root.mkdir()
    headers = ",".join("shipment_" + chr(97+i) for i in range(9))
    data = "day," + headers + "\n" + "".join(
        f"2025-09-{i:02d}," + ",".join(str(i+j) for j in range(9)) + "\n" for i in range(1,17))
    result = await _project(root.resolve(), model, "Compare shipment volumes.",
                            [("parcels.csv", data.encode())], paths,
                            limits=Limits(max_model_calls=6, max_tool_calls=6, max_total_tokens=160_000))
    assert result["verified"] and "| period | shipment_i | shipment_a |" in result["answer"]
    assert all(f"| 2025-09-{i:02d} | {i+8} | {i} |" in result["answer"] for i in range(1,17))
    assert model.calls[2]["analysis_writes"][0]["cells_bound"] == 32


@pytest.mark.asyncio
async def test_dual_key_freight_bands_preserve_each_route_and_measure():
    task = SimpleNamespace(id="route", goal="Compare freight by zone and parcel class.")
    ref = "art_" + "a"*32
    sql = ("WITH shipments AS (SELECT class AS size, zone AS route, fee FROM freight) "
           "SELECT route, size AS period, sum(fee) AS fees FROM shipments GROUP BY size, route")
    rows = [["East", "<10", "13"], ["West", "<10", "13"], ["West", "10-19", "45"], ["East", "20+", "90"]]
    record = SimpleNamespace(columns=["route", "period", "fees"], series_numeric_columns=["fees"],
                             row_count=len(rows), row_count_capped=False, csv_ref="file.csv", sql=sql)
    ev = SimpleNamespace(task=task, table=AsyncMock(side_effect=lambda key: QueryTable(key, record, rows)),
                         use_columns=lambda *args: None, valid_query_tables=AsyncMock(return_value=[]))
    receipts = {ref: (None, SimpleNamespace(data={"citation_rows": len(rows)}))}
    token = "{{table:" + query_alias(task.id, ref) + "}}"

    async def render():
        return await expand_cells(token, task, ev, receipts, sources={ref: {}}, stage=True)

    text = await render()
    assert text.startswith("| period | route | fees |\n|---|---|---|\n| <10 | East | 13<!--")
    assert text.count("<!-- da-ref:") == len(rows) and await verify_numbers(ev, text) == [ref]
    for altered in (text.replace("East", "West", 1), text.replace("20+", "30+", 1),
                    text.replace("13<!--", "14<!--", 1), text.rsplit("\n", 1)[0], text + "\n| X |",
                    text + "\n\nFee was 9876.", text.replace("| route |", "| channel |")):
        with pytest.raises(AnalysisEvidenceError):
            await verify_numbers(ev, altered)
    # A complete verified block never authorizes a bare scope in another row.
    short = re.sub("dara_table_[a-z0-9_]+", "cost", text.splitlines()[2])
    with pytest.raises(AnalysisEvidenceError):
        await verify_numbers(ev, text + "\n\n| period | route | fees |\n|---|---|---|\n" + short)
    for altered in (sql.replace("class AS", "'<10' AS"), sql.replace("zone AS", "lower(zone) AS"),
                    sql.replace("size, route", "size, fee"), sql.replace("size, route", "ROLLUP(size, route)"),
                    sql.replace("shipments AS", "shipments(size, route, fee) AS"),
                    sql.replace("route, size AS", "upper(route) AS route, size AS")):
        record.sql = altered
        with pytest.raises(CellBindingError):
            await render()
    record.sql = sql
    for index, value in [(0, ""), (0, "East"), (0, "20"), (0, "East|West"), (0, "East  "),
                         (1, "12-18"), (1, "$10")]:
        row = rows[1 if index == 0 else 2]
        old, row[index] = row[index], value
        with pytest.raises(CellBindingError):
            await render()
        row[index] = old
    record.row_count_capped = True
    with pytest.raises(CellBindingError):
        await render()


@pytest.mark.asyncio
async def test_monthly_inventory_projection_binds_only_explicit_tables():
    task = SimpleNamespace(id="t", goal="Compare inventory.")
    cols = ["stock", "branch", "period", "reserved"]
    rows = [["17", "Lake", "2025-09", ""], ["17", "Hill", "2025-09", "2"], ["12", "Lake", "2025-10", "3"]]
    record = SimpleNamespace(columns=cols, row_count=3, row_count_capped=False, csv_ref="file.csv",
                             series_numeric_columns=["stock", "reserved"], sql="")
    ref, other = "art_" + "a"*32, "art_" + "b"*32
    ev = SimpleNamespace(task=task, table=AsyncMock(side_effect=lambda key: QueryTable(key, record, rows)),
                         use_columns=lambda *args: None)
    receipts = {key: (None, SimpleNamespace(data={"citation_rows": 3})) for key in [ref, other]}

    async def render(text):
        return await expand_cells(text, task, ev, receipts, sources={ref: {}, other: {}}, stage=True)

    token = "{{table:" + query_alias(task.id, ref)
    full = await render(token + "}}")
    assert await verify_numbers(ev, full) == [ref]
    # An explicit key must fail. Only suggest the author's verified numeric subset and order.
    for chosen, kept in (("2,1", "1"), ("3,4,1", "4,1"), ("4,2,3,1", "4,1")):
        original = "## Answer\nInventory\n" + token + ":" + chosen + "}}\n## Evidence\n" + ref
        with pytest.raises(CellBindingError) as failure:
            await render(original)
        pending = failure.value.pending
        suggestion, = re.findall(r"\{\{table:[^{}]+\}\}", pending.table_issue)
        assert suggestion == token + ":" + kept + "}}" and "Answer L2" in pending.table_issue
        fixed = pending.repair(task.id, pending.header + "\nL2|" + suggestion)
        assert fixed == original.replace(":" + chosen + "}}", ":" + kept + "}}")
        assert await draft_text_issue(ev, await render(fixed)) is None
    for chosen in ("2,4", "3,2", "2,1,1", "1,2,2", "2,1,5"):
        with pytest.raises(CellBindingError) as failure:
            await render(token + ":" + chosen + "}}")
        assert "same measures" not in str(failure.value)
    with pytest.raises(CellBindingError, match="129 of 128") as failure:
        await render(("{{cell:" + ref + ":0:1}}\n") * 123 + token + ":2,4,1}}")
    assert "same measures" not in str(failure.value)
    partial = await render(token + ":1}}")
    assert partial.startswith("| period | branch | stock |") and await verify_numbers(ev, partial) == [ref]
    manual = await render("| period | branch | stock |\n|---|---|---|\n| 2025-10 | Lake | {{cell:" + ref + ":2:1}} |")
    assert await verify_numbers(ev, manual) == [ref]
    for between in ("\n", "\n\n", "\nInventory by branch\n", "\n### Details\n"):
        both = await render(token + ":1}}" + between + token + ":4,1}}")
        assert "\n\n| period | branch | reserved | stock |" in both
        assert await verify_numbers(ev, both) == [ref]
    assert await verify_numbers(ev, "Inventory\n" + partial) == [ref]
    for space in ("\u00a0", "\u3000", "\u2028", "\u2029"):
        gap = "\n" + space + "\n"
        separated = await render(token + ":1}}" + gap + token + ":4,1}}")
        assert "\n\n| period | branch | reserved | stock |" in separated
        assert await verify_numbers(ev, separated) == [ref]
        with pytest.raises(CellBindingError):
            await render(token + ":1}}" + gap + "| 2025-09 | Hill | {{cell:" + ref + ":2:1}} | extra |")
        for merged in (partial + gap + full, manual + gap + full):
            with pytest.raises(AnalysisEvidenceError):
                await verify_numbers(ev, merged)
            assert await draft_text_issue(ev, "## Answer\n" + merged + "\n## Evidence\n" + ref)
    for edited in (manual + "\n" + partial, manual + "\nMore\n" + partial,
                   partial + "\n| 2025-09 | Hill |", partial + "\n" + full,
                   partial + "\n" + partial.splitlines()[2].replace("Lake", "Hill") + " extra |",
                   "<div hidden>\n" + partial + "\n</div>", "<![CDATA[\n\n" + partial + "\n\n]]>"):
        with pytest.raises(AnalysisEvidenceError):
            await verify_numbers(ev, edited)
    header, rule, first, second, third = full.splitlines()
    for changed in (first.replace("Lake", "East"), first.replace("Lake", ""), first.replace("Lake", "Hill"),
                    first.replace("2025-09", "September", 1), first.replace(ref, other), first.replace("—", "0"),
                    first.replace('"row":0', '"row":1'), second, ""):
        assert changed != first
        with pytest.raises(AnalysisEvidenceError):
            await verify_numbers(ev, full.replace(first, changed))
    for body in ([second, first, third], [first, second], [first, second, third, third],
                 [first, second.rsplit("|", 2)[0] + " | — |", third]):
        with pytest.raises(AnalysisEvidenceError):
            await verify_numbers(ev, "\n".join([header, rule, *body]))
    saved = "## Answer\n" + full + "\n## Evidence\n" + ref
    with pytest.raises(CellBindingError):
        replace_lines(saved, ["3|| 2025-09 | East | 17 | — |"])
    for suffix in (":2}}", ":4}}", ":3,4}}", ":1,1}}"):
        with pytest.raises(CellBindingError):
            await render(token + suffix)
    with pytest.raises(CellBindingError, match="129 of 128"):
        await render(("{{cell:" + ref + ":0:1}}\n") * 123 + token + "}}")
    # Repairing prose must still charge every projected cell, including gaps.
    with pytest.raises(CellBindingError) as failure:
        await render("## Answer\n" + token + "}}\n{{cell:" + ref + ":0:9}}\n## Evidence\n" + ref)
    pending = failure.value.pending
    line, = pending.repair_lines()
    replaced = pending.repair(task.id, pending.header + f"\nL{line}|" + ("{{cell:" + ref + ":0:1}} ") * 123)
    with pytest.raises(CellBindingError, match="128"):
        await render(replaced)
    rows[-1][2] = "September 2025"
    with pytest.raises(CellBindingError):
        await render(token + ":1}}")
    rows[-1][2] = "2025-10"
    cols[1] = "branch_token"
    with pytest.raises(CellBindingError):
        await render(token + ":1}}")
    cols[1] = "branch"
    for label in ("Lake", "", " Hill", "H"*41, "A|B", "<b>Hill", "Hill\nCity", "{{cell:bad}}",
                  "_Lake_", "West  Hill", "A&amp;B", "a"*32, "\u3164"):
        rows[1][1] = label
        with pytest.raises(CellBindingError):
            await render(token + ":1}}")


@pytest.mark.asyncio
async def test_monthly_inventory_offer_survives_a_saved_report_edit_and_submission(tmp_path):
    paths, refs = [], []

    def draft(ctx):
        text = tool_text(ctx)
        refs.extend(QUERY_REF.findall(text))
        token, = re.findall(r"\{\{table:q[a-f0-9]{12}:3,4\}\}", text)
        body = "## Question\nInventory?\n## Answer\nStock 98765\n" + token + "\n## Evidence\n" + refs[0]
        return tool_step(("artifacts.write", {"name": "analysis", "content": body}))

    def revise(ctx):
        saved, = re.findall(r"\{\{revise:(art_[a-f0-9]{32})\}\}", ctx.model_dump_json())
        body = "{{revise:" + saved + "}}\n1|Inventory by month"
        return tool_step(("artifacts.write", {"name": "analysis", "content": body}))

    def submit(ctx):
        saved = re.findall(r"wrote artifact 'analysis' as (art_\w+)", tool_text(ctx))
        assert len(saved) == 2, [m.get("kind") for m in ctx.messages]
        return result_step("Report ready.", {"analysis": saved[-1]}, refs)

    sql = "SELECT month AS period, branch, stock, reserved FROM inventory ORDER BY branch, period"
    steps = [lambda _: tool_step(("data.connect", {"path": paths[0]["path"], "name": "inventory"})),
             tool_step(("data.query", {"sql": sql})), draft, revise, submit]
    model = RecordingModel(ScriptedModelAdapter(steps, max_output_tokens=8192), 8, (), focus_report_edits=True)
    model.reserve_long_drafts()
    root = tmp_path / "worker"
    root.mkdir()
    data = b"month,branch,stock,reserved\n2025-09,Lake,17,\n2025-09,Hill,17,2\n2025-10,Lake,12,3\n"
    result = await _project(root.resolve(), model, "Compare inventory by branch and month.",
                            [("stock.csv", data)], paths,
                            limits=Limits(max_model_calls=8, max_tool_calls=8, max_total_tokens=160_000))
    assert result["verified"] and "Inventory by month" in result["answer"] and "98765" not in result["answer"]
    assert [line for line in result["answer"].splitlines() if line.startswith("|")] == [
        "| period | branch | stock | reserved |", "|---|---|---|---|",
        "| 2025-09 | Hill | 17 | 2 |", "| 2025-09 | Lake | 17 | — |", "| 2025-10 | Lake | 12 | 3 |",
    ]
