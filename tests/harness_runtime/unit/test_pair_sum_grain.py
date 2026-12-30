from hashlib import sha256

import pytest

from harness.tools.connectors import data_sql, join_grain


def _run(root, left="", right="", *, quality=True, expression="a.inlet - b.outlet", where="",
         projection="", locked=True):
    sources, digests = [], {}
    for table, header, extra in (("supply", "inlet", left), ("drain", "outlet", right)):
        path = root / f"{table}.csv"
        path.write_text(f"k,{header}\nU,10\nV,20\n" + extra, encoding="utf-8")
        sources.append({"path": str(path), "primary": table, "kind": "csv"})
        digests[str(path)] = sha256(path.read_bytes()).hexdigest()
    sql = (f"SELECT SUM({expression})::BIGINT AS balance{projection} "
           f"FROM supply a JOIN drain b ON a.k=b.k{where}")
    request = dict(sources=sources, statements=[sql], preview=3, rows=3, quality_review=quality)
    raw, = data_sql.execute(request | {"digests": {}})
    row, = data_sql.execute(request | {"digests": digests if locked else {}})
    assert raw["csv"] == row["csv"]
    return row


@pytest.mark.parametrize("expression", ["a.inlet - b.outlet", "b.outlet + a.inlet", "inlet * outlet"])
def test_both_keys_proven_unique(tmp_path, expression):
    result = _run(tmp_path, expression=expression)
    assert result["join_grain"] == {"status": "no_repeat_observed"}
    assert "join_unchecked_columns" not in result
    assert "sum_inputs" not in result["join_coverage"]


@pytest.mark.parametrize("left,right", [("U,4\n", ""), ("", "V,6\n"), ("U,4\n", "U,9\n"),
                                         (" ,3\n ,4\n", " ,5\n"), ("Z,3\nZ,4\n", "")])
def test_duplicate_on_either_side_is_not_a_proof(tmp_path, left, right):
    result = _run(tmp_path, left, right)
    assert result["join_grain"]["status"] == "unknown"
    assert result["join_unchecked_columns"] == ["balance"]


def test_scope_is_the_filtered_input_not_the_full_table(tmp_path):
    row = _run(tmp_path, left="U,7\n", where=" WHERE a.inlet=7")
    assert row["rows"] == [(-3,)]
    assert row["join_grain"] == {"status": "no_repeat_observed"}
    assert row["join_coverage"]["sides"][1]["unmatched_rows"] == 1


def test_pair_evidence_requires_coverage_shape_and_budgets(tmp_path, monkeypatch):
    assert "join_grain" not in _run(tmp_path, locked=False)
    for params in ({"quality": False}, {"expression": "a.inlet+1"}, {"expression": "b.outlet+b.outlet"},
                   {"expression": "a.inlet-(b.outlet+1)"}, {"where": " WHERE a.k LIKE 'U%'"}):
        row = _run(tmp_path, **params)
        assert row["join_grain"]["status"] == "unknown"
        assert row["join_unchecked_columns"] == ["balance"]
    isolated = _run(tmp_path, projection=", sum(a.inlet+1) AS other")
    assert isolated["join_grain"]["status"] == "unknown"
    assert isolated["join_unchecked_columns"] == ["other"]
    mixed = _run(tmp_path, right="V,6\n", projection=", sum(a.inlet) AS direct")
    assert mixed["join_grain"]["status"] == "suspected"
    assert mixed["join_grain"]["findings"][0]["output_columns"] == ["direct"]
    assert mixed["join_unchecked_columns"] == ["balance"]
    for target, name, reason in ((data_sql, "REVIEW_START_LIMIT_SECONDS", "time_budget"),
                                 (join_grain, "MAX_SIDE_ROWS", "row_budget")):
        with monkeypatch.context() as patch:
            patch.setattr(target, name, 0)
            row = _run(tmp_path)
            assert row["join_grain"] == {"status": "unknown", "reason": reason}
            assert row["join_unchecked_columns"] == ["balance"]
