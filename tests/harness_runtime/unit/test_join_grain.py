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


def _measure(csv_sources, statements, *, locked=True):
    digests = {source["path"]: sha256(Path(source["path"]).read_bytes()).hexdigest()
               for source in csv_sources} if locked else {}
    return data_sql.execute({
        "sources": csv_sources, "statements": statements, "preview": 6, "rows": 6, "digests": digests,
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
    old, = _measure(csv_sources, queries[:1], locked=False)
    assert old["rows"] == flagged["rows"] and "join_grain" not in old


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

    with monkeypatch.context() as bounded:
        bounded.setattr(join_grain, "MAX_INPUT_BYTES", 1)
        source, = _measure(csv_sources, [sql])
    assert source["rows"] == row["rows"]
    assert source["join_grain"] == {"status": "unknown", "reason": "source_budget"}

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
