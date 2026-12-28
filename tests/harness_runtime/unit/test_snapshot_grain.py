"""A frozen table remains a bounded input when it came from a database snapshot."""
from contextlib import closing
from hashlib import sha256
import sqlite3

import pytest

from harness.tools.connectors import data_sql, join_grain

from .test_postgres_snapshot import snapshot


def test_sqlite_snapshot_is_visible_to_daclaw_cursors_only_within_task(tmp_path):
    from agent.data_agent.engine import DataEngine
    from harness.tools.connectors.data import ReadonlySource, open_readonly, run_readonly

    entry = _request(tmp_path)["sources"][1]
    source = ReadonlySource(**(entry | {"path": tmp_path / "audit.sqlite"}))
    with open_readonly([source]) as con, open_readonly([]) as other:
        engine = DataEngine(restore_sources=False, connection=con)
        sqls = ["SELECT count(*) FROM seen", "SELECT sum(k) FROM seen WHERE result='ok'"]
        serial = [run_readonly(con, sql).rows[0][0] for sql in sqls]
        assert [r.rows[0][0] for r in engine.run_queries_parallel(sqls)] == serial == [4, 3]
        assert other.execute("SHOW TABLES").fetchall() == []
        assert con.execute("SHOW TABLES").fetchall() == [("seen",)]
        assert not con.execute("SELECT current_setting('enable_external_access')").fetchone()[0]


def _request(tmp_path, *, other="seen", extra=0):
    stock = tmp_path / "stock.pgdump"
    stock.write_bytes(snapshot("1\t20\n2\t30\n3\t15\n\\N\t5\n", "sku bigint, units bigint"))
    audit = tmp_path / "audit.sqlite"
    with closing(sqlite3.connect(audit)) as db, db:
        db.execute("CREATE TABLE visits (k INTEGER, result TEXT)")
        db.executemany("INSERT INTO visits VALUES (?, ?)", [(1, "ok"), (1, "retry"), (2, "ok"), (None, "ok")])
        db.executemany("INSERT INTO visits VALUES (?, ?)", ((n + 10, "other") for n in range(extra)))
    sql = f"SELECT SUM(s.units) AS total FROM inventory s JOIN {other} v ON s.sku=v.k"
    return {
        "sources": [
            {"kind": "pgdump", "path": str(stock), "primary": "inventory", "tables": {"bins": "inventory"}},
            {"kind": "sqlite", "path": str(audit), "primary": other, "tables": {"visits": other}},
        ],
        "statements": [sql, sql + " WHERE v.result='ok'"],
        "digests": {str(p): sha256(p.read_bytes()).hexdigest() for p in (stock, audit)},
        "preview": 6, "rows": 6, "quality_review": True,
    }


@pytest.mark.parametrize("other", ["seen", "l_sample", "l_selected", "l_counts", "r_sample"])
def test_snapshot_review_counts_repetition_before_the_sum_and_keeps_the_query(tmp_path, other):
    req = _request(tmp_path, other=other)
    raw = data_sql.execute(req | {"digests": {}})
    repeated, filtered = data_sql.execute(req)
    assert [r["csv"] for r in raw] == [repeated["csv"], filtered["csv"]]
    assert repeated["rows"] == [(70,)] and filtered["rows"] == [(50,)]
    assert repeated["join_grain"] == {"status": "suspected", "findings": [
        {"table": "inventory", "column": "units", "other_table": other,
         "output_columns": ["total"], "matched_keys": 1, "max_matches": 2},
    ]}
    coverage = repeated["join_coverage"]
    assert coverage["sum_inputs"][0]["extra_terms"] == 1
    assert [s["null_key_rows"] for s in coverage["sides"]] == [1, 1]
    assert filtered["join_grain"] == {"status": "no_repeat_observed"}
    assert all("join_grain" not in r for r in raw)


def test_snapshot_review_keeps_scan_and_version_limits(tmp_path):
    req = _request(tmp_path, extra=join_grain.MAX_SIDE_ROWS)
    for result in data_sql.execute(req):
        assert result["join_grain"] == {"status": "unknown", "reason": "row_budget"}
        assert "join_coverage" not in result and result["join_unchecked_columns"] == ["total"]
    (tmp_path / "stock.pgdump").write_bytes(snapshot("1\t4\n", "sku bigint, units bigint"))
    with pytest.raises(ValueError, match="source changed"):
        data_sql.execute(req)


def test_mixed_aggregation_maps_only_unchecked_sums_to_their_outputs(tmp_path):
    req = _request(tmp_path)
    tail = " FROM inventory s JOIN seen v ON s.sku=v.k"
    mixed, risky, unrelated = data_sql.execute(req | {"statements": [
        "SELECT SUM(s.units+1) AS net, SUM(v.k) AS direct, MAX(s.units) AS largest" + tail,
        "SELECT SUM(s.units) AS expanded, COALESCE(SUM(v.k),0) AS wrapped" + tail,
        "SELECT (SELECT SUM(units) FROM inventory) AS separate, MAX(v.k) AS peak" + tail,
    ]})
    assert mixed["rows"] == [(73, 4, 30)]
    assert mixed["join_grain"] == {"status": "unknown", "reason": "aggregate_shape"}
    assert mixed["join_unchecked_columns"] == ["net"]
    assert risky["join_grain"]["findings"][0]["output_columns"] == ["expanded"]
    assert risky["join_unchecked_columns"] == ["wrapped"]
    assert "join_unchecked_columns" not in unrelated


def test_unresolved_join_sums_keep_unique_columns_without_mutating_results(tmp_path):
    req = _request(tmp_path)
    source = " FROM inventory JOIN seen v ON inventory.sku=v.k"
    statements = [
        "SELECT SUM(units) OVER() AS total" + source,
        "SELECT MAX(v.k), " + ", ".join(f"SUM(units) AS x{i}" for i in range(5)) + source,
        "SELECT SUM(units+1) AS net, SUM(main.inventory.units) AS raw" + source,
        "SELECT SUM(units+1) AS net, SUM(units) AS dup, SUM(v.k) AS dup" + source,
        "WITH joined AS (SELECT units" + source + ") SELECT SUM(units) AS total FROM joined",
        "SELECT SUM(units) AS total" + source + " HAVING COUNT(*)>0",
    ]
    req["statements"] = statements
    results = data_sql.execute(req)
    plain = data_sql.execute(req | {"digests": {}})
    assert [r["csv"] for r in plain] == [r["csv"] for r in results]
    for row in results:
        assert row["join_grain"]["status"] == "unknown"
    assert [set(row.get("join_unchecked_columns", ())) for row in results] == [
        {"total"}, {f"x{i}" for i in range(5)}, {"raw", "net"}, {"net"}, {"total"}, {"total"},
    ]


def test_presence_filter_preserves_existing_fanout_only_on_its_left(tmp_path):
    req = _request(tmp_path)
    src = " FROM inventory s JOIN seen v ON s.sku=v.k"
    statements = [
        "SELECT SUM(s.units) AS total" + src + " SEMI JOIN inventory c ON s.sku=c.sku",
        "WITH combined AS (SELECT s.sku, s.units" + src + ") SELECT SUM(x.units) AS total "
        "FROM combined x ANTI JOIN inventory c ON x.sku=c.sku AND c.sku=3",
        "SELECT SUM(units) AS direct FROM inventory SEMI JOIN (SELECT s.sku" + src + ") x USING(sku)",
    ]
    semi, anti, direct = data_sql.execute(req | {"statements": statements})
    for row in (semi, anti):
        assert row["rows"] == [(70,)]
        assert row["join_grain"] == {"status": "unknown", "reason": "query_shape"}
        assert row["join_unchecked_columns"] == ["total"]
    assert direct["rows"] == [(50,)]
    assert "join_unchecked_columns" not in direct and "join_grain" not in direct


def test_round_with_another_aggregate_is_not_a_simple_sum(tmp_path):
    req = _request(tmp_path)
    row, = data_sql.execute(req | {"statements": [
        "SELECT ROUND(SUM(v.k), CAST(SUM(s.units) AS INTEGER)) AS complex_amount, "
        "ROUND(SUM(v.k), 2) AS direct FROM inventory s JOIN seen v ON s.sku=v.k",
    ]})
    assert row["rows"] == [(4, 4)]
    assert row["join_grain"] == {"status": "unknown", "reason": "aggregate_shape"}
    assert row["join_unchecked_columns"] == ["complex_amount"]
    assert row["join_coverage"]["sum_inputs"][0]["output_columns"] == ["direct"]


def test_union_input_checks_each_used_branch_without_following_cte_cycles(tmp_path):
    req = _request(tmp_path)
    joined = "SELECT s.units FROM inventory s JOIN seen v ON s.sku=v.k"
    queries = [
        "WITH u AS (SELECT units FROM inventory WHERE sku=3 UNION ALL " + joined + ") "
        "SELECT SUM(units) AS total FROM u",
        "WITH RECURSIVE u(units, depth) AS (SELECT s.units, 1 FROM inventory s JOIN seen v ON s.sku=v.k "
        "UNION ALL SELECT units, depth + 1 FROM u WHERE depth < 2) SELECT SUM(units) AS total FROM u",
        "WITH unused AS (" + joined + "), u AS (SELECT units FROM inventory WHERE sku=1 "
        "UNION ALL SELECT units FROM inventory WHERE sku=2) SELECT SUM(units) AS total FROM u",
    ]
    rows = data_sql.execute(req | {"statements": queries})
    assert [r["rows"] for r in rows] == [[(85,)], [(140,)], [(50,)]]
    for r in rows[:2]:
        assert r["join_grain"] == {"status": "unknown", "reason": "query_shape"}
        assert r["join_unchecked_columns"] == ["total"]
    assert "join_grain" not in rows[2] and "join_unchecked_columns" not in rows[2]


def test_unrelated_join_and_unlocked_inputs_never_attest_to_a_sum(tmp_path):
    req = _request(tmp_path)
    src = " FROM inventory s JOIN seen v ON s.sku=v.k"
    sql = "SELECT SUM(s.units+1) AS net"
    unused, presence = data_sql.execute(req | {"statements": [
        "WITH unrelated AS (SELECT *" + src + ") " + sql + " FROM inventory s",
        "WITH candidates AS (SELECT s.units" + src.replace("JOIN", "SEMI JOIN") + ") "
        "SELECT SUM(units) AS total FROM candidates",
    ]})
    assert all("join_unchecked_columns" not in row for row in (unused, presence))
    del req["digests"][str(tmp_path / "audit.sqlite")]
    partial, = data_sql.execute(req | {"statements": [sql + src], "quality_review": False})
    assert "join_unchecked_columns" not in partial
    assert partial["join_grain"] == {"status": "unknown", "reason": "source_version"}
