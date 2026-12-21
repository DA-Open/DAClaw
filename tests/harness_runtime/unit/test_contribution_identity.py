"""A contribution check must distinguish equal values from equal business IDs."""

from hashlib import sha256

from harness.tools.connectors import data_sql, join_grain
from harness.tools.connectors.data import _quality_summary, register_source
from harness.tools.connectors.data_preparation import preparation_summary


def request(tmp_path, files, *statements):
    sources = []
    digests = {}
    for name, rows in files.items():
        path = tmp_path / f"{name}.csv"
        path.write_text(rows, encoding="utf-8")
        sources.append({"primary": name, "path": str(path), "kind": "csv"})
        digests[str(path)] = sha256(path.read_bytes()).hexdigest()
    return dict(sources=sources, digests=digests, statements=statements, preview=5, rows=5, quality_review=True)


def test_repeated_import_and_same_price_have_different_evidence(tmp_path):
    sql = "SELECT SUM(cost) AS total, SUM(DISTINCT cost) AS prices FROM ledger WHERE site='A'"
    for second, repeated, shared in [("v1", 1, 0), ("v2", 0, 1)]:
        rows = f"claim_id,site,cost\nv1,A,17\n{second},A,17\nv1,B,54\n"
        req = request(tmp_path, {"ledger": rows}, sql)
        reviewed, = data_sql.execute(req)
        original, = data_sql.execute(req | {"quality_review": False})
        assert reviewed["rows"] == [(34, 17)] and reviewed["csv"] == original["csv"]
        assert "identity" not in original.get("data_quality", {})
        by_output = {m["output_columns"][0]: m for m in reviewed["data_quality"]["identity"]}
        raw, prices = by_output["total"], by_output["prices"]
        assert raw["key"] == "claim_id" and raw["rows"] == 2
        assert raw["repeated_keys"] == raw["duplicate_rows"] == repeated
        assert raw["shared_values"] == prices["shared_values"] == shared
        assert (raw["status"] == "ambiguous") == bool(repeated)
        assert (prices["status"] == "ambiguous") == bool(shared)
        assert not raw["distinct_sum"] and prices["distinct_sum"]
        text = _quality_summary(reviewed)
        assert "GROUP BY" in text and "SUM(DISTINCT" in text
        assert "v1" not in text and "v2" not in text


def test_multiple_grains_conflicting_values_and_incomplete_ids_are_not_silently_resolved(tmp_path):
    rows = ('invoice_id,line_id,charge\nR1,A,15\nR1,B,20\nR2,C,15\nR2,D,15\n'
            'R3,E,\n,F,3\n"  ",G,4\n')
    req = request(tmp_path, {"items": rows}, "SELECT SUM(i.charge) AS gross FROM items i")
    review = register_source(tmp_path / "items.csv", "csv", "items", [], None, prepare=True)["de_review"]
    note = preparation_summary(review)
    assert "invoice_id" in note and "line_id" in note and "grain" in note
    result, = data_sql.execute(req)
    assert result["rows"] == [(72,)]
    keys = {m["key"]: m for m in result["data_quality"]["identity"]}
    invoice, line = keys["invoice_id"], keys["line_id"]
    assert invoice["repeated_keys"] == 2 and invoice["conflicting_keys"] == 1
    assert invoice["missing_keys"] == 2 and invoice["missing_values"] == 1
    assert invoice["duplicate_rows"] == 0 and invoice["status"] == "candidate"
    assert line["repeated_keys"] == line["conflicting_keys"] == line["missing_keys"] == 0
    assert "conflicting" in _quality_summary(result)


def test_no_attestation_from_partial_inputs_or_unsupported_sql(tmp_path, monkeypatch):
    sql = "SELECT SUM(mass) AS total FROM loads"
    req = request(tmp_path, {"loads": "batch_id,mass\nA,5\nA,5\n"}, sql)
    for changes in ({"digests": {}}, {"preview": None}, {"statements": [
            sql + " GROUP BY batch_id", sql + " WHERE mass>4", sql.replace("SUM(mass)", "SUM(mass+1)"),
            "WITH loads AS (SELECT 11 AS mass) " + sql]}):
        assert all("identity" not in r.get("data_quality", {}) for r in data_sql.execute(req | changes))
    for module, name, value in [(join_grain, "MAX_SIDE_ROWS", 1), (join_grain, "MAX_INPUT_BYTES", 1),
                                (data_sql, "REVIEW_START_LIMIT_SECONDS", 0)]:
        with monkeypatch.context() as bounded:
            bounded.setattr(module, name, value)
            result, = data_sql.execute(req)
            assert result["rows"] == [(10,)] and "identity" not in result["data_quality"]


def test_explicit_distinct_count_and_decimal_cast_use_the_same_scoped_values(tmp_path):
    fees = "Voucher,amount,flag\nalpha,9.991,x\nbeta,9.992,x\nalpha,35.50,y\n"
    sql = ("SELECT COUNT(DISTINCT voucher) AS events, ROUND(SUM(DISTINCT amount::DECIMAL(8,2)),2) AS charges "
           "FROM fees WHERE flag='x'")
    result, = data_sql.execute(request(tmp_path, {"fees": fees}, sql))
    check, = result["data_quality"]["identity"]
    assert str(result["rows"][0][1]) == "9.99"
    assert check["key"] == "Voucher" and check["shared_values"] == 1
    assert check["conflicting_keys"] == 0 and check["status"] == "ambiguous"


def test_expansion_across_three_sources_includes_only_matching_keys(tmp_path):
    files = {"ledger": "id,amount\na,11\nb,7\nc,5\n", "events": "id,mark\na,x\na,y\nb,z\nc,x\nc,y\n",
             "inspections": "id,stage\na,k\na,m\na,n\nb,k\n"}
    base = "SELECT SUM(l.amount) AS gross FROM ledger l JOIN events e USING(id) JOIN inspections i USING(id)"
    req = request(tmp_path, files, base, base + " WHERE e.mark='x' AND i.stage='k'",
                  base.replace("JOIN events", "LEFT JOIN events"))
    risk, filtered, unsupported = data_sql.execute(req)
    assert risk["rows"] == [(73,)] and filtered["rows"] == [(11,)]
    finding, = risk["join_grain"]["findings"]
    assert finding["output_columns"] == ["gross"] and finding["matched_keys"] == 1
    assert finding["max_matches"] == 6
    metric, = risk["join_coverage"]["sum_inputs"]
    assert metric["kept_rows"] == 2 and metric["extra_terms"] == 5 and metric["dropped_nonnull"] == 1
    assert filtered["join_grain"]["status"] == "no_repeat_observed"
    assert unsupported["join_grain"]["status"] == "unknown"
    assert unsupported["join_unchecked_columns"] == ["gross"]


def test_four_inputs_with_explicit_equality_columns_and_different_units(tmp_path):
    files = {"a": "k,n\n1,5\n2,11\n", "b": "id,q\n1,3\n1,9\n2,2\n",
             "c": "ref,t\n1,7\n2,5\n", "d": "i,m\n1,2\n2,2\n"}
    sql = ("SELECT SUM(a.n) AS items, SUM(b.q) AS pieces FROM a JOIN b ON b.id=a.k "
           "JOIN c ON c.ref=b.id JOIN d ON c.ref=d.i")
    req = request(tmp_path, files, sql, sql.replace("c.ref=d.i", "c.t=d.i"))
    result, different_key = data_sql.execute(req)
    assert result["rows"] == [(21, 14)]
    risk, = result["join_grain"]["findings"]
    assert risk["output_columns"] == ["items"] and risk["max_matches"] == 2
    assert different_key["join_grain"]["status"] == "unknown"
    assert different_key["join_unchecked_columns"] == ["items", "pieces"]


def test_independent_receipts_vary_while_the_equal_costs_stay_fixed(tmp_path):
    sql = ("SELECT SUM(b.fee) AS cost, COUNT(DISTINCT p.voucher) AS vouchers FROM bills b "
           "JOIN proof p ON b.ref=p.member WHERE b.scope='active'")
    bills = "ref,scope,fee\nX,active,19\nY,active,19\nZ,old,19\n"
    for variant, common, ambiguous, missing in (
            ("Y,V1\n", 1, 0, 0), ("Y,V2\n", 0, 0, 0),
            ("Y,V1\nY,V2\n", 0, 1, 0), ('Y,"  "\n', 0, 0, 1)):
        proof = "member,voucher\nX,V1\nZ,V3\nZ,V4\n" + variant
        req = request(tmp_path, {"bills": bills, "proof": proof}, sql)
        result, = data_sql.execute(req)
        assert result["rows"][0][0] == (57 if ambiguous else 38)
        mapping, = result["join_coverage"]["identity_mappings"]
        assert mapping["table"] == "proof" and mapping["column"] == "voucher"
        assert mapping["matched_keys"] == 2 and mapping["conflicting_keys"] == ambiguous
        assert mapping["missing_keys"] == missing and mapping["extra_matched_keys"] == common
        assert ("verify the mapping" in _quality_summary(result)) == bool(common or ambiguous or missing)
        assert "V1" not in str(mapping)
