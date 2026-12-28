"""Observe structural window warnings without changing SQL, results, or the claim checks."""
import re

import pytest

from harness.contracts import Limits
from harness.runtime.models import ScriptedModelAdapter, result_step, tool_step
from harness.tools.connectors.data import file_digest
from harness.tools.connectors.data_sql import _query_review, execute
from harness.tools.connectors import data_sql
from environments.benchmarks.harness_product.demo import tool_text
from environments.benchmarks.harness_product.native_data import QUERY_REF, _project
from environments.benchmarks.harness_product.product import RecordingModel

DATA = b"period,units\n2026-01-01,20\n2026-03-01,30\n2026-03-31,40\n"
SQL = ("SELECT period, SUM(units) OVER (ORDER BY period ROWS BETWEEN 2 PRECEDING AND CURRENT ROW) "
       "AS total_units FROM sales ORDER BY period")


@pytest.mark.parametrize("expression,flags", [
    ("lag(units) over (order by period)", {"row_lag"}),
    ("avg(units) over (order by period rows between 1 preceding and current row)", {"bounded_rows"}),
    ("sum(units) over (order by period range between interval 1 day preceding and current row)", set()),
    ("'lag(units) over (order by period rows 1 preceding)'", set()),
    ("units /* lag(units) over (order by period) */", set()),
    ("try_cast(period AS DATE)", {"nullable_date_parse"}),
    ("try_strptime(CAST(period AS VARCHAR), '%Y-%m-%d')", {"nullable_date_parse"}),
    ("try_cast(units AS BIGINT)", set()),
    ("'try_strptime(period)' /* try_cast(units AS DATE) */", set()),
])
def test_query_review_is_structural(tmp_path, expression, flags):
    path = (tmp_path / "sales.csv").resolve()
    path.write_bytes(DATA)
    request = dict(statements=[f"SELECT period, {expression} AS result FROM sales ORDER BY period"],
                   sources=[dict(path=str(path), primary="sales", kind="csv")],
                   digests={str(path): file_digest(path)}, preview=10, rows=None, full_csv=False, series_columns=True)
    original, = execute(request)
    reviewed, = execute(dict(request, quality_review=True))
    assert original["csv"] == reviewed["csv"] and original["preview"] == reviewed["preview"]
    assert {k for k in ("row_lag", "bounded_rows", "nullable_date_parse") if reviewed["data_quality"].get(k)} == flags


def test_slow_source_keeps_structural_coverage_without_an_extra_scan(tmp_path, monkeypatch):
    path = (tmp_path / "orders.csv").resolve()
    path.write_text("d,sku\n2026-08-11,A\n12 Aug 2026,B\n", encoding="utf8")
    sql = ("SELECT try_cast(d AS DATE) AS period, count(distinct sku) AS n "
           "FROM orders GROUP BY 1 ORDER BY 1")
    request = dict(statements=[sql], sources=[dict(path=str(path), primary="orders", kind="csv")],
                   digests={str(path): file_digest(path)}, preview=10, rows=None, full_csv=False,
                   quality_review=True)
    times = iter((0, 5))
    monkeypatch.setattr(data_sql, "monotonic", lambda: next(times, 5))
    calls = []
    execute_sql = data_sql.run_readonly

    def record(con, statement, **kwargs):
        calls.append(statement)
        return execute_sql(con, statement, **kwargs)

    monkeypatch.setattr(data_sql, "run_readonly", record)
    result, = execute(request)
    assert calls == [sql] and result["row_count"] == 2
    assert result["data_quality"]["nullable_date_parse"] is True
    assert result["data_quality"]["distinct_scope"]["grouped"] is True


def test_same_rows_can_appear_in_two_different_comparison_groups():
    import duckdb

    with duckdb.connect(":memory:", config={"enable_external_access": False, "threads": 1}) as db:
        db.execute("create table visits as select * from (values (1, true, 9), (2, false, 12)) v(order_id, member, units)")
        first = "SELECT order_id FROM visits WHERE units BETWEEN 5 AND 10"
        second = "SELECT order_id FROM visits WHERE member = true"
        sql = first + " UNION ALL " + second
        assert db.execute(sql).fetchall() == [(1,), (1,)]
        assert _query_review(db, sql, full_csv=False).get("shared_filter_source")
        reverse = first + " UNION ALL SELECT order_id FROM visits WHERE true = member"
        assert db.execute(reverse).fetchall() == db.execute(sql).fetchall()
        assert _query_review(db, reverse, full_csv=False).get("shared_filter_source")
        for other in ("SELECT order_id FROM visits WHERE units > 10",
                      "SELECT order_id FROM visits WHERE 10 < units",
                      "SELECT order_id FROM visits WHERE units = order_id",
                      "SELECT order_id FROM clients WHERE member = true",
                      "SELECT order_id FROM visits WHERE 'member' = 'true'"):
            assert not _query_review(db, first + " UNION ALL " + other, full_csv=False).get("shared_filter_source")


def test_joined_comparisons_keep_membership_and_review_separate():
    import duckdb

    with duckdb.connect(":memory:", config={"enable_external_access": False, "threads": 1}) as db:
        db.execute("CREATE TABLE visits AS SELECT * FROM (VALUES (3, 1), (4, 2)) v(ticket, team)")
        db.execute("CREATE TABLE a AS SELECT 1 AS team")
        db.execute("CREATE TABLE b AS SELECT 1 AS team")
        before = "SELECT 'early' AS arm, v.ticket FROM visits v JOIN a ON a.team=v.team"
        after = "SELECT 'return' AS arm, t.ticket FROM visits t JOIN b ON b.team=t.team"
        both = before + " UNION ALL " + after
        compare = "WITH groups AS (" + both + ") SELECT arm, COUNT(*) FROM groups GROUP BY arm"
        assert db.execute(both).fetchall() == [("early", 3), ("return", 3)]
        for statement in (both, compare):
            assert _query_review(db, statement, full_csv=False).get("shared_join_source")
        # A shared input is a reason to check, not proof of overlap or authority to remove rows.
        db.execute("UPDATE b SET team = 2")
        assert db.execute(both).fetchall() == [("early", 3), ("return", 4)]
        for unrelated in (both.replace("visits t", "returns t"), both.replace("return'", "early'"),
                          both.replace("t.ticket", "b.team"), both.replace("UNION ALL", "UNION"),
                          "WITH spare AS (" + both + ") SELECT * FROM visits"):
            assert not _query_review(db, unrelated, full_csv=False).get("shared_join_source")


def test_global_window_denominator_can_reverse_regional_ranking():
    import duckdb

    with duckdb.connect(":memory:", config={"enable_external_access": False}) as db:
        db.execute("CREATE TABLE calls AS SELECT * FROM (VALUES ('A', 8, 100), ('B', 4, 10)) "
                   "AS x(region, lost, offered)")
        def query(denominator):
            return f"SELECT region, SUM(lost)/{denominator} AS rate FROM calls GROUP BY region ORDER BY 2 DESC"

        pooled = query("nullif(sum(sum(lost)) over (), 0)")
        within = query("sum(offered)")
        assert db.execute(pooled).fetchone()[0] == "A"
        assert db.execute(within).fetchone()[0] == "B"
        assert _query_review(db, pooled, full_csv=False)["global_denominator"]
        for sql in (within, query("sum(sum(lost)) OVER (PARTITION BY region)"),
                    query("sum(sum(lost)) OVER (ORDER BY region)"),
                    query("sum(sum(lost)) OVER (ROWS 1 PRECEDING)"),
                    query("sum(sum(lost)) OVER (ROWS UNBOUNDED PRECEDING)"),
                    query("sum(offered) /* / sum(sum(lost)) over () */"),
                    "SELECT sum(lost) OVER () FROM calls"):
            db.execute(sql).fetchall()
            assert "global_denominator" not in _query_review(db, sql, full_csv=False)


def test_explicit_lag_depth_comes_from_the_sql_not_the_column_alias():
    import duckdb

    with duckdb.connect(":memory:", config={"enable_external_access": False, "threads": 1}) as db:
        def inspect(expr):
            return _query_review(db, "SELECT " + expr + " FROM readings", full_csv=False)

        assert inspect("lag(units, 4) over (order by d) AS prev_9, lag(units, 2) over (order by d)")["lag_depth"] == 4
        assert "lag_depth" not in inspect("lag(units, n) over (order by d)")
        assert "lag_depth" not in inspect("'lag(units, 8) over (order by d)'")


@pytest.mark.asyncio
@pytest.mark.parametrize("history", ["rolling", "deep", "filtered"])
async def test_history_advice_once_and_author_selects_a_complete_window(tmp_path, history):
    paths, refs = [], []

    def draft(ctx):
        text = tool_text(ctx)
        assert text.count("Row offsets count observations") == int(history == "rolling")
        assert text.count("missing history") == 1
        assert text.count("Unrecognized dates become NULL") == 1
        assert text.count("Deepest explicit LAG here is 3 rows") == 1, text
        assert text.count("qualify for both") == 1
        assert text.count("one denominator across rows") == 1
        refs.extend(QUERY_REF.findall(text))
        assert len(refs) == 4
        body = ("## Question\nTotal?\n## Answer\nUnits through 2026-03-31: {{cell:" + refs[0] +
                ":2:2}}\n## Evidence\n" + refs[0])
        return tool_step(("artifacts.write", {"name": "analysis", "content": body}))

    def submit(ctx):
        ref, = re.findall(r"wrote artifact 'analysis' as (art_\w+)", tool_text(ctx))
        return result_step("Report ready.", {"analysis": ref}, [refs[0]])

    compare = ("SELECT period, lag(units,3) over (order by period) / sum(units) over () "
               "as prior FROM sales WHERE units > 10 "
               "UNION ALL SELECT period, units FROM sales WHERE period = DATE '2026-01-01'")

    def repeat(ctx):
        text = tool_text(ctx)
        assert len(QUERY_REF.findall(text)) == 2, text
        if history != "rolling":
            assert "rate denominators" in text, text
        return tool_step(("data.query", {"sql": compare}), ("data.query", {"sql": compare + " ORDER BY 1"}))

    first = SQL
    if history != "rolling":
        eligible = " FILTER (WHERE prior IS NOT NULL)" if history == "filtered" else ""
        first = ("WITH s AS (SELECT *, lag(units,3) OVER (ORDER BY period) AS prior FROM sales) "
                 "SELECT period, sum(units) OVER (ORDER BY period) AS total_units, "
                 f"avg(CASE WHEN units > prior THEN 1 ELSE 0 END){eligible} OVER () AS rise_rate "
                 "FROM s ORDER BY period")
    steps = [lambda _: tool_step(("data.connect", {"path": paths[0]["path"], "name": "sales"})),
             tool_step(("data.query", {"sql": first}),
                       ("data.query", {"sql": "SELECT try_cast(period AS DATE) AS period, "
                                       "lag(units) over (order by try_cast(period AS DATE)) AS prior FROM sales"})),
             repeat, draft, submit]
    model = RecordingModel(ScriptedModelAdapter(steps, max_output_tokens=4096), 5, ())
    model.reserve_long_drafts()
    model.focus_report_edits = True
    root = tmp_path / "worker"
    root.mkdir()
    result = await _project(root.resolve(), model, "Total units across all observations.", [("sales.csv", DATA)],
                            paths, limits=Limits(max_model_calls=10, max_tool_calls=12, max_total_tokens=240_000))
    assert result["verified"], result["task"]["error"]
    assert "90" in result["answer"]


def test_date_counts_are_scoped_to_the_same_input_and_rows(tmp_path):
    path = (tmp_path / "sales.csv").resolve()
    path.write_text("store,stamp,other,units\nA,2026-01-02,garbage,20\n"
                    "A,12 Feb 2026,garbage,30\nB,2026-03-31,garbage,40\n", encoding="utf8")
    request = dict(sources=[dict(path=str(path), primary="sales", kind="csv")],
                   digests={str(path): file_digest(path)}, preview=10, rows=None)

    def inspect(sql):
        original, = execute(dict(request, statements=[sql]))
        reviewed, = execute(dict(request, statements=[sql], quality_review=True))
        assert (original["csv"], original["preview"]) == (reviewed["csv"], reviewed["preview"])
        return reviewed["data_quality"]

    probe = ("SELECT store, count(distinct stamp), min(try_cast(stamp AS DATE)) AS first_seen, "
             "max(try_cast(stamp AS DATE)) AS last_seen FROM sales GROUP BY store ORDER BY 1")
    meta = inspect(probe)
    assert meta["raw_date_distinct"] and "date_count_gap" not in meta
    assert "calendar_grain" not in meta
    assert "calendar_grain" not in inspect(probe.replace("FROM sales", "FROM sales WHERE units > 0"))
    counts = "SELECT count(stamp), count(try_cast(stamp AS DATE)) FROM sales"
    assert inspect(counts)["date_count_gap"] and inspect(counts + " GROUP BY store ORDER BY store")["date_count_gap"]
    for sql in [counts + " WHERE units > 0", counts + " LIMIT 1",
                counts + " GROUP BY store HAVING count(*) > 1", counts.replace("try_cast(stamp", "try_cast(other"),
                counts.replace(" FROM", " FILTER (WHERE units > 20) FROM"),
                counts.replace("count(try", "count(distinct try"),
                counts.replace("try_cast(stamp AS DATE)", "try_strptime(stamp, ['%Y-%m-%d','%d %b %Y'])")]:
        assert "date_count_gap" not in inspect(sql)
    daily = "SELECT try_cast(stamp AS DATE) AS period, sum(units) FROM sales GROUP BY 1 ORDER BY 1"
    assert inspect(daily)["calendar_grain"]["missing_months"] == 1
