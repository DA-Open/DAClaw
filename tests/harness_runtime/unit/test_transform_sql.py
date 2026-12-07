"""DE pipeline and private transfer boundary checks on synthetic local data."""

import hashlib

import duckdb
import pytest

from harness.personal.transform_types import TransformArguments
from harness.tools.connectors.data import MAX_SOURCE_BYTES
from harness.tools.transform_sql import compile_pipeline
from harness.tools.transform_transfer import StageResult, _checked_file


@pytest.mark.parametrize(
    ("sql", "reason"),
    [
        ("SELECT seats FROM source('missing')", "unknown source"),
        ("SELECT current_timestamp FROM source('arrivals')", "runtime-dependent"),
        ("SELECT random() FROM source('arrivals')", "deterministic"),
        ("SELECT seats FROM source('arrivals'); SELECT 2", "exactly one"),
    ],
)
def test_pipeline_rejects_unlocked_sql_inputs(sql, reason):
    spec = TransformArguments(
        sources={"arrivals": "arrivals.csv"},
        models=[{"name": "out", "layer": "fct", "sql": sql}],
        output_model="out",
    )
    with duckdb.connect(":memory:") as connection, pytest.raises(ValueError, match=reason):
        compile_pipeline(connection, spec)


def test_pipeline_rejects_cyclic_model_dependencies():
    spec = TransformArguments(
        sources={"arrivals": "arrivals.csv"},
        models=[
            {"name": "first", "layer": "stg", "sql": "SELECT * FROM ref('second')"},
            {"name": "second", "layer": "stg", "sql": "SELECT * FROM ref('first')"},
        ],
        output_model="second",
    )
    with duckdb.connect(":memory:") as connection, pytest.raises(ValueError, match="cycle"):
        compile_pipeline(connection, spec)


def test_parser_only_hands_over_a_bounded_regular_output(tmp_path):
    import os
    import pyarrow as arrow
    import pyarrow.parquet as parquet

    if os.name != "posix":
        pytest.skip("the production transfer uses Linux file descriptors")
    elsewhere = tmp_path / "input.parquet"
    path = tmp_path / "result.parquet"
    parquet.write_table(arrow.table({"count": [2]}), elsewhere)
    contents = elsewhere.read_bytes()
    report = dict(
        size_bytes=len(contents), sha256=hashlib.sha256(contents).hexdigest(),
        pipeline_version="a" * 64, models=[{"name": "out", "status": "ok", "row_count": 1, "warnings": []}],
    )
    result = StageResult(**report)
    path.symlink_to(elsewhere)
    with pytest.raises(OSError):
        _checked_file(tmp_path, result)
    assert elsewhere.read_bytes() == contents
    path.unlink()
    path.write_bytes(contents)
    with pytest.raises(ValueError, match="digest"):
        _checked_file(tmp_path, StageResult(**(report | {"sha256": "0" * 64})))
    with pytest.raises(ValueError, match="less than or equal"):
        StageResult(**(report | {"size_bytes": MAX_SOURCE_BYTES + 1}))
    with _checked_file(tmp_path, result) as source:
        assert source.read() == contents
