"""Run a validated pipeline and stream one bounded Parquet file."""

from __future__ import annotations

from hashlib import sha256
import io
from pathlib import Path
import sys

import duckdb
import pyarrow
from pyarrow.parquet import ParquetWriter

from ..fixed_job_recipe import FixedJobPlan, MAX_GROUPS, MAX_INPUT_BYTES, OUTPUT_MODEL, csv_column, frequency_result
from ..order_refunds_recipe import OUTPUT_MODEL as ORDER_REFUND_OUTPUT, RECIPE as ORDER_REFUND_RECIPE, summarize
from ..personal.transform_types import DUCKDB_VERSION, PYARROW_VERSION, TransformArguments
from .connectors.data import (
    MAX_SOURCE_BYTES, _literal, _quoted, _restricted_connection, _SUFFIXES, bind_delimited, duckdb_relations, file_digest,
    snapshot_tables,
)
from .connectors.data_preparation import PLACEHOLDERS, register_label_key
from .connectors.data_sql import disable_network, limit_address_space, REPLY
from .local_process import read_local_request
from .transform_sql import compile_pipeline

_OUTPUT_ROWS_PER_BATCH = 4096
_NUMBERS = ("INT", "DOUBLE", "FLOAT", "DECIMAL", "REAL")


class LimitingWriter(io.RawIOBase):
    def __init__(self, stream):
        self.stream = stream
        self.size = 0

    def writable(self):
        return True

    def write(self, data):
        if self.size + len(data) > MAX_SOURCE_BYTES:
            raise ValueError("derived Parquet exceeds the 500 MiB output limit")
        written = self.stream.write(data)
        self.size += written
        return written

    def tell(self):
        return self.size


def _sample(con, table, columns):
    # Bound both the SQL result and the parser-to-API receipt independently of table width.
    display = columns[:8]
    projection = ", ".join(f"left(cast({_quoted(column)} as varchar), 64)" for column, *_ in display)
    rows = con.execute(f"SELECT {projection} FROM {table} LIMIT 3").fetchall()
    return {"columns": [{"name": column[:128], "type": kind[:96]} for column, kind, *_ in display],
            "rows": rows, "column_count": len(columns)}


def _check_model(con, table, name):
    columns = con.execute(f"DESCRIBE {table}").fetchall()
    if not 1 <= len(columns) <= 128:
        raise ValueError(f"model {name} must produce between 1 and 128 columns")
    counts = ["count(*)"]
    for col, kind, *_ in columns:
        ident = _quoted(col)
        if kind == "VARCHAR":
            values = ", ".join(map(_literal, PLACEHOLDERS))
            usable = f"lower(trim({ident})) NOT IN ({values})"
        else:
            usable = f"{ident} IS NOT NULL"
        zero = f"{ident} = 0" if kind.startswith(_NUMBERS) or kind.startswith("U") and "INT" in kind else "false"
        counts.extend((f"count({ident})", f"count_if({usable})", f"count_if({zero})"))
    rows, *checks = con.execute(f"SELECT {', '.join(counts)} FROM {table}").fetchone()
    warnings = []
    for (col, *_), (nonnull, usable, zero) in zip(columns, zip(checks[::3], checks[1::3], checks[2::3])):
        if rows and not usable:
            problem = "all placeholder or NULL" if nonnull else "all NULL"
            raise ValueError(f"quality error in model {name}: column {col!r} is {problem}")
        if rows and zero == rows:
            warnings.append(f"column {col!r} is zero in every row")
    return {"name": name, "status": "ok", "row_count": rows, "warnings": warnings,
            "sample": _sample(con, table, columns)}


def _bind_sources(con, inputs, spec):
    workbooks, databases = {}, {}
    for index, (name, source) in enumerate(sorted(inputs.items())):
        path = Path(source["path"])
        kind = _SUFFIXES.get(path.suffix.lower())
        view = _quoted(f"_de_src_{name}")
        if kind == "xlsx":
            workbooks.setdefault(path, {})[name] = spec.worksheets.get(name)
            continue
        elif kind in ("sqlite", "pgdump", "duckdb"):
            if path not in databases:
                databases[path] = (duckdb_relations(con, path, f"_de_db_{index}") if kind == "duckdb"
                                   else snapshot_tables(kind, path))
            tables = databases[path]
            label = spec.database_tables.get(name)
            if label is None and len(tables) == 1:
                label = next(iter(tables))
            if label not in tables:
                raise ValueError(f"set database_tables for {name} to an exact original table name from data.connect")
            if kind in ("sqlite", "pgdump"):
                con.register(f"_de_src_{name}", tables[label])
                continue
            relation = tables[label]
        elif kind in ("csv", "tsv"):
            decoded = bind_delimited(con, path, kind, f"_de_src_{name}", temporary=True)
            if decoded and decoded != source["sha256"]:
                raise ValueError("source changed during CSV decoding")
            continue
        elif kind == "parquet":
            relation = f"read_parquet({_literal(path)})"
        else:
            raise ValueError(f"unsupported registered source type: {kind}")
        con.execute(f"CREATE TEMP VIEW {view} AS SELECT * FROM {relation}")
    if workbooks:
        from .workbook import excel_table, excel_tables

        for path, aliases in workbooks.items():
            titles = list(aliases.values())
            if titles == [None]:
                alias, = aliases
                con.register(f"_de_src_{alias}", excel_table(path))
                continue
            if None in titles or len(set(titles)) != len(titles):
                raise ValueError("a repeated workbook input must name a different explicit worksheet for each alias")
            tables, _ = excel_tables(path, titles)
            for alias, title in aliases.items():
                con.register(f"_de_src_{alias}", tables[title])


def _write_parquet(con, query, output):
    with con.execute(query).to_arrow_reader(_OUTPUT_ROWS_PER_BATCH) as batches:
        with output.open("xb") as file, LimitingWriter(file) as bounded:
            with ParquetWriter(bounded, batches.schema, compression="snappy") as writer:
                for batch in batches:
                    writer.write_batch(batch)


def _fixed_csv(path, expected_sha256):
    with path.open("rb") as handle:
        data = handle.read(MAX_INPUT_BYTES + 1)
    if len(data) > MAX_INPUT_BYTES or sha256(data).hexdigest() != expected_sha256:
        raise ValueError("the CSV differs from its admitted version or exceeds the fixed job size limit")
    return data


def _run_fixed_job(request, spec, inputs):
    plan = FixedJobPlan.model_validate(request["fixed_job"])
    if (len(inputs) != 1 or spec.output_model != OUTPUT_MODEL
            or [model.name for model in spec.models] != [OUTPUT_MODEL]):
        raise ValueError("a fixed column frequency job requires one CSV input and one frequency output")
    source = next(iter(inputs.values()))
    path = Path(source["path"])
    if path.suffix.lower() != ".csv":
        raise ValueError("a fixed column frequency job requires a CSV input")
    values = csv_column(_fixed_csv(path, source["sha256"]), plan.column)
    output = Path(request["output_path"])
    with _restricted_connection([], threads=1) as con:
        # Keep input binding in DuckDB. The Arrow scan can reserve more
        # virtual address space than the parser permits for this small job.
        con.execute('CREATE TEMP TABLE _fixed_counts AS SELECT v AS "value", count(*) AS "count" '
                    'FROM UNNEST(?::VARCHAR[]) AS src(v) GROUP BY v', [values])
        rows = con.execute(f'SELECT "value", "count" FROM _fixed_counts LIMIT {MAX_GROUPS + 1}').fetchall()
        result = frequency_result(rows, len(values))
        if result != plan.result:
            raise ValueError("device result does not match the admitted CSV's full column frequencies")
        # The validated table is also the sole source of the published rows.
        con.execute("""CREATE TEMP VIEW _fixed_output AS
            SELECT CASE WHEN "value" IS NULL THEN 'empty' ELSE 'value' END AS kind,
                   coalesce("value", '') AS "value", "count"
            FROM _fixed_counts""")
        model = {"name": OUTPUT_MODEL, "status": "ok", "row_count": len(rows), "warnings": [], "upstream": [],
                 "sample": _sample(con, "_fixed_output", con.execute("DESCRIBE _fixed_output").fetchall())}
        _write_parquet(con, 'SELECT * FROM _fixed_output ORDER BY kind, "value"', output)
    _fixed_csv(path, source["sha256"])
    return {"pipeline_version": plan.pipeline_version, "models": [model], "source_samples": {},
            "sha256": file_digest(output), "size_bytes": output.stat().st_size}


def _run_order_refunds(request, spec, inputs):
    plan = request["order_refunds"]
    expected = {"orders_1", "refunds_1", "orders_2", "refunds_2"}
    if plan["recipe"] != ORDER_REFUND_RECIPE or set(inputs) != expected or spec.output_model != ORDER_REFUND_OUTPUT:
        raise ValueError("the admitted order and refund plan is unavailable")
    results = summarize(plan, inputs)
    output = Path(request["output_path"])
    # Reuse the single-threaded Parquet path from fixed jobs instead of
    # converting Python Decimal rows directly through Arrow in this child.
    with _restricted_connection([], threads=1) as con:
        con.execute("""CREATE TEMP TABLE _refund_totals (
            month VARCHAR, order_rows BIGINT, refund_rows BIGINT,
            gross_amount DECIMAL(26,2), refund_amount DECIMAL(26,2), net_amount DECIMAL(26,2),
            matched_orders BIGINT, max_refunds BIGINT)""")
        columns = [row[0] for row in con.execute("DESCRIBE _refund_totals").fetchall()]
        rows = [[row[name] for name in columns] for row in results]
        con.executemany("INSERT INTO _refund_totals VALUES (?, ?, ?, ?, ?, ?, ?, ?)", rows)
        _write_parquet(con, "SELECT * FROM _refund_totals ORDER BY month", output)
    if any(file_digest(Path(item["path"])) != item["sha256"] for item in inputs.values()):
        raise ValueError("a confirmed source changed during reconciliation")
    sample = {"columns": [{"name": name} for name in columns],
              "rows": [[str(value) for value in row] for row in rows], "column_count": len(columns)}
    model = {"name": ORDER_REFUND_OUTPUT, "status": "ok", "row_count": len(rows), "warnings": [],
             "upstream": [f"source:{name}" for name in sorted(inputs)], "sample": sample}
    return {"pipeline_version": plan["pipeline_version"], "models": [model], "source_samples": {},
            "sha256": file_digest(output), "size_bytes": output.stat().st_size}


def run_transform(request):
    spec = TransformArguments.model_validate(request["pipeline"])
    inputs = request["inputs"]
    if set(inputs) != set(spec.sources):
        raise ValueError("the admitted input binding does not match the source map")
    if (duckdb.__version__, pyarrow.__version__) != (DUCKDB_VERSION, PYARROW_VERSION):
        raise ValueError(f"transformations require DuckDB {DUCKDB_VERSION} and PyArrow {PYARROW_VERSION}")
    if request.get("fixed_job") is not None:
        return _run_fixed_job(request, spec, inputs)
    if request.get("order_refunds") is not None:
        return _run_order_refunds(request, spec, inputs)
    spec.check_bindings(inputs)
    expected = {}
    for item in inputs.values():
        path = Path(item["path"])
        digest = item["sha256"]
        if expected.setdefault(path, digest) != digest:
            raise ValueError("bindings for one source must have the same admitted version")
    if any(file_digest(path) != digest for path, digest in expected.items()):
        raise ValueError("a source differs from its admitted version")
    with _restricted_connection(list(expected), threads=1) as con:
        register_label_key(con)
        compiled = compile_pipeline(con, spec)
        _bind_sources(con, inputs, spec)
        source_samples = {}
        for alias in inputs:
            view = _quoted(f"_de_src_{alias}")
            schema = con.execute(f"DESCRIBE {view}").fetchall()
            source_samples[alias] = _sample(con, view, schema)
            source_samples[alias]["row_count"] = con.execute(f"SELECT count(*) FROM {view}").fetchone()[0]
        models = []
        for model in compiled.models:
            name = model.definition.name
            table = _quoted(f"_de_model_{name}")
            try:
                con.execute(f"CREATE TEMP TABLE {table} AS ({model.query})", model.definition.parameters)
                models.append(_check_model(con, table, name) | {"upstream": list(model.upstream)})
            except duckdb.OutOfMemoryException:
                raise
            except duckdb.Error as exc:
                raise ValueError(f"SQL error in model {name}: {exc}") from exc
        output = Path(request["output_path"])
        table = _quoted(f"_de_model_{spec.output_model}")
        _write_parquet(con, f"SELECT * FROM {table} ORDER BY ALL", output)
    if any(file_digest(path) != digest for path, digest in expected.items()):
        raise ValueError("a source changed during its transformation")
    return {"pipeline_version": compiled.version, "models": models, "source_samples": source_samples,
            "sha256": file_digest(output), "size_bytes": output.stat().st_size}


def execute(request):
    try:
        return {"result": run_transform(request)}
    except (duckdb.OutOfMemoryException, MemoryError):
        return {"memory_limit": "transformation exhausted its engine memory allowance"}
    except (duckdb.Error, OSError, ValueError) as exc:
        return {"invalid": str(exc)[:2500]}


if __name__ == "__main__":
    request = read_local_request()
    # Arrow initially maps its native libraries before the address-space and socket limits.
    pyarrow.set_cpu_count(1)
    pyarrow.set_io_thread_count(1)
    limit_address_space()
    if request["isolate_network"]:
        disable_network()
    sys.stdout.buffer.write(REPLY.dump_json(execute(request)))
