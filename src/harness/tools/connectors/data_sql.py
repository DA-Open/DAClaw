"""The disposable DuckDB executor. Receives only the admitted catalog and SQL."""
import ctypes
import errno
import json
import math
from collections import Counter
from datetime import date, datetime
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


def _calendar_grain(result):
    """Describe observed ISO dates only. Never extrapolate from a capped result."""
    if result.capped or not 2 <= len(result.rows) <= 2048:
        return {}
    for i in range(min(len(result.columns), 16)):
        days = set()
        for row in result.rows:
            value = row[i]
            if value is None:
                continue
            if isinstance(value, datetime):
                value = value.date()
            elif isinstance(value, str) and 10 <= len(value) <= 35 and value[4:5] == "-" and value[7:8] == "-":
                try:
                    value = datetime.fromisoformat(value).date()
                except ValueError:
                    break
            if type(value) is not date:
                break
            days.add(value)
        else:
            if len(days) < 2:
                continue
            months = {d.year * 12 + d.month for d in days}
            span = max(months) - min(months) + 1
            if len(days) != len(months) or span != len(months):
                return {"calendar_grain": {"column": i+1, "dates": len(days), "months": len(months),
                                           "missing_months": span-len(months)}}
    return {}


def _limited_dates(root, rows):
    """An explicit sample is not the full calendar, even if the result fits in the preview."""
    if root.get("sample") or (root.get("from_table") or {}).get("sample"):
        return True
    for mod in root.get("modifiers", []):
        if mod["type"] not in {"LIMIT_MODIFIER", "LIMIT_PERCENT_MODIFIER"}:
            continue
        if (offset := mod.get("offset")) and offset.get("value", {}).get("value") != 0:
            return True
        if limit := mod.get("limit"):
            constant = limit.get("value", {})
            if constant.get("is_null"):  # LIMIT ALL
                continue
            cap = constant.get("value")
            if type(cap) is not int or (cap < 100 if mod["type"] == "LIMIT_PERCENT_MODIFIER" else cap <= rows):
                return True
    return False


def _data_quality(result):
    counts = [[0, 0, 0] for _ in result.columns[:128]]
    nonfinite = Counter()
    for row in result.rows:
        for index, (value, tally) in enumerate(zip(row, counts), 1):
            if value is None:
                tally[0] += 1
            elif isinstance(value, str) and not value.strip():
                tally[1] += 1
            elif type(value) in (int, float, Decimal) and value == 0:
                tally[2] += 1
            elif isinstance(value, float) and not math.isfinite(value):
                nonfinite[index] += 1
    return {"scope": "captured_rows" if result.capped else "complete_result", "rows": len(result.rows),
            **({"nonfinite": [{"position": i, "rows": n} for i, n in nonfinite.items()]} if nonfinite else {}),
            "columns": [{"name": name, "null": null, "blank": blank, "zero": zero}
                        for name, (null, blank, zero) in zip(result.columns, counts) if null or blank or zero]}


def _date_input(node):
    if (node.get("class") == "CAST" and node.get("try_cast")
            and node["cast_type"]["id"] in {"DATE", "TIMESTAMP", "TIMESTAMP_TZ"}):
        return node["child"]
    if node.get("function_name") == "try_strptime" and node.get("children"):
        return node["children"][0]
    return {}


def _count_review(root, result):
    """Use only direct counts in this result. Never promote a subset to full-table evidence."""
    table = root.get("from_table") or {}
    if (root.get("type") != "SELECT_NODE" or table.get("type") != "BASE_TABLE"
            or table.get("sample") or table.get("schema_name") or table.get("catalog_name")
            or table.get("column_name_alias") or root.get("cte_map", {}).get("map")
            or root.get("aggregate_handling") != "STANDARD_HANDLING"
            or any(root.get(key) for key in ("sample", "where_clause", "having", "qualify"))
            or any(mod["type"] != "ORDER_MODIFIER" for mod in root.get("modifiers", []))):
        return {}
    fields = root["select_list"]
    if any(f.get("class") not in ("FUNCTION", "COLUMN_REF", "CONSTANT", "CAST") for f in fields):
        return {}
    positions, raw, converted = {}, {}, {}
    for pos, field in enumerate(fields, 1):
        args = field.get("children", [])
        if (field.get("class") != "FUNCTION" or field.get("filter") or field.get("schema")
                or field.get("catalog") or len(args) != 1):
            continue
        fn, arg = field["function_name"], args[0]
        if fn == "count" and arg.get("class") == "COLUMN_REF":
            names = tuple(arg["column_names"])
            if field.get("distinct"):
                raw.setdefault(names, pos)
                positions[str(pos)] = names[-1]
            else:
                raw[names] = pos
        elif fn in {"count", "min", "max"} and not field.get("distinct"):
            source = _date_input(arg)
            if source.get("class") == "COLUMN_REF":
                converted.setdefault(tuple(source["column_names"]), []).append((fn, pos))
    review = {}
    if 0 < len(positions) <= 8:
        review["distinct_scope"] = {"table": table["table_name"], "grouped": bool(root["group_sets"]),
                                    "columns": positions}
    for names in raw.keys() & converted.keys():
        pos = raw[names]
        if str(pos) in positions:
            review["raw_date_distinct"] = True
        # A distinct input count only bounds non-NULL inputs from below. Never compare
        # two distinct counts: different spellings can represent the same date.
        if result is not None and not result.capped and len(fields) == len(result.columns) <= 128:
            for fn, other in converted[names]:
                if fn == "count" and any(row[pos - 1] > row[other - 1] for row in result.rows):
                    review["date_count_gap"] = True
    return review


def _comparison_arm(node):
    """Return the source and filter field for a simple, directly filtered SELECT."""
    table = node.get("from_table") or {}
    if (table.get("type") != "BASE_TABLE" or table.get("column_name_alias")
            or node.get("cte_map", {}).get("map")):
        return None
    predicate = node.get("where_clause") or {}
    if predicate.get("class") == "BETWEEN":
        column, bounds = predicate["input"], (predicate["lower"], predicate["upper"])
    elif predicate.get("class") == "COMPARISON":
        column, bounds = predicate["left"], (predicate["right"],)
        if predicate["right"].get("class") == "COLUMN_REF":
            column, bounds = predicate["right"], (predicate["left"],)
    else:
        return None
    if column.get("class") != "COLUMN_REF":
        return None
    for bound in bounds:
        if bound.get("class") == "CAST":
            bound = bound["child"]
        if bound.get("class") != "CONSTANT":
            return None
    source = tuple(table[key].lower() for key in ("catalog_name", "schema_name", "table_name"))
    return source, column["column_names"][-1].lower()


def _joined_groups(root):
    """Two labelled UNION ALL branches carry columns of the same joined source."""
    node = root
    outer = root.get("from_table") or {}
    if outer.get("type") == "BASE_TABLE" and not (outer.get("catalog_name") or outer.get("schema_name")):
        # Only inspect an actual input. Unused CTEs and local name shadowing prove nothing.
        for cte in root.get("cte_map", {}).get("map", []):
            if cte["key"].casefold() == outer["table_name"].casefold():
                node = cte["value"]["query"]["node"]
                break
    if node.get("setop_type") != "UNION" or not node.get("setop_all"):
        return False

    def arm(branch):
        table = branch.get("from_table") or {}
        source = table.get("left") or {}
        if (table.get("type") != "JOIN" or table.get("join_type") != "INNER"
                or source.get("type") != "BASE_TABLE" or source.get("column_name_alias")
                or branch.get("cte_map", {}).get("map")):
            return None
        alias = (source.get("alias") or source["table_name"]).casefold()
        columns, labels = set(), {}
        for i, field in enumerate(branch.get("select_list", [])):
            names = field.get("column_names", [])
            if len(names) == 2 and names[0].casefold() == alias:
                columns.add((i, names[1].casefold()))
            if field.get("class") == "CONSTANT" and isinstance(value := field["value"].get("value"), str):
                labels[i] = value
        return tuple(source[k].casefold() for k in ("catalog_name", "schema_name", "table_name")), columns, labels

    left, right = arm(node["left"]), arm(node["right"])
    return bool(left and right and left[0] == right[0] and left[1] & right[1]
                and any(left[2][i] != right[2][i] for i in left[2].keys() & right[2].keys()))


def _global_denominator(node):
    """Only flag a directly pooled sum, never partitions, moving frames or column names."""
    if node.get("function_name") != "/" or len(node.get("children", ())) != 2:
        return False
    term = node["children"][1]
    if term.get("function_name") == "nullif" and len(term.get("children", ())) == 2:
        term = term["children"][0]
    return (term.get("type") == "WINDOW_AGGREGATE" and term.get("function_name") == "sum"
            and not term.get("partitions") and not term.get("orders")
            and term.get("exclude_clause") == "NO_OTHER"
            and term.get("start") == "UNBOUNDED_PRECEDING"
            and term.get("end") in {"CURRENT_ROW_RANGE", "UNBOUNDED_FOLLOWING"})


def _query_review(con, statement, *, full_csv, result=None):
    """Report structural facts about the executed query, never SQL text or an inferred business rule."""
    lowered = statement.lower()
    grain = _calendar_grain(result) if result is not None else {}
    counts = not full_csv and "count" in lowered and ("distinct" in lowered or "try_" in lowered)
    if not (counts or "union" in lowered or "over" in lowered or "try_" in lowered
            or (full_csv and "sample" in lowered) or grain):
        return grain
    try:
        tree = json.loads(con.execute("SELECT json_serialize_sql(?)", [statement]).fetchone()[0])
        root = tree["statements"][0]["node"]
        if grain and _limited_dates(root, len(result.rows)):
            grain = {}
        nodes = [root]
        found = distinct = False
        review = _count_review(root, result) if counts else {}
        if not full_csv and "union" in lowered and _joined_groups(root):
            review["shared_join_source"] = True
        fields = root.get("select_list", [])
        if grain and len(fields) == len(result.columns):
            field = fields[grain["calendar_grain"]["column"] - 1]
            if field.get("function_name") in {"min", "max"}:
                grain = {}  # Group boundaries need not form a time series.
        while nodes:
            node = nodes.pop()
            if isinstance(node, list):
                nodes.extend(node)
            elif isinstance(node, dict):
                # A clause can be in an unused CTE. Never infer which rows reached the export.
                if full_csv and (sample := node.get("sample")):
                    seed = sample.get("seed")
                    review.setdefault("sample_clauses", []).append({
                        "method": sample["method"], "size": sample["sample_size"]["value"],
                        "unit": "percent" if sample["is_percentage"] else "rows",
                        "seed": seed if isinstance(seed, int) and seed >= 0 else None,
                    })
                if full_csv and node.get("class") == "COMPARISON" and any(
                        node[side].get("function_name") in {"%", "mod"} for side in ("left", "right")):
                    review["modulo_comparison"] = True
                if not full_csv and _global_denominator(node):
                    review["global_denominator"] = True
                if _date_input(node):
                    review["nullable_date_parse"] = True
                if node.get("setop_type") in ("UNION", "UNION_BY_NAME"):
                    if full_csv:
                        found = True
                        distinct |= not node["setop_all"]
                    if node["setop_all"]:
                        left, right = _comparison_arm(node["left"]), _comparison_arm(node["right"])
                        if left and right and left[0] == right[0] and left[1] != right[1]:
                            review["shared_filter_source"] = True
                if node.get("class") == "SUBQUERY" and node.get("subquery_type") == "SCALAR":
                    inner = node["subquery"]["node"]
                    fields = inner.get("select_list", [])
                    if (inner.get("where_clause") and len(fields) == 1
                            and fields[0].get("type") == "WINDOW_ROW_NUMBER"):
                        review["filtered_row_number"] = True
                if node.get("class") == "WINDOW":
                    if node.get("type") == "WINDOW_LAG":
                        review["row_lag"] = True
                        offset = node.get("offset_expr") or {}
                        if offset.get("class") == "CONSTANT":
                            depth = offset["value"].get("value")
                            if type(depth) is int and depth > review.get("lag_depth", 1):
                                review["lag_depth"] = depth
                    if node.get("type") == "WINDOW_AGGREGATE" and node.get("start") == "EXPR_PRECEDING_ROWS":
                        review["bounded_rows"] = True
                nodes.extend(node.values())
        if found:
            review["union"] = {"deduplicates": distinct, "ordered": any(
                m["type"] == "ORDER_MODIFIER" for m in root["modifiers"])}
        return grain | review
    except (duckdb.Error, ValueError, TypeError, IndexError, KeyError, RecursionError):
        return grain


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
                    # Parse only the bounded statement. A slow source can rule out
                    # another scan for join diagnostics, not change what the SQL means.
                    output["data_quality"].update(_query_review(con, statement, full_csv=full_csv, result=result))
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
