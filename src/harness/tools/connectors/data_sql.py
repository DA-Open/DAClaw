"""The disposable DuckDB executor. Receives only the admitted catalog and SQL."""
import ctypes
import errno
from decimal import Decimal
from pathlib import Path
import sys
from time import monotonic

import duckdb
from pydantic import TypeAdapter

if sys.platform == "linux":
    import resource

from ..local_process import load_seccomp, read_local_request
from .data import FullCsvLimit, ReadonlySource, _render, _to_csv, file_digest, open_readonly, register_source, run_readonly
from .join_grain import review_join_grain

REPLY = TypeAdapter(dict)
MAX_REPLY_BYTES = 32 * 1024 * 1024
SQL_ADDRESS_SPACE_BYTES = 1536 * 1024 * 1024
REVIEW_START_LIMIT_SECONDS = 2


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
                                           budget_expired=monotonic() - started >= REVIEW_START_LIMIT_SECONDS)
                if review:
                    output["join_grain"] = review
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
