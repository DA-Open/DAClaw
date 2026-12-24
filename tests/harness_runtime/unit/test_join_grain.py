"""A bounded witness distinguishes header fanout from intended detail sums."""
from decimal import Decimal
from hashlib import sha256
from pathlib import Path

import pytest

from harness.tools.connectors import data_sql, join_grain


@pytest.fixture
def csv_sources(tmp_path):
    data = {
        "orders": "id,period,gross\nA,2031-04,88.25\nB,2031-04,88.25\nC,2031-04,127.40\n",
        "checks": "id,status,charge\nA,signed,17\nA,signed,17\nB,packed,10\nC,signed,2\nZ,signed,900\nZ,signed,900\n",
        "dimensions": "id,team\nA,North\nB,North\nC,South\n",
    }
    for name, text in data.items():
        (tmp_path / f"{name}.csv").write_text(text, encoding="utf-8")
    return [{"path": str(tmp_path / f"{name}.csv"), "kind": "csv", "primary": name, "tables": {name: name}}
            for name in data]


def _measure(csv_sources, statements, *, locked=True, quality=False):
    digests = {source["path"]: sha256(Path(source["path"]).read_bytes()).hexdigest()
               for source in csv_sources} if locked else {}
    return data_sql.execute({
        "sources": csv_sources, "statements": statements, "preview": 6, "rows": 6, "digests": digests, "quality_review": quality,
    })


def test_diagnostic_observes_only_filtered_matching_keys_and_the_summed_side(csv_sources):
    queries = [
        "SELECT sum(o.gross::DECIMAL(12,2)) AS total FROM orders o JOIN checks c ON c.id=o.id WHERE c.status='signed'",
        "SELECT sum(charge) FROM orders JOIN checks USING(id)",
        "SELECT sum(gross::DECIMAL(12,2)) FROM orders JOIN dimensions USING(id)",
        "SELECT sum(gross::DECIMAL(12,2)) FROM orders SEMI JOIN checks USING(id)",
        "WITH p AS (SELECT id, count(*) AS n FROM checks GROUP BY id) "
        "SELECT sum(gross::DECIMAL(12,2)) FROM orders JOIN p USING(id)",
        "SELECT SUM(DISTINCT gross::DECIMAL(12,2)) FROM orders JOIN checks USING(id)",
        "SELECT sum(gross::DECIMAL(12,2)) FROM orders JOIN checks USING(id) WHERE status='packed'",
        "SELECT sum(gross::DECIMAL(12,2)) FROM orders JOIN checks USING(id) WHERE status LIKE 'signed%'",
    ]
    flagged, detail, unique, semi, cte, distinct, filtered, unsupported = _measure(csv_sources, queries)
    assert flagged["rows"] == [(Decimal("303.90"),)]
    assert flagged["join_grain"] == {"status": "suspected", "findings": [
        {"table": "orders", "column": "gross", "other_table": "checks", "output_columns": ["total"],
         "matched_keys": 1, "max_matches": 2},
    ]}
    assert detail["rows"] == [(46,)] and detail["join_grain"] == {"status": "no_repeat_observed"}
    assert unique["rows"] == semi["rows"] == cte["rows"] == [(Decimal("303.90"),)]
    assert unique["join_grain"] == {"status": "no_repeat_observed"}
    assert "join_grain" not in semi
    assert cte["join_grain"] == {"status": "unknown", "reason": "query_shape"}
    assert distinct["rows"] == [(Decimal("215.65"),)]
    assert distinct["join_grain"] == {"status": "unknown", "reason": "aggregate_shape"}
    assert filtered["rows"] == [(Decimal("88.25"),)]
    assert filtered["join_grain"] == {"status": "no_repeat_observed"}
    assert unsupported["join_grain"] == {"status": "unknown", "reason": "filters"}
    assert unsupported["join_unchecked_columns"] == unsupported["columns"]
    old, = _measure(csv_sources, queries[:1], locked=False)
    assert old["rows"] == flagged["rows"] and "join_grain" not in old


def test_composite_join_matches_periods_and_excludes_partial_nulls(tmp_path, csv_sources):
    (tmp_path / "orders.csv").write_text("id,period,gross\nA,1,10\nA,2,20\nB,,50\n\"  \",3,5\n")
    (tmp_path / "checks.csv").write_text(
        "id,period,status\nA,1,x\nA,1,y\nA,2,x\nB,,x\nB,,y\n\"  \",3,x\n")
    query = "SELECT SUM(o.gross) AS total FROM orders o JOIN checks c "
    pair = "ON c.id=o.id AND o.period=c.period"
    using, filtered, partial, unsupported = _measure(csv_sources, [
        query + "USING(id,period)", query + pair + " WHERE c.status='x'",
        query + "ON o.id=c.id AND c.period IS NOT DISTINCT FROM o.period",
        query + "ON o.id=c.id OR c.period=o.period",
    ], quality=True)
    assert using["rows"] == [(45,)]
    witness, = using["join_grain"]["findings"]
    assert witness["matched_keys"] == 1 and witness["max_matches"] == 2
    orders, checks = using["join_coverage"]["sides"]
    assert (orders["null_key_rows"], checks["null_key_rows"]) == (1, 2)
    assert orders["matched_blank_rows"] == 1 and orders["matched_nonblank_rows"] == 2
    assert checks["repeated_keys"] == 1
    assert filtered["rows"] == [(35,)]
    assert filtered["join_grain"] == {"status": "no_repeat_observed"}
    for result in (partial, unsupported):
        assert result["join_grain"]["reason"] == "join_condition"


def test_mixed_unchecked_projection_cannot_claim_no_repeats(csv_sources):
    source = " FROM orders o JOIN checks c USING(id)"
    query = "SELECT sum(c.charge), "
    cast = "o.gross::DECIMAL(12,2)"
    rows = _measure(csv_sources, [
        query + f"COALESCE(SUM({cast}), 0)" + source,
        query + f"SUM({cast}) / 10000" + source,
        query + f"AVG({cast})" + source,
        "SELECT SUM(c.charge) / 10, SUM(o.gross::DECIMAL(12,2)) AS risky" + source,
        "SELECT o.period, CAST('batch' AS VARCHAR), SUM(c.charge)" + source + " GROUP BY o.period",
    ])
    assert rows[0]["rows"] == [(46, Decimal("392.15"))]
    assert all(row["join_grain"] == {"status": "unknown", "reason": "aggregate_shape"} for row in rows[:3])
    assert rows[3]["join_grain"]["status"] == "suspected"
    assert rows[3]["join_grain"]["findings"][0]["output_columns"] == ["risky"]
    assert rows[4]["join_grain"] == {"status": "no_repeat_observed"}


def test_budget_or_diagnostic_failure_does_not_replace_sql_result(csv_sources, monkeypatch):
    sql = "SELECT sum(gross::DECIMAL(12,2)) FROM orders JOIN checks USING(id)"
    checks = Path(next(source["path"] for source in csv_sources if source["primary"] == "checks"))
    with checks.open("a", encoding="utf-8") as handle:
        handle.write("Z,signed,900\n" * join_grain.MAX_SIDE_ROWS)
    row, = _measure(csv_sources, [sql])
    assert row["rows"] == [(Decimal("392.15"),)]
    assert row["join_grain"] == {"status": "unknown", "reason": "row_budget"}
    assert row["join_unchecked_columns"] == row["columns"]

    with monkeypatch.context() as bounded:
        bounded.setattr(join_grain, "MAX_INPUT_BYTES", 1)
        source, = _measure(csv_sources, [sql])
    assert source["rows"] == row["rows"]
    assert source["join_grain"] == {"status": "unknown", "reason": "source_budget"}
    assert source["join_unchecked_columns"] == source["columns"]

    with monkeypatch.context() as bounded:
        bounded.setattr(data_sql, "REVIEW_START_LIMIT_SECONDS", 0)
        deadline, = _measure(csv_sources, [sql])
    assert deadline["rows"] == row["rows"]
    assert deadline["join_grain"] == {"status": "unknown", "reason": "time_budget"}

    def fail_review(*args):
        raise ConnectionError("synthetic diagnostic failure")

    checks.write_text("id,status,charge\nA,signed,17\nA,signed,17\nB,packed,10\nC,signed,2\n", encoding="utf-8")
    with monkeypatch.context() as bounded:
        bounded.setattr(join_grain, "_profile", fail_review)
        unavailable, = _measure(csv_sources, [sql])
    assert unavailable["rows"] == row["rows"]
    assert unavailable["join_grain"] == {"status": "unknown", "reason": "diagnostic_unavailable"}
    assert unavailable["join_unchecked_columns"] == unavailable["columns"]


@pytest.mark.parametrize("clock", [[1.0, 3.0], [1.0, 2.99, 3.01]], ids=["before-schema", "before-profile"])
def test_late_review_only_maps_direct_sums_without_probing_sources(csv_sources, monkeypatch, clock):
    def no_probe(*args, **kwargs):
        pytest.fail("expired review must not read either side")

    monkeypatch.setattr(join_grain, "_profile", no_probe)
    ticks = iter(clock)
    monkeypatch.setattr(data_sql, "monotonic", lambda: next(ticks))
    select = "select sum(o.gross::decimal(12,2)) as total, max(c.charge) as largest "
    late, semi, literal = _measure(csv_sources, [
        select + "from orders o join checks c using(id) where c.status='signed'",
        "select sum(gross) from orders semi join checks using(id)",
        "select 'JOIN' as note, sum(gross) from orders",
    ])
    assert late["rows"] == [(Decimal("303.90"), 17)]
    assert late["join_grain"] == {"status": "unknown", "reason": "time_budget"}
    assert late["join_unchecked_columns"] == ["total"]
    assert "join_grain" not in semi and "join_grain" not in literal


def test_quoted_path_and_equality_filter_keep_the_same_scope(csv_sources):
    source = csv_sources[1]
    path = Path(source["path"])
    quoted = path.rename(path.with_name("user's [a,b].csv"))
    source["path"] = str(quoted)
    quoted.write_text("id,status,charge\nA,client's,1\nA,client's,2\nC,other,3\n", encoding="utf-8")
    row, = _measure(csv_sources, [
        "select sum(gross::decimal(12,2)) as revenue from orders join checks using(id) where status='client''s'"
    ])
    assert row["rows"] == [(Decimal("176.50"),)]
    assert row["join_grain"]["findings"][0]["output_columns"] == ["revenue"]
    with data_sql.open_readonly([data_sql.ReadonlySource(quoted, "csv", "checks")]) as con:
        paths = con.execute("select current_setting('allowed_paths')").fetchone()[0]
        assert list(map(Path, paths)) == [quoted]
        assert not con.execute("select current_setting('enable_external_access')").fetchone()[0]
        with pytest.raises(ValueError, match="null byte"):
            data_sql.run_readonly(con, "select 1\x00 as incomplete")


def test_typed_filters_and_uncertain_mixed_join_do_not_share_a_verdict(csv_sources):
    source = csv_sources[1]
    Path(source["path"]).write_text("id,ok,n\nA,true,1\nA,true,1\nB,false,2\n", encoding="utf-8")
    base = "select sum(o.gross::decimal(12,2)) as amount from orders o join checks c using(id) where "
    simple, cast_bool, mixed = _measure(csv_sources, [
        base + "c.n=1",
        base + "c.ok=true and c.n=1",
        base + "c.n=1 and exists(select 1 from dimensions d where d.id=o.id)",
    ])
    assert simple["rows"] == cast_bool["rows"] == mixed["rows"] == [(Decimal("176.50"),)]
    assert simple["join_grain"]["status"] == "suspected"
    # This DuckDB version parses TRUE as CAST('t' AS BOOLEAN), not a plain literal.
    for unsupported in (cast_bool, mixed):
        assert unsupported["join_grain"] == {"status": "unknown", "reason": "filters"}
        assert unsupported["join_unchecked_columns"] == ["amount"]
