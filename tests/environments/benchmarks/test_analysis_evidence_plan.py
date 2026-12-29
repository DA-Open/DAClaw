"""Population coverage is independent of per-group sizes and query aliases."""
from contextlib import closing
import json
import re
import sqlite3
from types import SimpleNamespace

import duckdb
import pytest

from environments.benchmarks.harness_product.demo import tool_text
from environments.benchmarks.harness_product.native_data import QUERY_REF, _project
from environments.benchmarks.harness_product.product import RecordingModel
from harness.contracts import Limits
from harness.runtime.models import ScriptedModelAdapter, result_step, tool_step
from harness.runtime.runner import _report_cell_menu, _sample_plan
from harness.tools.connectors.data import _connected, register_source
from harness.tools.connectors.data_sql import _query_review


def test_list_profile_distinguishes_empty_from_missing_without_previewing_members(tmp_path):
    path = tmp_path / "shifts.parquet"
    with duckdb.connect() as con:
        con.sql("""SELECT * FROM (VALUES (1, NULL), (2, []), (3, ['private row']), (4, []))
                   AS shifts(id, "eligible""staff")""").write_parquet(str(path))
    meta = register_source(path, "parquet", "shifts", [], None)
    receipt = _connected("shifts", meta, reused=False).summary
    assert "len(list)=0" in receipt
    assert "#2 NULL=1, []=2" in receipt and "private row" not in receipt
    assert "List columns" not in _connected("shifts", meta, reused=True).summary


@pytest.mark.parametrize("rows,items", [(2, "['staff']"), (2, "NULL::VARCHAR[]"), (2, "'[]'"), (10001, "[]::VARCHAR[]")])
def test_list_profile_skips_ordinary_or_large_sources(tmp_path, rows, items):
    path = tmp_path / "shifts.parquet"
    with duckdb.connect() as con:
        con.sql(f"SELECT {items} AS eligible FROM range({rows})").write_parquet(str(path))
    meta = register_source(path, "parquet", "shifts", [], None)
    assert "list_scope" not in meta


def test_secondary_schema_shares_only_whole_bounded_field_lists(tmp_path):
    path = tmp_path / "data.sqlite"
    with closing(sqlite3.connect(path)) as db:
        db.executescript('CREATE TABLE orders(id INTEGER); CREATE TABLE payments(net_amount REAL, label TEXT);'
                         "INSERT INTO payments VALUES(120.55,'private row');"
                         'CREATE TABLE suspicious("evil\nheader" TEXT);')
        db.execute("CREATE TABLE wide(" + ",".join(f"field_{i:04}_text TEXT" for i in range(100)) + ")")
    meta = register_source(path, "sqlite", "store", [], None)
    assert len(meta["extra_schema"]) <= 1024
    for reused in (True, False):
        text = _connected("store", meta, reused=reused).summary
        assert "store_payments columns: net_amount, label" in text
        assert not any(s in text for s in ["private row", "120.55", "evil", "field_0000"])


@pytest.mark.parametrize("sql", [
    "select count(distinct id) n from people where active",
    "select count(distinct id) filter(where active) n from people",
    "select count(distinct case when active then id end) n from people",
    "select count(distinct id) over () n from people",
    "select count(distinct id) n from (select * from people limit 1)",
    "select count(distinct id) n from people join shifts using(id)",
    "select count(distinct id) n from people using sample 5 rows",
    "with people as (select * from roster where active) select count(distinct id) n from people",
    "select count(distinct id) n from people group by all",
    "select 'count(distinct key)' as label, count(*) n from people",
    "select count(distinct id) n from people union all select 12",
])
def test_scope_never_promotes_filtered_or_unknown_counts(sql):
    with duckdb.connect(":memory:") as con:
        assert "distinct_scope" not in _query_review(con, sql, full_csv=False)


def test_sample_tracking_requires_visible_counts_for_the_same_table_and_key():
    run = SimpleNamespace(report_sources={}, query_capacity=4096, inspection_input=None,
                          reminders=SimpleNamespace(sent=set()))

    def observe(table, key, grouped=False, visible=True):
        with duckdb.connect(":memory:") as con:
            sql = f"SELECT count(distinct {key}) AS n FROM {table}" + (" GROUP BY day" if grouped else "")
            scope = _query_review(con, sql, full_csv=False)["distinct_scope"]
        ref = str(len(run.report_sources))
        run.report_sources[ref] = dict(id=ref, numeric_columns=[1] if visible else [])
        return _sample_plan(run, dict(query_ref=ref, row_count=1), scope)

    assert not observe("shops", "branch", visible=False)
    assert "per group only" in observe("shops", "branch", True)
    assert not observe("shops", "branch")
    offered = _report_cell_menu({"2": 1}, run.report_sources)
    assert "whole-table distinct cols 1" in offered and "branch={{cell:2:0:1}}" in offered
    assert not observe("shops", "branch", True)
    assert observe("plants", "branch", True) and observe("shops", "region", True)
    run.query_capacity = 0
    assert not observe("shops", "region", True)
    run.query_capacity = 4096
    run.reminders.sent.add("sample_plan")
    assert not observe("shops", "region", True)


def test_diagnostic_distinct_counts_warn_without_making_a_citation():
    run = SimpleNamespace(report_sources={}, query_capacity=4096, inspection_input=None,
                          reminders=SimpleNamespace(sent=set()))
    with duckdb.connect(":memory:") as con:
        query = "SELECT depot, count(DISTINCT parcel) AS n FROM scans GROUP BY 1 ORDER BY 1"
        scope = _query_review(con, query, full_csv=False)["distinct_scope"]
        receipt = dict(query_ref="probe", columns=["depot", "n"], row_count=2)
        # Equal marginal counts allow either shared or disjoint underlying sets.
        for last, total in [(2, 3), (4, 4)]:
            con.execute(f"CREATE OR REPLACE TABLE scans AS SELECT * FROM "
                        f"(VALUES (1,1),(1,2),(2,3),(2,{last})) t(depot,parcel)")
            assert con.execute(query).fetchall() == [(1, 2), (2, 2)]
            assert con.execute("SELECT count(DISTINCT parcel) FROM scans").fetchone() == (total,)
            assert "may recur" in _sample_plan(run, receipt, scope)
            assert not run.report_sources
        for patch in ({"row_count": 1}, {"row_count_capped": True}, {"columns": ["period", "n"]}):
            assert not _sample_plan(run, receipt | patch, scope)
        assert not _sample_plan(run, receipt, dict(scope, grouped=False))
        run.query_capacity = 0
        assert not _sample_plan(run, receipt, scope)
        run.query_capacity = 4096
        run.reminders.sent.add("sample_plan")
        assert not _sample_plan(run, receipt, scope)


def test_table_menu_reports_projection_cost_and_never_invents_an_offer():
    sources = {"a": dict(id="alpha", table="{{table:alpha}}", numeric_columns=[1, 3, 4]),
               "b": dict(id="beta", numeric_columns=[1, 3])}
    menu = _report_cell_menu({"a": 17, "b": 7}, sources)
    assert "{{table:alpha}} (51 cells)" in menu and "Max 128 cells including tables" in menu
    assert "beta cells only" in menu and "{{table:beta}}" not in menu


@pytest.mark.asyncio
@pytest.mark.parametrize("total_first", [False, True])
async def test_daily_counts_are_not_the_sample_size(tmp_path, total_first):
    paths, refs = [], []
    grouped = "SELECT day AS period, COUNT(DISTINCT shop) AS stores FROM sales GROUP BY 1 ORDER BY 1"
    total = "SELECT COUNT(DISTINCT shop) AS stores, COUNT(DISTINCT day) AS days FROM sales"
    def query(sql):
        return tool_step(("data.query", {"sql": sql}))

    def second(ctx):
        assert ("per group only" in tool_text(ctx)) == (not total_first)
        return query(grouped if total_first else total)

    def write(ctx):
        text = tool_text(ctx)
        assert text.count("per group only") == int(not total_first)
        refs.extend(QUERY_REF.findall(text))
        assert len(refs) == 2
        all_ref, daily = refs if total_first else refs[::-1]
        body = ("## Question\nStores?\n## Answer\nOverall\n{{table:" + all_ref +
                "}}\n\nBy date\n{{table:" + daily + "}}\n## Evidence\n" + "\n".join(refs))
        return tool_step(("artifacts.write", {"name": "analysis", "content": body}))

    def submit(ctx):
        notes = [m["content"] for m in ctx.messages if m.get("kind") == "analysis_submission_receipts"]
        if notes:
            ids = json.JSONDecoder().raw_decode(notes[-1].split("Artifact IDs: ", 1)[1])[0]
        else:
            ids = {"analysis": re.findall(r"wrote artifact 'analysis' as (art_\w+)", tool_text(ctx))[-1]}
        return result_step("Report ready.", ids, refs)

    steps = [lambda _: tool_step(("data.connect", {"path": paths[0]["path"], "name": "sales"})),
             query(total if total_first else grouped), second, write, submit]
    model = RecordingModel(ScriptedModelAdapter(steps, max_output_tokens=8192), 8, (), focus_report_edits=True)
    model.reserve_long_drafts()
    worker = tmp_path / "worker"
    worker.mkdir()
    csv = b"day,shop\n2025-01-01,A\n2025-01-01,B\n2025-01-02,B\n2025-01-02,C\n"
    result = await _project(worker.resolve(), model, "Compare overall and daily store counts.",
                            [("sales.csv", csv)], paths, limits=Limits(max_model_calls=8, max_tool_calls=9,
                                                                      max_total_tokens=140_000))
    assert result["verified"] and "| All rows of sales | 3 | 2 |" in result["answer"]
    assert all(f"| 2025-01-0{i} | 2 |" in result["answer"] for i in (1, 2))
    assert result["task"]["usage"]["tool_calls"] == 4 and len(model.calls) == 5
