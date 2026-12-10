"""DE pipeline and private transfer boundary checks on synthetic local data."""

import hashlib
from importlib.metadata import requires
import sys
from unittest.mock import AsyncMock

import duckdb
from packaging.requirements import Requirement
import pytest

from harness.personal import transform
from harness.personal.transform_types import ENGINE, TransformArguments
from harness.tools.connectors.data import MAX_SOURCE_BYTES
from harness.tools.transform_sql import compile_pipeline
from harness.tools.transform_transfer import StageResult, _checked_file


def test_transform_engine_matches_the_installed_harness_extra():
    import pyarrow

    pins = {
        f"{requirement.name}{requirement.specifier}"
        for requirement in map(Requirement, requires("daclaw-agent") or ())
        if requirement.name in {"duckdb", "pyarrow"}
        and requirement.marker is not None
        and requirement.marker.evaluate({"extra": "harness"})
        and not requirement.marker.evaluate({"extra": ""})
    }
    assert pins == {f"duckdb=={duckdb.__version__}", f"pyarrow=={pyarrow.__version__}"}
    assert ENGINE == f"duckdb-{duckdb.__version__}/pyarrow-{pyarrow.__version__}"


@pytest.fixture
def local_transform(monkeypatch):
    executor = AsyncMock(return_value={})
    monkeypatch.setattr(transform, "parser_image", lambda: None)
    monkeypatch.setattr(transform, "run_local_module", executor)
    monkeypatch.delenv("DARAOS_HARNESS_SQL_NETWORK_ISOLATION", raising=False)
    return transform.TransformService(None, None, None), executor


@pytest.mark.asyncio
@pytest.mark.parametrize(("platform", "isolate"), [("linux", True), ("darwin", False)])
async def test_local_transform_uses_available_network_isolation(local_transform, monkeypatch, platform, isolate):
    service, executor = local_transform
    with monkeypatch.context() as host:
        host.setattr(sys, "platform", platform)
        await service._sandbox({}, None)
    assert executor.await_args.args[1]["isolate_network"] is isolate


@pytest.mark.asyncio
async def test_non_linux_transform_rejects_required_network_isolation(local_transform, monkeypatch):
    service, executor = local_transform
    monkeypatch.setenv("DARAOS_HARNESS_SQL_NETWORK_ISOLATION", "1")
    with monkeypatch.context() as host:
        host.setattr(sys, "platform", "darwin")
        with pytest.raises(ValueError, match="Linux.*Compose"):
            await service._sandbox({}, None)
    executor.assert_not_awaited()


@pytest.mark.parametrize(
    ("sql", "reason"),
    [
        ("SELECT seats FROM source('missing')", "unknown source"),
        ("SELECT current_timestamp FROM source('arrivals')", "runtime-dependent"),
        ("SELECT random() FROM source('arrivals')", "deterministic"),
        ("SELECT other.trim(seats) FROM source('arrivals')", "'trim' in model out"),
        ("SELECT main.random() FROM source('arrivals')", "'random' in model out"),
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


def test_pipeline_executes_standard_sql_forms_normalized_by_duckdb():
    spec = TransformArguments(
        sources={"orders": "orders.csv", "customers": "customers.csv"},
        models=[{"name": "out", "layer": "fct", "sql": """
            SELECT SUBSTRING(c.region FROM 1) AS region, COUNT(*) AS orders, SUM(o.amount) AS total
            FROM source('orders') AS o
            JOIN source('customers') AS c ON TRIM(o.customer_id) = TRIM(c.customer_id)
            GROUP BY 1 ORDER BY 1
        """}],
        output_model="out",
    )
    with duckdb.connect(":memory:") as connection:
        connection.execute("CREATE TEMP TABLE _de_src_orders AS SELECT * FROM (VALUES "
                           "(' C1', 47), ('C1', 31), ('C2', 17)) AS t(customer_id, amount)")
        connection.execute("CREATE TEMP TABLE _de_src_customers AS SELECT * FROM (VALUES "
                           "('C1', 'East'), ('C2', 'West')) AS t(customer_id, region)")
        pipeline = compile_pipeline(connection, spec)
        assert connection.execute(pipeline.models[0].query).fetchall() == [("East", 2, 78), ("West", 1, 17)]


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
