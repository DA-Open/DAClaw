"""The disposable DuckDB executor. Receives only the admitted catalog and SQL."""
import ctypes
import errno
import os
import json
import math
from collections import Counter
from datetime import date, datetime
from decimal import Decimal, InvalidOperation, localcontext
from pathlib import Path
import re
import sys
from time import monotonic

import duckdb
from pydantic import TypeAdapter

if sys.platform == "linux":
    import resource

from ..local_process import load_seccomp, read_local_request
from ...results.checkers.analysis_evidence import CsvOutputSchema
from .data import (
    MAX_ROWS, FullCsvLimit, ReadonlySource, _literal, _quoted, _render, _to_csv, file_digest,
    open_readonly, register_source, run_readonly,
)
from .join_grain import review_identity, review_join_grain
from .science import compute

REPLY = TypeAdapter(dict)
MAX_REPLY_BYTES = 32 * 1024 * 1024
SQL_ADDRESS_SPACE_BYTES = 1536 * 1024 * 1024
REVIEW_START_LIMIT_SECONDS = 2
_NTILE = re.compile(r"\bntile\b", re.I)
_SUM = re.compile(r"\bsum\b", re.I)
_LIMIT = re.compile(r"\blimit\b", re.I)
_ORDER = re.compile(r"\border\s+by\b", re.I)
_GROUP = re.compile(r"\bgroup\s+by\b", re.I)


def _tile_comparison(nodes):
    """A reuse cue, not a claim about the intended intervals or column lineage."""
    def column(expr):
        if expr.get("class") == "SUBQUERY":
            selected = expr["subquery"]["node"].get("select_list", [])
            if len(selected) == 1:
                expr = selected[0]
        return expr["column_names"][-1].lower() if expr.get("class") == "COLUMN_REF" else ""

    # A group summary can itself compare e.g. an average to a maximum.
    # Look for a second relation or a scalar lookup before suggesting reuse.
    if not any(n.get("type") == "JOIN" or n.get("class") == "SUBQUERY" for n in nodes):
        return False
    ordered, minima, maxima, pairs = set(), {}, {}, []
    for node in nodes:
        kind = node.get("class")
        if node.get("type") == "WINDOW_NTILE" and node.get("orders"):
            ordered.add(column(node["orders"][0]["expression"]))
        elif kind == "FUNCTION" and node.get("function_name") in ("min", "max") and len(node["children"]) == 1:
            target = minima if node["function_name"] == "min" else maxima
            target.setdefault(column(node["children"][0]), set()).add(node["alias"].lower())
        elif kind == "COMPARISON" and node["type"].startswith(("COMPARE_LESS", "COMPARE_GREATER")):
            pairs.append((column(node["left"]), column(node["right"])))
        elif kind == "BETWEEN":
            pairs.extend((column(node["input"]), column(node[key])) for key in ("lower", "upper"))
    for key in (ordered - {""}) & minima.keys() & maxima.keys():
        bounds = (minima[key] | maxima[key]) - {""}
        if any(a and b and ((a in bounds) != (b in bounds)) for a, b in pairs):
            return True
    return False


def _order_index(expr, columns):
    if expr["class"] == "COLUMN_REF" and len(expr["column_names"]) == 1:
        name = expr["column_names"][0].casefold()
        matches = [i for i, column in enumerate(columns) if column.casefold() == name]
        return matches[0] if len(matches) == 1 else None
    if expr["class"] == "CONSTANT":
        pos = expr["value"]["value"]
        if type(pos) is int and 1 <= pos <= len(columns):
            return pos - 1
    return None


def _order_ties(root, columns, rows):
    """A warning only. Inspect adjacent rows with all visible top-level keys."""
    orders = next((m["orders"] for m in root.get("modifiers", ()) if m["type"] == "ORDER_MODIFIER"), ())
    if not 1 <= len(orders) <= 8:
        return False
    indices = [_order_index(order["expression"], columns) for order in orders]
    if None in indices:
        return False
    return any(left != right and all(left[i] == right[i] for i in indices)
               for left, right in zip(rows[:127], rows[1:128]))


def _ranked_measure(root, output):
    """Only flag explicit top-level numeric shortlists; never guess a metric from names."""
    modifiers = {m["type"]: m for m in root.get("modifiers", ())}
    orders = modifiers.get("ORDER_MODIFIER", {}).get("orders")
    limit = modifiers.get("LIMIT_MODIFIER", {})
    amount = (limit.get("limit") or {}).get("value", {}).get("value")
    if not orders or limit.get("offset") or type(amount) is not int or not 2 <= amount <= 20:
        return None
    columns = output["columns"]
    index = _order_index(orders[0]["expression"], columns)
    if index is not None and columns[index] in output.get("series_numeric_columns", ()):
        return columns[index]
    return None


def _count_projections(root, columns):
    """Describe outer aggregates by position. No column text becomes a model instruction."""
    projections = root.get("select_list", ())
    if (root.get("type") != "SELECT_NODE" or len(projections) != len(columns)
            or len(columns) != len(set(columns)) or len(columns) > 128):
        return []

    def literal(node, expected):
        value = node.get("value", {}).get("value")
        return node.get("class") == "CONSTANT" and type(value) is int and value == expected

    def operand(node):
        # Only a direct column or its date cast (optionally shifted by a date interval).
        if (node.get("function_name") in {"+", "-"} and len(node["children"]) == 2
                and node["children"][1].get("function_name") in {"to_days", "to_months", "to_hours"}):
            node = node["children"][0]
        dated = node.get("class") == "CAST" and node["cast_type"]["id"] in {"DATE", "TIMESTAMP", "TIMESTAMP_TZ"}
        if dated:
            node = node["child"]
        return node.get("column_names"), dated

    counts = []
    for index, expr in enumerate(projections):
        if expr.get("type") == "OPERATOR_COALESCE":
            children = expr["children"]
            if len(children) != 2 or not literal(children[1], 0):
                continue
            expr = children[0]
        if expr.get("class") != "FUNCTION" or expr.get("schema") or expr.get("catalog"):
            continue
        op, args, condition = expr["function_name"], expr["children"], expr.get("filter")
        if op == "count_if" and not condition and not expr["distinct"]:
            condition = args[0]
        elif op == "sum" and not condition and not expr["distinct"] and args[0].get("class") == "CASE":
            cases = args[0]["case_checks"]
            if (len(cases) != 1 or not literal(cases[0]["then_expr"], 1)
                    or not literal(args[0]["else_expr"], 0)):
                continue
            condition = cases[0]["when_expr"]
        elif op not in {"count", "count_star"}:
            continue
        unit = "distinct" if expr["distinct"] else "non_null" if op == "count" else "rows"
        kind = "filtered" if condition else "total"
        if condition and condition.get("type") in {
            "COMPARE_GREATERTHAN", "COMPARE_GREATERTHANOREQUALTO", "COMPARE_LESSTHAN", "COMPARE_LESSTHANOREQUALTO",
        }:
            left, date_l = operand(condition["left"])
            right, date_r = operand(condition["right"])
            if left and right and left != right:
                kind = "dates" if date_l and date_r else "ordering"
            elif left and literal(condition["right"], 0) and condition["type"] == "COMPARE_GREATERTHAN":
                kind = "positive"
        counts.append({"index": index, "unit": unit, "kind": kind})
    return counts


def _sql_hints(con, sources, statement, output, *, locked_paths=None, budget_expired=None, rows=()):
    """Bounded hints about referenced views and explicit fields, never a proof of lineage."""
    views = {name.lower() for source in sources for name in
             (source.tables.values() if source.tables else [source.primary])}
    tiles = _NTILE.search(statement) is not None
    offsets = bool(locked_paths and "science" not in output and re.search(
        r"\b(?:lag|lead|row_number)\s*\(|\brows\s+(?:between|\d+)", statement, re.I))
    identity = locked_paths and "science" not in output and _SUM.search(statement)
    shortlist = (locked_paths and "science" not in output and not output.get("capped")
                 and 2 <= output.get("row_count", 0) <= 20 and _LIMIT.search(statement))
    check_order = (locked_paths and "science" not in output and len(rows) >= 2
                   and _ORDER.search(statement) and (_GROUP.search(statement) or _LIMIT.search(statement)))
    counts = (locked_paths and "science" not in output and not output.get("capped")
              and output.get("row_count", 0) <= 1024 and re.search(r"\b(?:count(?:_if)?|sum)\s*\(", statement, re.I)
              and re.search(r"\b(?:filter|case|count_if|paired_n|overlap_n|unknown|unobserved_n|unknown_activity_n)\b",
                            statement, re.I))
    if len(views) >= 2:
        output["sql_scope"] = "?"
    elif not (tiles or offsets or identity or shortlist or check_order or counts):
        return
    try:
        tree = con.execute(f"SELECT json_serialize_sql({_literal(statement)})").fetchone()[0]
        if len(tree) > 256_000:
            return
        root = json.loads(tree)["statements"][0]["node"]
        if counts and (shapes := _count_projections(root, output["columns"])):
            output["count_projections"] = shapes
        if shortlist and (metric := _ranked_measure(root, output)):
            output["data_quality"]["ranked_by"] = metric
        if check_order and _order_ties(root, output["columns"], rows):
            output["order_ties"] = True
        if identity:
            checks = review_identity(con, sources, root, output["columns"], locked_paths, budget_expired)
            if checks:
                output["data_quality"]["identity"] = checks
        if len(views) < 2 and not (tiles or offsets):
            return
        # Only visit referenced CTEs. Binding against the live catalog expands
        # file-backed views to reader functions and loses the admitted aliases.
        ctes = {entry["key"].lower(): entry["value"]["query"] for entry in root["cte_map"]["map"]}
        expanded = set()
        pending = [root]
        expressions = []
        names, fields = set(), set()
        wildcard = False
        while pending:
            node = pending.pop()
            if isinstance(node, list):
                pending.extend(node)
            elif isinstance(node, dict):
                if node is not root and node.get("cte_map", {}).get("map"):
                    return  # Nested name shadowing.
                if offsets and node.get("class") == "WINDOW" and (
                        node.get("type") in {"WINDOW_LAG", "WINDOW_LEAD", "WINDOW_ROW_NUMBER"}
                        or any(str(node.get(key)).endswith("_ROWS") for key in ("start", "end"))):
                    output["row_window"] = True
                if tiles and (node.get("class") or node.get("type") == "JOIN"):
                    expressions.append(node)
                if node.get("type") == "BASE_TABLE":
                    name = node["table_name"].lower()
                    if name in ctes and not node.get("schema_name"):
                        if name not in expanded:
                            expanded.add(name)
                            pending.append(ctes[name])
                    else:
                        names.add(name)
                if node.get("class") == "COLUMN_REF":
                    fields.add(node["column_names"][-1].lower())
                if node.get("class") == "STAR":
                    wildcard = True
                fields.update(key.lower() for key in node.get("using_columns") or ())
                pending.extend(value for key, value in node.items() if key != "cte_map")
        if tiles and _tile_comparison(expressions):
            output["tile_comparison"] = True
        if len(views) < 2 or not names or not names <= views or len(names) > 8 or not all(
                name.isidentifier() for name in names | fields):
            return
        columns = ",".join(sorted(fields)) if fields and not wildcard else "?"
        scope = ",".join(sorted(names)) + " | " + columns
        if len(scope) <= 256:
            output["sql_scope"] = scope
    except (duckdb.Error, OSError, ValueError, KeyError, IndexError, RecursionError, TypeError, MemoryError):
        return


def _calendar_drift(rows):
    """Detect fixed-day series crossing calendar boundaries in the returned sample only."""
    if len(rows) < 3:
        return False
    sample = rows[:128]
    for col in range(min(32, len(sample[0]))):
        dates = set()
        for row in sample:
            value = row[col]
            if isinstance(value, datetime):
                value = value.date()
            elif isinstance(value, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}(?:[ T]\d{2}:\d{2}:\d{2}(?:\.\d+)?)?", value):
                try:
                    value = date.fromisoformat(value[:10])
                except ValueError:
                    break
            if not isinstance(value, date):
                break
            dates.add(value)
        else:
            if len(dates) < 3:
                continue
            seq = sorted(dates)
            gaps = {(b - a).days for a, b in zip(seq, seq[1:])}
            if len(gaps) == 1 and 28 <= min(gaps) <= 31:
                keys = [d.year * 12 + d.month for d in seq]
                if any(b - a != 1 for a, b in zip(keys, keys[1:])):
                    return True
    return False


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
                # Source labels are contract metadata. Attach them when comparing
                # rows, without triggering DuckDB's cold parameter binding.
                fields = ["NULL" if name == stack.source_column else
                          _quoted(item.fields[name]) if item.fields[name] is not None else "NULL"
                          for name in schema.columns]
                factors = [item.scale.get(name, 1) for name in schema.columns]
                if monotonic() >= deadline:
                    return {"contract": contract, "status": "unknown", "reason": "time_budget"}
                cursor = con.execute(f"SELECT {', '.join(fields)} FROM {_quoted(catalog[item.table.casefold()])}")
                count = 0
                while batch := cursor.fetchmany(128):
                    if monotonic() >= deadline:
                        return {"contract": contract, "status": "unknown", "reason": "time_budget"}
                    for row in batch:
                        key = tuple((item.label or item.table) if name == stack.source_column else
                                    _stack_value(value, name in numeric, factor) for name, value, factor in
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


def _read_cursor(cur, statement):
    # The catalog is shared, TEMP macros are local to each cursor.
    from .data_preparation import register_date_parser, register_label_key

    register_label_key(cur)
    register_date_parser(cur)
    try:
        return run_readonly(cur, statement)
    except ValueError as exc:
        return {"invalid": str(exc)}
    except duckdb.OutOfMemoryException:
        return {"memory_limit": "SQL engine exhausted its memory allowance"}
    except duckdb.Error as exc:
        return {"error": f"{type(exc).__name__}: {exc}"}


def _retry_partitioned_read(con, statement):
    # A different worker count can change DuckDB's partitioning under the same
    # memory cap. All sibling cursors are closed before changing this setting.
    if (getattr(os, "process_cpu_count", os.cpu_count)() or 1) < 4:
        raise duckdb.OutOfMemoryException("SQL engine exhausted its memory allowance")
    previous = con.execute("SELECT current_setting('threads')").fetchone()[0]
    con.execute("SET threads=4")
    try:
        return run_readonly(con, statement)
    finally:
        con.execute(f"SET threads={int(previous)}")


def execute(request):
    started = monotonic()
    if "statements" not in request:
        return register_source(Path(request["path"]), request["kind"], request["name"],
                               request["catalog"], request["registration"], prepare=request.get("prepare", False))
    sources = [ReadonlySource(**(entry | {"path": Path(entry["path"])})) for entry in request["sources"]]
    digests = request["digests"]
    full_csv = request.get("full_csv", False)
    science = request.get("science")
    if science is not None and (not digests or set(digests) != {str(src.path) for src in sources}
                                or len(request["statements"]) != 1 or request["preview"] is None):
        raise ValueError("science requires one locked query and preview")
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
    with open_readonly(sources, digests=digests) as con:
        paired = None
        if request.get("parallel"):
            from agent.data_agent.engine import map_query_cursors

            if (len(request["statements"]) != 2 or request["preview"] is None or not digests
                    or set(digests) != {str(src.path) for src in sources}
                    or science is not None or full_csv or schema is not None):
                raise ValueError("parallel reads require two locked preview queries")
            paired = map_query_cursors(con, request["statements"], _read_cursor)

        for index, statement in enumerate(request["statements"]):
            if paired is not None:
                result = paired[index]
                if isinstance(result, dict) and "memory_limit" in result:
                    try:
                        result = _retry_partitioned_read(con, statement)
                    except duckdb.OutOfMemoryException:
                        results.append(result)
                        continue
                if isinstance(result, dict):
                    results.append(result)
                    continue
            elif science is not None:
                source = run_readonly(con, statement, full_csv=True, science=True)
                result, audit = compute(science, source)
                if not full_csv and result.row_count > MAX_ROWS:
                    raise FullCsvLimit("science output exceeds the default row limit; request full_csv")
                audit["duckdb"] = duckdb.__version__
            else:
                try:
                    result = run_readonly(con, statement, full_csv=full_csv)
                except duckdb.OutOfMemoryException:
                    if not digests or full_csv or schema is not None:
                        raise
                    result = _retry_partitioned_read(con, statement)
            output = {"columns": result.columns, "row_count": result.row_count, "capped": result.capped}
            if science is not None:
                output["science"] = audit
            if full_csv and result.csv is not None:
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
                input_columns = source.columns if science is not None else result.columns
                review = review_join_grain(con, sources, statement, input_columns, digests,
                                           budget_expired=lambda: monotonic() - started >= REVIEW_START_LIMIT_SECONDS,
                                           coverage=bool(request.get("quality_review")))
                if review:
                    if unchecked := review.pop("unchecked_columns", None):
                        output["join_unchecked_columns"] = unchecked
                    if coverage := review.pop("coverage", None):
                        output["join_coverage"] = coverage
                    output["join_grain"] = review
                if request.get("quality_review"):
                    output["data_quality"] = _data_quality(result)
                    # Parse only the bounded statement. A slow source can rule out
                    # another scan for join diagnostics, not change what the SQL means.
                    output["data_quality"].update(_query_review(con, statement, full_csv=full_csv, result=result))
                    if _calendar_drift(result.rows):
                        output["calendar_drift"] = True
                    _sql_hints(con, sources, statement, output, locked_paths=digests, rows=result.rows,
                               budget_expired=lambda: monotonic() - started >= REVIEW_START_LIMIT_SECONDS)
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
