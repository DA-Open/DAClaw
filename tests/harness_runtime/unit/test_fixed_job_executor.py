"""Exercise native fixed-recipe SQL and Parquet at the device job bounds."""

from collections import Counter
from hashlib import sha256

import duckdb
import pyarrow
from pyarrow.parquet import ParquetFile
import pytest

from harness.fixed_job_recipe import MAX_GROUPS, MAX_INPUT_BYTES, MAX_ROWS, OUTPUT_MODEL, RECIPE
from harness.tools.transform_executor import run_transform


@pytest.mark.parametrize("at_limit", [False, True], ids=["small", "input-limit"])
def test_fixed_job_executes_without_arrow_input_registration(tmp_path, monkeypatch, at_limit):
    if at_limit:
        values = [f"{index % (MAX_GROUPS - 1):03d}" if index % MAX_GROUPS else None for index in range(MAX_ROWS)]
        header = b"warehouse,note\n"
        parts = [((value or "") + ",").encode() for value in values]
        room = MAX_INPUT_BYTES - len(header) - sum(len(part) + 1 for part in parts)
        padding, remainder = divmod(room, len(parts))
        data = header + b"".join(part + b"x" * (padding + (index < remainder)) + b"\n"
                                 for index, part in enumerate(parts))
        assert (len(data), len(values), len(set(values))) == (MAX_INPUT_BYTES, MAX_ROWS, MAX_GROUPS)
    else:
        values = [None, "007", "7", "007", "null", "other", " 甲 ", '北"京\r\n南', "x'); --"]
        data = ('\ufeffwarehouse,note\r\n,private\r\n007,private\r\n7,private\r\n007,private\r\n'
                'null,private\r\nother,private\r\n 甲 ,private\r\n"北""京\r\n南",private\r\nx\'); --,private\r\n').encode()
    counts = Counter(values)
    groups = [{"value": value, "count": count} for value, count in
              sorted(counts.items(), key=lambda item: (item[0] is not None, item[0] or ""))]
    source = tmp_path / "input.csv"
    source.write_bytes(data)
    output = tmp_path / "counts.parquet"
    request = {
        "inputs": {"csv": {"path": str(source), "sha256": sha256(data).hexdigest(), "revision": 1}},
        "pipeline": {"sources": {"csv": str(source)}, "output_model": OUTPUT_MODEL,
                     "models": [{"name": OUTPUT_MODEL, "layer": "fct", "sql": "SELECT count(*) FROM source('csv')"}]},
        "fixed_job": {"recipe": RECIPE, "column": "warehouse", "pipeline_version": "a" * 64,
                      "result": {"total_rows": len(values), "groups": groups}},
        "output_path": str(output),
    }

    def unexpected_input_bridge(*args, **kwargs):
        pytest.fail("fixed jobs must bind their input without constructing or registering an Arrow table")

    with monkeypatch.context() as denied_bridge:
        denied_bridge.setattr(duckdb.DuckDBPyConnection, "register", unexpected_input_bridge)
        denied_bridge.setattr(pyarrow, "array", unexpected_input_bridge)
        result = run_transform(request)
    assert result["sha256"] == sha256(output.read_bytes()).hexdigest()
    assert result["models"][0]["row_count"] == len(groups)
    assert ParquetFile(output).read().to_pylist() == [
        {"kind": "empty" if group["value"] is None else "value", "value": group["value"] or "",
         "count": group["count"]} for group in groups
    ]
