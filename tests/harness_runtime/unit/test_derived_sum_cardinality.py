from hashlib import sha256
from pathlib import Path

from harness.tools.connectors import data_sql, join_grain


def test_derived_sum_proof_is_directional_and_requires_coverage(tmp_path, monkeypatch):
    sources, digests = [], {}
    for name, text in {
        "movements": "k,added,used\nx,8,3\nx,12,4\ny,9,1\n",
        "rates": "k,cost,fee\nx,4,1\ny,7,3\n",
    }.items():
        path = tmp_path / f"{name}.csv"
        path.write_text(text, encoding="utf-8")
        sources.append({"path": str(path), "kind": "csv", "primary": name})
        digests[str(path)] = sha256(path.read_bytes()).hexdigest()
    sql = ("SELECT SUM(m.added - m.used) AS flow, SUM(r.cost + r.fee) AS price, "
           "SUM(m.added - r.cost) AS mixed, SUM(abs(m.added) - m.used) AS opaque "
           "FROM movements m JOIN rates r ON m.k = r.k")
    reverse = "SELECT SUM(m.added - m.used) AS flow FROM rates r JOIN movements m ON r.k=m.k"
    request = dict(sources=sources, statements=[sql, reverse], digests=digests, preview=6, rows=6)
    raw = data_sql.execute(request | {"digests": {}})
    limited, _ = data_sql.execute(request)
    assert limited["join_unchecked_columns"] == ["flow", "price", "mixed", "opaque"]
    checked, flipped = data_sql.execute(request | {"quality_review": True})
    assert [r["csv"] for r in raw] == [checked["csv"], flipped["csv"]]
    assert checked["rows"] == [(21, 20, 14, 21)]
    assert checked["join_unchecked_columns"] == ["price", "mixed", "opaque"]
    assert "join_unchecked_columns" not in flipped
    with monkeypatch.context() as patch:
        patch.setattr(join_grain, "MAX_SIDE_ROWS", 2)
        _, truncated = data_sql.execute(request | {"quality_review": True})
        assert truncated["join_grain"]["reason"] == "row_budget"
        assert truncated["join_unchecked_columns"] == ["flow"]
    path = Path(sources[1]["path"])
    path.write_text("k,cost,fee\nx,4,1\nx,5,2\ny,7,3\n", encoding="utf-8")
    digests[str(path)] = sha256(path.read_bytes()).hexdigest()
    _, duplicate = data_sql.execute(request | {"quality_review": True})
    assert duplicate["rows"] == [(34,)]
    assert duplicate["join_unchecked_columns"] == ["flow"]
