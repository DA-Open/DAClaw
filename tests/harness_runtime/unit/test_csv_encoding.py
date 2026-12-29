"""The same authorized bytes must decode identically in DE, DA and profiles."""

from hashlib import sha256
from pathlib import Path

import duckdb
import pytest

from harness.tools.connectors import data, data_profile
from harness.tools.transform_executor import run_transform


HEADER = "编号,城市,金额\r\n".encode("gbk")
SALES = HEADER + '001,"深,圳",15\r\n002,北京,7\r\n'.encode("gbk")


@pytest.mark.asyncio
async def test_legacy_csv_profile_and_de_use_the_same_values(tmp_path):
    path = tmp_path / "sales.csv"
    path.write_bytes(SALES)
    profile = (await data_profile._profile_dataset(path))["tables"][0]
    assert profile["row_count"] == 2
    assert ["深,圳", 1] in profile["column_stats"]["城市"]["top_values"]
    output = tmp_path / "result.parquet"
    run_transform({
        "pipeline": {"sources": {"sales": "sales.csv"}, "output_model": "result",
                     "models": [{"name": "result", "layer": "fct", "sql": "SELECT * FROM source('sales')"}]},
        "inputs": {"sales": {"path": str(path), "sha256": sha256(SALES).hexdigest()}},
        "output_path": str(output),
    })
    assert duckdb.read_parquet(str(output)).fetchall() == [("001", "深,圳", 15), ("002", "北京", 7)]
    assert path.read_bytes() == SALES


@pytest.mark.parametrize("blob", [
    b"city,value\n" + "北京,42\n".encode("gbk"),  # no header signal
    "城市,n\n上海,10\n".encode("gbk"),
    b"\xef\xbb\xbf" + SALES,
    HEADER + b"001,\x81",
    HEADER + b"001,\x00,1\n",
    HEADER + "001,上海,10\n".encode("utf-8"),
    HEADER + b"001,x,1\n002,y,2,extra\n",  # DuckDB auto sniff can silently drop the header
])
def test_uncertain_or_broken_input_is_not_repaired(tmp_path, blob):
    path = tmp_path / "sales.csv"
    path.write_bytes(blob)
    with pytest.raises((ValueError, duckdb.InvalidInputException)):
        data.register_source(path, "csv", "sales", [], None)


def test_version_lock_also_checks_the_bytes_actually_decoded(tmp_path, monkeypatch):
    path = tmp_path / "sales.csv"
    path.write_bytes(SALES)
    decode = data._legacy_csv

    def switched(path, delimiter):
        path.write_bytes(SALES.replace(b"15", b"99"))
        try:
            return decode(path, delimiter)
        finally:
            path.write_bytes(SALES)

    monkeypatch.setattr(data, "_legacy_csv", switched)
    with pytest.raises(ValueError, match="source changed"):
        data.open_readonly([data.ReadonlySource(path, "csv", "sales")],
                           digests={str(path): sha256(SALES).hexdigest()})


def test_native_utf8_header_split_at_probe_boundary(tmp_path):
    path = tmp_path / "large.csv"
    header = "a" * 8191 + "列"
    path.write_bytes(f"{header},单位\n1,公斤\n".encode())
    meta = data.register_source(path, "csv", "large", [], None)
    assert "inferred_encoding" not in meta and meta["columns"][0]["name"] == header


def test_fallback_cap_is_independent_of_native_utf8_and_source_limits(tmp_path, monkeypatch):
    path = tmp_path / "sales.csv"
    path.write_bytes(SALES)
    monkeypatch.setattr(data, "MAX_LEGACY_CSV_BYTES", len(SALES) - 1)
    with pytest.raises(ValueError, match="exceeds"):
        data.register_source(path, "csv", "sales", [], None)
    path.write_bytes(SALES.decode("gbk").encode("utf-8-sig"))
    meta = data.register_source(path, "csv", "sales", [], None)
    assert "inferred_encoding" not in meta and meta["row_count"] == 2
    monkeypatch.setattr(data, "MAX_SOURCE_BYTES", path.stat().st_size - 1)
    with pytest.raises(ValueError, match="larger"):
        data.register_source(path, "csv", "sales", [], None)


def test_gb18030_four_byte_character_and_restricted_reopen(tmp_path):
    path = tmp_path / "sales.tsv"
    path.write_bytes("编号\t姓名\n001\t𠮷\n".encode("gb18030"))
    with data.open_readonly([data.ReadonlySource(path, "tsv", "sales")]) as con:
        assert data.run_readonly(con, "SELECT * FROM sales").rows == [("001", "𠮷")]
        access, allowed = con.execute("SELECT current_setting('enable_external_access'), "
                                      "current_setting('allowed_paths')").fetchone()
        assert access is False and list(map(Path, allowed)) == [path]
