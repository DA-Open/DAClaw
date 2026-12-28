"""Read-only SQL hints on locked, interactive queries."""

from hashlib import sha256
from unittest.mock import Mock

import duckdb

from harness.tools.connectors.data import ReadonlySource
from harness.tools.connectors.data_sql import _sql_hints, execute


def test_calendar_drift_in_repeated_entity_snapshots():
    from datetime import date
    from harness.tools.connectors.data_sql import _calendar_drift

    assert _calendar_drift([("2023-04-01",), ("2023-01-31",), ("2023-03-02",), ("2023-03-02",)])
    assert _calendar_drift([(date(2024, 5, 1),), (date(2024, 5, 31),), (date(2024, 6, 30),)])
    assert not _calendar_drift([("2023-01-31",), ("2023-02-28",), ("2023-03-31",)])
    assert not _calendar_drift([("2023-01-31",), ("2023-02-30",), (None,)])
    assert not _calendar_drift([("2023-04-01",), ("2023-04-02",), ("2023-04-03",)])


def test_only_reachable_row_windows_prompt_calendar_review(tmp_path):
    path = tmp_path / "plant.csv"
    path.write_bytes(b"stamp,level\n2025-01-30,2\n2025-03-01,4\n2025-03-31,8\n")
    queries = [
        "select lag(level) over (order by stamp) from plant",
        "select sum(level) over (order by stamp rows 1 preceding) from plant",
        "select 'lead(level)' from plant -- lag(stamp)",
        "with ignored as (select lag(level) over () from plant) select level from plant",
        "with ranked as (select row_number() over (order by stamp) as i from plant) select i from ranked",
        "select sum(level) over (order by stamp range between interval 1 month preceding and current row) from plant",
    ]
    request = dict(sources=[dict(primary="plant", kind="csv", path=str(path))],
                   statements=queries, preview=3, rows=3, digests={str(path): sha256(path.read_bytes()).hexdigest()})
    raw, checked = execute(request), execute(request | {"quality_review": True})
    assert [v["rows"] for v in raw] == [v["rows"] for v in checked]
    assert [i for i, row in enumerate(checked) if row.get("row_window")] == [0, 1, 4]
    assert not any("row_window" in row for row in raw)


def test_scope_ignores_unread_sources_comments_literals_and_cte_names(tmp_path):
    sources = []
    digests = {}
    for name in ("base", "checks", "other"):
        path = tmp_path / f"{name}.csv"
        path.write_bytes(b"id,amount\nA,6\nB,5\n")
        sources.append(dict(primary=name, kind="csv", path=str(path)))
        digests[str(path)] = sha256(path.read_bytes()).hexdigest()
    statements = [
        "SELECT sum(b.amount) AS total FROM base b JOIN checks c USING(id)",
        "WITH base AS (SELECT id FROM checks), unused AS (SELECT id FROM other) "
        "SELECT id, 'FROM other' AS note FROM base -- join other",
        "SELECT * FROM checks WHERE id='A'",
        "SELECT id FROM base WHERE id='none'",
        "WITH s AS (SELECT id FROM checks), t AS (SELECT id FROM s), unused AS "
        "(SELECT amount FROM other) SELECT id FROM t",
        "SELECT a.amount FROM base a JOIN base b ON a.id=b.id",
    ]
    request = dict(sources=sources, statements=statements, preview=3, rows=3, digests=digests)
    controls = execute(request)
    current = execute(request | {"quality_review": True})
    assert all("sql_scope" not in item for item in controls)
    assert [item["rows"] for item in controls] == [item["rows"] for item in current]
    assert [item["sql_scope"] for item in current] == [
        "base,checks | amount,id", "checks | id", "checks | ?", "base | id", "checks | id", "base | amount,id",
    ]
    assert current[3]["row_count"] == 0
    single, = execute(request | {"quality_review": True, "sources": sources[:1],
                                 "digests": {sources[0]["path"]: digests[sources[0]["path"]]},
                                 "statements": statements[3:4]})
    assert "sql_scope" not in single


def test_tile_checks_need_referenced_bounds_not_just_window_statistics(tmp_path):
    source = tmp_path / "probes.csv"
    source.write_bytes(b"id,signal\n1,3\n2,4\n3,7\n4,9\n")
    groups = ("WITH ranked AS (SELECT *, NTILE(2) OVER (ORDER BY signal) AS band FROM probes), "
              "cuts AS (SELECT band, min(signal) AS low, max(signal) AS high, avg(signal) AS mean "
              "FROM ranked GROUP BY band) ")
    join = "SELECT p.id FROM probes p JOIN cuts c ON p.signal BETWEEN c.low AND c.high"
    statements = [
        groups + join,
        groups + "SELECT CASE WHEN signal <= (SELECT high FROM cuts WHERE band=1) THEN 'a' END FROM probes",
        groups + "SELECT band, mean < high AS skew FROM cuts WHERE low < high",
        groups + "SELECT * FROM probes p JOIN cuts c ON p.id=c.band WHERE low < high",
        groups + "SELECT signal FROM probes -- signal <= high",
        groups.replace("ORDER BY signal", "ORDER BY id") + join,
        groups.replace("NTILE(2)", "ROW_NUMBER()") + join + " /* ntile(2) */",
    ]
    request = dict(sources=[dict(primary="probes", kind="csv", path=str(source))],
                   statements=[sql + "\nORDER BY ALL" for sql in statements],
                   preview=5, rows=5, digests={str(source): sha256(source.read_bytes()).hexdigest()})
    original = execute(request)
    reviewed = execute(request | {"quality_review": True})
    assert [r.get("tile_comparison", False) for r in reviewed] == [True, True, False, False, False, False, False]
    assert all("sql_scope" not in r for r in reviewed)
    assert all("tile_comparison" not in r for r in original)
    assert [r["csv"] for r in reviewed] == [r["csv"] for r in original]
    assert all("tile_comparison" not in r for r in execute(request | {"quality_review": True, "preview": None}))


def test_repeated_sort_keys_warn_only_for_distinguishable_group_or_shortlist_rows(tmp_path):
    path = tmp_path / "readings.csv"
    path.write_bytes(b"site,shift,minutes\nA,morning,25\nA,afternoon,25\nB,morning,25\nC,night,10\n")
    base = "SELECT site, shift, sum(minutes) AS duration FROM readings GROUP BY 1,2 "
    queries = [
        base + "ORDER BY site, duration DESC",
        base + "ORDER BY site, duration DESC, shift",
        base + "ORDER BY 3 DESC LIMIT 2",
        base + "ORDER BY 3 DESC, 1, 2 LIMIT 2",
        "SELECT minutes FROM readings ORDER BY minutes LIMIT 3",
        "SELECT site, shift FROM readings ORDER BY minutes LIMIT 3",
        base + "ORDER BY lower(site) LIMIT 2",
        "SELECT * FROM (SELECT * FROM readings ORDER BY minutes LIMIT 3) t",
        "SELECT site, shift, minutes FROM readings ORDER BY 1,2 LIMIT 2",
        "SELECT 'GROUP BY' AS note, site, minutes FROM readings ORDER BY minutes LIMIT 1",
    ]
    request = dict(sources=[dict(primary="readings", kind="csv", path=str(path))], statements=queries,
                   preview=2, rows=None, series_columns=True, digests={str(path): sha256(path.read_bytes()).hexdigest()})
    control = execute(request)
    result = execute(request | {"quality_review": True})
    assert [i for i, item in enumerate(result) if item.get("order_ties")] == [0, 2]
    assert not any(item.get("order_ties") for item in control)
    assert not any(item.get("order_ties") for item in execute(request | {"quality_review": True, "preview": None}))
    # A review must never change a measure, add an ordering expression or take a different row limit.
    assert all(a["row_count"] == b["row_count"] for a, b in zip(control, result))
    assert control[1]["csv"] == result[1]["csv"]


def test_single_view_quantiles_do_not_trigger_extra_sql_parsing(tmp_path):
    sources = [ReadonlySource(tmp_path / "probes.csv", "csv", "probes")]
    with duckdb.connect() as db:
        con = Mock(wraps=db)
        for expr in ("quantile(x, .5)", "QUANTILE_CONT(x, .9)", "quantile_disc(x, .5)",
                     "percentile_cont(.5) within group (order by x)", "percentile", "ntile_score"):
            _sql_hints(con, sources, f"SELECT {expr} FROM probes", {})
        con.execute.assert_not_called()
        _sql_hints(con, sources, "SELECT nTile (3) OVER (ORDER BY x) FROM probes", {})
        con.execute.assert_called_once()
