"""Export feedback must describe observable SQL risks without changing the export."""
import csv
from io import StringIO

import pytest

from harness.tools.connectors.data import _calculation_review, file_digest
from harness.tools.connectors.data_sql import execute


def run_export(tmp_path, sql):
    sources, digests = [], {}
    for name, rows in (("sales", "a,5\na,6\nb,3\n"), ("rates", "a,1\na,2\na,3\nc,0\n")):
        path = (tmp_path / f"{name}.csv").resolve()
        path.write_text("id,qty\n" + rows, encoding="utf8")
        digests[str(path)] = file_digest(path)
        sources.append(dict(path=str(path), primary=name, kind="csv"))
    request = dict(statements=[sql], sources=sources, digests=digests, rows=None, preview=10,
                   full_csv=True, series_columns=True)
    raw, = execute(request)
    reviewed, = execute(dict(request, quality_review=True))
    if "ORDER BY" in sql:
        assert reviewed["csv"] == raw["csv"] and reviewed["preview"] == raw["preview"]
    else:
        # An unordered UNION may return the same rows in a different order across connections.
        assert reviewed["columns"] == raw["columns"]
        assert reviewed["row_count"] == raw["row_count"] <= request["preview"]
        for field in ("csv", "preview"):
            assert sorted(reviewed[field].splitlines()) == sorted(raw[field].splitlines())
    hint = _calculation_review(reviewed, 6000)
    if hint:
        assert _calculation_review(reviewed, len(hint) - 1) == ""
        assert _calculation_review(reviewed, len(hint)) == hint
    return reviewed, hint


@pytest.mark.parametrize("filtered", [False, True])
def test_join_pair_counts_after_filtering(tmp_path, filtered):
    sql = "SELECT s.id, s.qty * r.qty AS computed FROM sales s JOIN rates r ON s.id = r.id"
    if filtered:
        sql += " WHERE s.qty = 5"
    record, hint = run_export(tmp_path, sql + " ORDER BY computed")
    rows = list(csv.reader(StringIO(record["csv"])))[1:]
    assert [int(r[1]) for r in rows] == ([5, 10, 15] if filtered else [5, 6, 10, 12, 15, 18])
    if filtered:
        assert "many_to_many" not in record["join_coverage"] and "Many-to-many" not in hint
    else:
        assert record["join_coverage"]["many_to_many"] == {"keys": 1, "pairs": 6}
        assert "6 matched pairs" in hint


@pytest.mark.parametrize("operation,order", [("UNION", ""), ("UNION ALL", " ORDER BY qty, id")])
def test_set_operations_and_nonfinite_calculations(tmp_path, operation, order):
    sql = f"SELECT id, qty FROM sales {operation} SELECT id, 6.0 / qty AS qty FROM rates{order}"
    record, hint = run_export(tmp_path, sql)
    assert ("removes duplicate" in hint) == (operation == "UNION")
    assert ("No final ORDER BY" in hint) == (not order)
    assert "category mappings" in hint and "Non-finite numeric results" in hint
    assert record["data_quality"]["nonfinite"] == [{"position": 2, "rows": 1}]
    assert record["row_count"] == (6 if operation == "UNION" else 7)


def test_keyword_in_literal_is_not_a_set_operation(tmp_path):
    record, hint = run_export(tmp_path, "SELECT 'union' AS label, qty FROM sales ORDER BY qty")
    assert "union" not in record["data_quality"] and "UNION export" not in hint
