"""The disposable DuckDB executor. Receives only the admitted catalog and SQL."""
import ctypes
import errno
from collections import Counter
from decimal import Decimal, InvalidOperation, localcontext
from pathlib import Path
import sys
from time import monotonic

import duckdb
from pydantic import TypeAdapter

if sys.platform == "linux":
    import resource

from ..local_process import load_seccomp, read_local_request
from ...results.checkers.analysis_evidence import CsvOutputSchema
from .data import FullCsvLimit, ReadonlySource, _quoted, _render, _to_csv, file_digest, open_readonly, register_source, run_readonly
from .join_grain import review_join_grain

REPLY = TypeAdapter(dict)
MAX_REPLY_BYTES = 32 * 1024 * 1024
SQL_ADDRESS_SPACE_BYTES = 1536 * 1024 * 1024
REVIEW_START_LIMIT_SECONDS = 2


def _data_quality(result):
    counts = [[0, 0, 0] for _ in result.columns[:128]]
    for row in result.rows:
        for value, tally in zip(row, counts):
            if value is None:
                tally[0] += 1
            elif isinstance(value, str) and not value.strip():
                tally[1] += 1
            elif type(value) in (int, float, Decimal) and value == 0:
                tally[2] += 1
    return {"scope": "captured_rows" if result.capped else "complete_result", "rows": len(result.rows),
            "columns": [{"name": name, "null": null, "blank": blank, "zero": zero}
                        for name, (null, blank, zero) in zip(result.columns, counts) if null or blank or zero]}


def _stack_value(value, numeric, factor):
    if value is None:
        return None
    if numeric:
        value = Decimal(str(value))
        if not value.is_finite():
            raise ValueError("non-finite conversion input")
        return value * factor
    return str(value)


def _review_stack(con, sources, result, schema, digests, deadline):
    """Reconstruct a declared stack from admitted views, counting whole rows with duplicates."""
    schema.validate_stack()
    contract = schema.stack_digest()
    stack = schema.stack
    if result.capped or result.columns != schema.columns:
        return {"contract": contract, "status": "unknown", "reason": "capped_or_output_columns"}
    catalog = {name.casefold(): name for src in sources if str(src.path) in digests
               for name in (src.tables or {src.primary: src.primary}).values()}
    numeric = {name for item in stack.inputs for name in item.scale}
    observed = {}
    seen = set()
    try:
        with localcontext() as context:
            context.prec = 96
            balance = Counter(tuple(_stack_value(value, name in numeric, 1)
                                    for name, value in zip(schema.columns, row, strict=True)) for row in result.rows)
            for item in stack.inputs:
                if item.table.casefold() not in catalog:
                    return {"contract": contract, "status": "unknown", "reason": "unregistered_source"}
                fields = ["?" if name == stack.source_column else
                          _quoted(item.fields[name]) if item.fields[name] is not None else "NULL"
                          for name in schema.columns]
                factors = [item.scale.get(name, 1) for name in schema.columns]
                if monotonic() >= deadline:
                    return {"contract": contract, "status": "unknown", "reason": "time_budget"}
                labels = [item.label or item.table] if stack.source_column is not None else []
                cursor = con.execute(f"SELECT {', '.join(fields)} FROM {_quoted(catalog[item.table.casefold()])}", labels)
                count = 0
                while batch := cursor.fetchmany(128):
                    if monotonic() >= deadline:
                        return {"contract": contract, "status": "unknown", "reason": "time_budget"}
                    for row in batch:
                        key = tuple(_stack_value(value, name in numeric, factor) for name, value, factor in
                                    zip(schema.columns, row, factors, strict=True))
                        if stack.distinct:
                            if key in seen:
                                continue
                            seen.add(key)
                        if balance[key] <= 0:
                            return {"contract": contract, "status": "mismatch", "reason": "row_values_or_multiplicity",
                                    "source": item.table}
                        balance[key] -= 1
                    count += len(batch)
                observed[item.table] = count
    except (duckdb.Error, InvalidOperation, ValueError, TypeError):
        return {"contract": contract, "status": "unknown", "reason": "source_column_or_conversion"}
    if any(balance.values()):
        return {"contract": contract, "status": "mismatch", "reason": "extra_output_rows"}
    return {"contract": contract, "status": "matched", "source_rows": observed}


def limit_address_space():
    if sys.platform == "linux":
        _, hard = resource.getrlimit(resource.RLIMIT_AS)
        limit = SQL_ADDRESS_SPACE_BYTES if hard == resource.RLIM_INFINITY else min(hard, SQL_ADDRESS_SPACE_BYTES)
        resource.setrlimit(resource.RLIMIT_AS, (limit, limit))


def disable_network():
    """The Linux deployment also denies new sockets below Python and DuckDB."""
    if sys.platform != "linux":
        raise ValueError("The SQL network sandbox requires Linux")
    seccomp = load_seccomp()
    seccomp.seccomp_init.argtypes = (ctypes.c_uint32,)
    seccomp.seccomp_init.restype = ctypes.c_void_p
    seccomp.seccomp_syscall_resolve_name.argtypes = (ctypes.c_char_p,)
    seccomp.seccomp_rule_add.argtypes = (ctypes.c_void_p, ctypes.c_uint32, ctypes.c_int, ctypes.c_uint)
    seccomp.seccomp_load.argtypes = (ctypes.c_void_p,)
    seccomp.seccomp_release.argtypes = (ctypes.c_void_p,)
    seccomp.seccomp_attr_set.argtypes = (ctypes.c_void_p, ctypes.c_int, ctypes.c_uint32)
    allow, deny = 0x7FFF0000, 0x00050000 | errno.EPERM
    thread_sync = 4  # SCMP_FLTATR_CTL_TSYNC
    context = seccomp.seccomp_init(allow)
    if not context:
        raise OSError("could not initialize SQL seccomp filter")
    try:
        if seccomp.seccomp_attr_set(context, thread_sync, 1) < 0:
            raise OSError("could not apply SQL seccomp to all threads")
        for name in (b"socket", b"socketcall", b"io_uring_setup"):
            number = seccomp.seccomp_syscall_resolve_name(name)
            if number >= 0 and seccomp.seccomp_rule_add(context, deny, number, 0) < 0:
                raise OSError(f"could not restrict {name.decode()} in the SQL executor")
        if seccomp.seccomp_load(context) < 0:
            raise OSError("could not activate SQL seccomp filter")
    finally:
        seccomp.seccomp_release(context)


def execute(request):
    started = monotonic()
    if "statements" not in request:
        return register_source(Path(request["path"]), request["kind"], request["name"],
                               request["catalog"], request["registration"])
    sources = [ReadonlySource(**(entry | {"path": Path(entry["path"])})) for entry in request["sources"]]
    digests = request["digests"]
    full_csv = request.get("full_csv", False)
    if full_csv and (not digests or len(request["statements"]) != 1 or request["preview"] is None):
        raise ValueError("full_csv requires one version-locked analysis query with a preview")
    schema = CsvOutputSchema.model_validate(request["stack_schema"]) if request.get("stack_schema") is not None else None
    if schema is not None and (schema.stack is None or not digests or len(request["statements"]) != 1
                               or request["preview"] is None):
        raise ValueError("stack review requires one version-locked analysis query and a declared stack")
    for path, digest in digests.items():
        if file_digest(Path(path)) != digest:
            raise ValueError("source changed again")
    results = []
    with open_readonly(sources) as con:
        for statement in request["statements"]:
            result = run_readonly(con, statement, full_csv=full_csv)
            output = {"columns": result.columns, "row_count": result.row_count, "capped": result.capped}
            if result.csv is not None:
                output["full_csv"] = True
            if request["preview"] is not None:
                output["preview"] = _render(result.columns, result.rows[:request["preview"]],
                                            result.row_count, result.capped)
                # Preserve the distinction before CSV turns numbers and numeric-looking text into identical cells.
                values = result.rows[0] if len(result.rows) == 1 else ()
                output["numeric_columns"] = [name for name, value in zip(result.columns, values)
                                             if type(value) in (int, float, Decimal)]
                if request.get("series_columns"):
                    # Chart measures may have many rows. Preserve SQL types before CSV removes them.
                    output["series_numeric_columns"] = [
                        name for name, values in zip(result.columns, zip(*result.rows))
                        if any(value is not None for value in values)
                        and all(value is None or type(value) in (int, float, Decimal) for value in values)
                    ]
            if request["rows"] is not None:
                output["rows"] = result.rows[:request["rows"]]
            if request["preview"] is not None or request["rows"] is not None:
                output["csv"] = result.csv if result.csv is not None else _to_csv(result.columns, result.rows)
            # Interactive versioned queries request a preview. Leave older unlocked
            # data and rows-only replay unchanged.
            if request["preview"] is not None and digests:
                review = review_join_grain(con, sources, statement, result.columns, digests,
                                           budget_expired=monotonic() - started >= REVIEW_START_LIMIT_SECONDS,
                                           coverage=bool(request.get("quality_review")))
                if review:
                    if coverage := review.pop("coverage", None):
                        output["join_coverage"] = coverage
                    output["join_grain"] = review
                if request.get("quality_review"):
                    output["data_quality"] = _data_quality(result)
                if schema is not None:
                    output["stack_review"] = _review_stack(con, sources, result, schema, digests,
                                                          monotonic() + REVIEW_START_LIMIT_SECONDS)
            results.append(output)
    for path, digest in digests.items():
        if file_digest(Path(path)) != digest:
            raise ValueError("source changed during query execution")
    return results


if __name__ == "__main__":
    request = read_local_request()
    try:
        limit_address_space()
        if request["isolate_network"]:
            disable_network()
        reply = REPLY.dump_json({"result": execute(request)}, fallback=str)
    except FullCsvLimit as exc:
        reply = REPLY.dump_json({"csv_limit": str(exc)})
    except ValueError as exc:
        reply = REPLY.dump_json({"invalid": str(exc)})
    except (duckdb.OutOfMemoryException, MemoryError):
        reply = REPLY.dump_json({"memory_limit": "SQL engine exhausted its memory allowance"})
    except (duckdb.Error, OSError) as exc:
        reply = REPLY.dump_json({"error": f"{type(exc).__name__}: {exc}"})
    if len(reply) > MAX_REPLY_BYTES:
        reply = REPLY.dump_json({"error": "SQL result exceeds the local response limit"})
    sys.stdout.buffer.write(reply)
