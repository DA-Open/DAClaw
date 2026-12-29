"""Advisory source comparisons and query-bound input coverage never change data."""
from hashlib import sha256

import duckdb
import pytest

from harness.tools.connectors import data_sql
from harness.tools.connectors.data import _quality_summary
from harness.tools.connectors.data_preparation import comparison_hints, preparation_summary, prepare_sources


def review(con, name, query):
    con.execute(f"create table {name} as {query}")
    return prepare_sources(con, {name: name})


def test_comparisons_separate_unit_scale_and_missingness_without_automatic_conversion():
    with duckdb.connect() as con:
        base = "select i as id, 'kg' as unit, i+1 as mass from range(20) t(i)"
        ref = review(con, "first_batch", base)
        prior = [{"de_review": ref}]
        assert not comparison_hints(prior, review(con, "clean", base))
        spike = base.replace("i+1", "if(i=19, 9999999, i+1)")
        assert not comparison_hints(prior, review(con, "outlier", spike))
        changed = base.replace("'kg'", "'g'").replace("i+1", "(i+1)*1000")
        assert not comparison_hints(prior, review(con, "unrelated", changed.replace("as id", "as batch")))
        drift = review(con, "second_batch", changed)
        assert not comparison_hints([], drift)
        assert not comparison_hints([{}], drift)
        hints = comparison_hints(prior, drift)
        assert [(h["column"], h["signals"]) for h in hints] == [
            ("unit", ["different_unit_labels"]), ("mass", ["nonzero_scale_shift"])]
        assert con.execute("select sum(mass) from second_batch").fetchone() == (210000,)
        missing = review(con, "missing", base.replace("i+1", "if(i<10,NULL,0)"))
        signal, = comparison_hints(prior, missing)
        assert signal["signals"] == ["nulls_share_shift", "zeros_share_shift"]
        assert "10 nulls, 10 zeros" in preparation_summary(missing)
        mixed = review(con, "mixed", base.replace("'kg'", "if(i=7,'g','kg')"))
        assert "2 unit labels" in preparation_summary(mixed)
        assert "different_unit_labels" not in str(comparison_hints(prior, mixed))


def test_profile_limits_are_visible_and_ids_do_not_trigger_scale_changes():
    with duckdb.connect() as con:
        sql = "select i as id, 2 as x from range(33000) t(i)"
        prior = [{"de_review": review(con, "previous", sql)}]
        changed = review(con, "current_batch", sql.replace("i as", "i*10000 as").replace("2 as", "200 as"))
        hint, = comparison_hints(prior, changed)
        assert hint["sampled"] and hint["column"] == "x"
        assert "prefix sample" in preparation_summary(changed)
        small = review(con, "tiny", "select i as id, 10000 as x from range(7) t(i)")
        assert not comparison_hints(prior, small)


def test_comparison_boundaries_and_nonfinite_values():
    with duckdb.connect() as con:
        prior = [{"de_review": review(con, "reference", "select i as id, 1 as x from range(8) t(i)")}]
        changed = review(con, "negative", "select i as id, -10 as x from range(8) t(i)")
        hint, = comparison_hints(prior, changed)
        assert hint["signals"] == ["nonzero_scale_shift", "opposite_nonzero_signs"]
        absent = review(con, "absent", "select i as id, NULL::varchar as x from range(8) t(i)")
        assert comparison_hints(prior, absent)[0]["signals"] == ["nulls_share_shift"]
        nonfinite = review(con, "partial", "select i as id, case when i=0 then 'NaN'::double "
                           "when i=1 then 'Inf'::double else -10 end as x from range(9) t(i)")
        assert "2 nonfinite" in preparation_summary(nonfinite)
        assert not comparison_hints(prior, nonfinite)
        wide = review(con, "wide", "select i as id, -10 as x," +
                      ",".join(f"i as note{j}" for j in range(16)) + " from range(8) t(i)")
        assert wide["tables"][0]["columns_skipped"] == 2
        assert not comparison_hints([{"de_review": wide}], wide)


def test_unmatched_null_keys_and_unsupported_filters_do_not_invent_coverage(tmp_path):
    a, b = tmp_path / "a.csv", tmp_path / "b.csv"
    a.write_text("id,val\nA,1\nA,-1\n,4\n")
    b.write_text("id,val\nA,0\n,5\nB,\n")
    prefix = "select sum(a.val) as signed_value, sum(b.val) as units from a "
    statements = [prefix + variant for variant in (
        "right join b using(id)", "right join b using(id) where a.val=1",
        "left join b using(id) where b.val is null", "full join b using(id)",
        "join b on a.id=b.id and a.val>b.val", "join b using(id) where a.val>0",
        "join b on a.id=b.id and a.val=b.val",
    )]
    matched, filtered, *unsupported, composite = data_sql.execute({
        "sources": [{"primary": p.stem, "path": str(p), "kind": "csv"} for p in (a, b)],
        "digests": {str(p): sha256(p.read_bytes()).hexdigest() for p in (a, b)},
        "statements": statements, "preview": 5, "rows": 5, "quality_review": True})
    assert matched["rows"] == [(0, 5)]
    left, right = matched["join_coverage"]["sum_inputs"]
    assert left["dropped_nonnull"] == 1 and left["kept_rows"] == 2
    assert (right["kept_rows"], right["zero_rows"], right["null_rows"], right["extra_terms"]) == (3, 1, 1, 1)
    assert filtered["rows"] == [(1, 0)]
    right = filtered["join_coverage"]["sum_inputs"][1]
    assert right["kept_rows"] == right["dropped_nonnull"] == 1 and not right["extra_terms"]
    assert all("join_coverage" not in item and item["join_grain"]["status"] == "unknown" for item in unsupported)
    # The equalities form one composite key. No pair shares both values.
    assert composite["rows"] == [(None, None)]
    assert composite["join_grain"]["status"] == "no_repeat_observed"
    assert [(m["kept_rows"], m["dropped_nonnull"]) for m in composite["join_coverage"]["sum_inputs"]] == [
        (0, 3), (0, 2),
    ]


@pytest.mark.parametrize("dirty", [False, True])
def test_equal_totals_can_hide_different_input_coverage(tmp_path, dirty):
    sales, visits = tmp_path / "sales.csv", tmp_path / "visits.csv"
    sales.write_text("id,value\nA,10\nB,0\nC," + ("" if dirty else "5") + "\nD,5\nE,0\n")
    visits.write_text("id,n\nA,1\nB,2\nC,3\n" + ("A,4" if dirty else "D,4") + "\nE,5\n")
    files = [sales, visits]
    digests = {str(p): sha256(p.read_bytes()).hexdigest() for p in files}
    query = "select sum(s.value) as total, sum(v.n) as actions from sales s {} visits v using(id)"
    request = {"sources": [{"primary": p.stem, "path": str(p), "kind": "csv"} for p in files],
               "preview": 5, "rows": 5, "digests": digests, "quality_review": True,
               "statements": [query.format("join"), query.format("left join"),
                              query.format("left join") + " where v.n=1"]}
    inner, outer, filtered = data_sql.execute(request)
    assert inner["rows"] == [(20, 15)] and not inner["data_quality"]["columns"]
    metric, actions = inner["join_coverage"]["sum_inputs"]
    assert metric == {"table": "sales", "column": "value", "output_columns": ["total"],
                      "kept_rows": 4 if dirty else 5, "null_rows": int(dirty), "zero_rows": 2,
                      "extra_terms": int(dirty), "dropped_nonnull": int(dirty)}
    assert actions["extra_terms"] == actions["null_rows"] == actions["dropped_nonnull"] == 0
    text = _quality_summary(inner)
    assert ('SUM ["total"]' in text) == dirty
    assert 'SUM ["actions"]' not in text
    assert outer["rows"] == [(25 if dirty else 20, 15)]
    left = outer["join_coverage"]["sum_inputs"][0]
    assert left["kept_rows"] == 5 and not left["dropped_nonnull"]
    selected = filtered["join_coverage"]["sum_inputs"][0]
    assert selected["kept_rows"] == 1 and selected["dropped_nonnull"] == (3 if dirty else 4)
    original, = data_sql.execute(request | {"quality_review": False, "statements": request["statements"][:1]})
    assert inner["csv"] == original["csv"] and inner["join_grain"] == original["join_grain"]
    assert digests == {str(p): sha256(p.read_bytes()).hexdigest() for p in files}
