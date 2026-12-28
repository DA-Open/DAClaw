"""Bounded JOIN fanout witnesses for simple SUMs over admitted data sources."""
from dataclasses import dataclass
import json
import re

import duckdb

from .data import ReadonlySource, _quoted


MAX_SIDE_ROWS = 4_096
MAX_INPUT_BYTES = 4 * 1024 * 1024
MAX_SUMS = 4
MAX_FILTERS = 6
_KEY_TYPES = frozenset({
    "BOOLEAN", "DATE", "VARCHAR", "TINYINT", "SMALLINT", "INTEGER", "BIGINT", "HUGEINT",
    "UTINYINT", "USMALLINT", "UINTEGER", "UBIGINT", "UHUGEINT",
})
_SOURCE_KINDS = {"csv", "tsv", "xlsx"}
_HAS_JOIN = re.compile(r"\bjoin\b", re.IGNORECASE)


@dataclass(frozen=True)
class _Side:
    table: str
    alias: str
    source: ReadonlySource


def _unknown(reason):
    return {"status": "unknown", "reason": reason}


def _side(node, catalog):
    if (node.get("type") != "BASE_TABLE" or any(node.get(field) for field in
            ("catalog_name", "schema_name", "sample", "at_clause", "column_name_alias"))):
        return None
    table = node["table_name"].lower()
    source = catalog.get(table)
    return _Side(table, (node.get("alias") or table).lower(), source) if source else None


def _sum_column(node):
    if node.get("class") == "CAST" and not node.get("try_cast"):
        return _sum_column(node["child"])
    if (node.get("class") != "FUNCTION" or node.get("catalog") or node.get("schema")
            or node.get("filter") or node.get("distinct")):
        return None
    children = node["children"]
    if node["function_name"] == "round" and children:
        return _sum_column(children[0])
    if node["function_name"] != "sum" or len(children) != 1:
        return None
    argument = children[0]
    if argument.get("class") == "CAST" and not argument.get("try_cast"):
        argument = argument["child"]
    return argument if argument.get("class") == "COLUMN_REF" else None


def _plain_projection(node):
    # These expressions cannot hide aggregation. Leave computed projections
    # conservative when their full expression tree wasn't checked.
    if node.get("class") == "CAST":
        return _plain_projection(node["child"])
    return node.get("class") in {"CONSTANT", "COLUMN_REF"}


def _identifier(node, sides, schemas, *, qualified=False):
    if not node or node.get("class") != "COLUMN_REF":
        return None
    names = node["column_names"]
    if len(names) == 2:
        alias, column = names
        eligible = [index for index, side in enumerate(sides) if side.alias == alias.lower()]
    elif len(names) == 1 and not qualified:
        column, = names
        eligible = range(len(sides))
    else:
        return None
    found = [(index, column) for index in eligible if column.lower() in schemas[index]]
    return found[0] if len(found) == 1 else None


def _join_keys(join, sides, schemas):
    using = join["using_columns"]
    if len(using) == 1 and all(using[0].lower() in schema for schema in schemas):
        return using[0], using[0]
    condition = join["condition"]
    if not condition or condition["type"] != "COMPARE_EQUAL":
        return None
    a = _identifier(condition["left"], sides, schemas, qualified=True)
    b = _identifier(condition["right"], sides, schemas, qualified=True)
    if a and b and a[0] != b[0]:
        return (a[1], b[1]) if a[0] == 0 else (b[1], a[1])
    return None


def _filters(where, sides, schemas):
    parts = where["children"] if where and where["type"] == "CONJUNCTION_AND" else [where] if where else []
    filters = [[], []]
    if len(parts) > MAX_FILTERS:
        return None
    for part in parts:
        if part["type"] != "COMPARE_EQUAL":
            return None
        a, b = part["left"], part["right"]
        column = _identifier(a, sides, schemas)
        if column is None:
            a, b = b, a
            column = _identifier(a, sides, schemas)
        value = b.get("value")
        if (column is None or b.get("class") != "CONSTANT" or value["is_null"]
                or value["type"]["id"] not in {"VARCHAR", "INTEGER", "BIGINT", "BOOLEAN"}):
            return None
        index, name = column
        # A right-side WHERE predicate can remove unmatched LEFT JOIN rows;
        # an equality against a nonnull literal still preserves these matches.
        filters[index].append((name, value["value"]))
    return filters


def _profile(con, sides, keys, sums, filters, *, coverage=False):
    ctes, params = [], []
    for index, table in enumerate(sides):
        prefix = ("l", "r")[index]
        columns = [f"{_quoted(keys[index])} AS k"]
        columns.extend(f"{_quoted(col)} AS m{slot}" for slot, col in enumerate(sums[index]))
        columns.extend(f"{_quoted(col)} AS f{slot}" for slot, (col, _) in enumerate(filters[index]))
        ctes.append(f"{prefix}_sample AS MATERIALIZED ("
                    f"SELECT {', '.join(columns)} FROM {_quoted(table.table)} LIMIT {MAX_SIDE_ROWS + 1})")
        counts = "".join(f", count(m{slot}) AS m{slot}" for slot in range(len(sums[index])))
        conditions = "".join(f" AND f{slot} = ?" for slot in range(len(filters[index])))
        params.extend(value for _, value in filters[index])
        ctes.append(f"{prefix}_selected AS (SELECT * FROM {prefix}_sample WHERE true{conditions})")
        ctes.append(f"{prefix}_counts AS (SELECT k, count(*) AS n{counts} FROM {prefix}_selected "
                    "WHERE k IS NOT NULL GROUP BY k)")

    measures = []
    for index, columns in enumerate(sums):
        own, other = ("l", "r") if index == 0 else ("r", "l")
        for slot in range(len(columns)):
            condition = f"{own}.m{slot} > 0 AND {other}.n > 1"
            measures.extend((f"count(*) FILTER (WHERE {condition})", f"max({other}.n) FILTER (WHERE {condition})"))
    projections = ["(SELECT count(*) FROM l_sample)", "(SELECT count(*) FROM r_sample)", *measures]
    if coverage:
        projections.extend(["count(*) FILTER (WHERE l.n > 1 AND r.n > 1)",
                            "coalesce(sum(l.n * r.n) FILTER (WHERE l.n > 1 AND r.n > 1), 0)"])
        for own, other in (("l", "r"), ("r", "l")):
            projections.extend((f"(SELECT count(*) FROM {own}_selected)",
                                f"(SELECT count(*) FROM {own}_selected WHERE k IS NULL)",
                                f"(SELECT count(*) FROM {own}_selected WHERE trim(CAST(k AS VARCHAR)) = '')",
                                f"(SELECT count(*) FROM {own}_counts WHERE n > 1)",
                                f"(SELECT coalesce(sum(a.n), 0) FROM {own}_counts a LEFT JOIN {other}_counts b "
                                "ON a.k=b.k WHERE b.k IS NULL)"))
    row = con.execute(f"WITH {', '.join(ctes)} SELECT {', '.join(projections)}"
                      + (" FROM l_counts l JOIN r_counts r ON l.k = r.k" if measures or coverage else ""), params).fetchone()
    if any(count > MAX_SIDE_ROWS for count in row[:2]):
        return _unknown("row_budget")
    findings = []
    counts = iter(row[2:])
    for index, columns in enumerate(sums):
        for column, outputs in columns.items():
            count, largest = next(counts), next(counts)
            if count:
                findings.append({"table": sides[index].table, "column": column, "other_table": sides[1 - index].table,
                                 "output_columns": outputs, "matched_keys": count, "max_matches": largest})
    review = {"status": "suspected", "findings": findings} if findings else {"status": "no_repeat_observed"}
    if coverage:
        shared_repeats, pairs = next(counts), next(counts)
        observed = []
        for side, key in zip(sides, keys):
            total, null, blank, repeated, unmatched = (next(counts) for _ in range(5))
            observed.append({"table": side.table, "key": key, "rows": total, "null_key_rows": null,
                             "blank_key_rows": blank, "missing_key_rows": null + blank,
                             "repeated_keys": repeated, "unmatched_rows": unmatched + null})
        review["coverage"] = {"scope": "filtered_inputs", "sides": observed}
        if shared_repeats:
            review["coverage"]["many_to_many"] = {"keys": shared_repeats, "pairs": pairs}
    return review


def review_join_grain(con, sources, statement, output_columns, locked_paths, *, budget_expired=False, coverage=False):
    """Inspect the executed statement only; diagnostics never replace its rows."""
    if not _HAS_JOIN.search(statement):
        return None
    if budget_expired:
        return _unknown("time_budget")
    try:
        tree = json.loads(con.execute("SELECT json_serialize_sql(?)", [statement]).fetchone()[0])
        if tree["error"]:
            return _unknown("parser")
        sql, = tree["statements"]
        node = sql["node"]
        if node["type"] != "SELECT_NODE":
            return _unknown("query_shape")
        join = node["from_table"]
        if join["type"] not in {"JOIN", "SUBQUERY"}:
            return None
        if join.get("join_type") in {"SEMI", "ANTI"}:
            return None
        if (join.get("join_type") not in {"INNER", "LEFT", "RIGHT"} or join.get("ref_type") != "REGULAR"
                or node["cte_map"]["map"] or node.get("sample") or join.get("sample") or join.get("alias")
                or node.get("having") or node.get("qualify") or any(
                    modifier["type"] != "ORDER_MODIFIER" for modifier in node["modifiers"])):
            return _unknown("query_shape")
        fields = node["select_list"]
        if len(fields) != len(output_columns):
            return _unknown("output_shape")
        selected = [(output, col) for output, field in zip(output_columns, fields)
                    if (col := _sum_column(field)) is not None]
        if (not selected and not coverage) or len(selected) > MAX_SUMS:
            return _unknown("aggregate_shape")
        incomplete = any(_sum_column(field) is None and not _plain_projection(field) for field in fields)

        catalog = {str(view).lower(): source for source in sources
                   for view in (source.tables or {source.primary: source.primary}).values()}
        sides = [_side(join[name], catalog) for name in ("left", "right")]
        if not all(sides) or sides[0].alias == sides[1].alias:
            return _unknown("source_shape")
        if any(str(side.source.path) not in locked_paths for side in sides):
            return _unknown("source_version")
        if (any(side.source.kind not in _SOURCE_KINDS for side in sides)
                or sum(side.source.path.stat().st_size for side in sides) > MAX_INPUT_BYTES):
            return _unknown("source_budget")
        schemas = [{name.lower(): str(kind) for name, kind, *_ in
                    con.execute(f"DESCRIBE SELECT * FROM {_quoted(side.table)}").fetchall()} for side in sides]
        keys = _join_keys(join, sides, schemas)
        if keys is None:
            return _unknown("join_condition")
        left_type, right_type = (schema[key.lower()] for schema, key in zip(schemas, keys))
        if left_type != right_type or left_type not in _KEY_TYPES:
            return _unknown("key_type")
        filters = _filters(node["where_clause"], sides, schemas)
        if filters is None:
            return _unknown("filters")
        sums = [{}, {}]
        for output, node in selected:
            measure = _identifier(node, sides, schemas)
            if measure is None:
                return _unknown("aggregate_columns")
            index, column = measure
            if output_columns.count(output) != 1:
                return _unknown("output_shape")
            sums[index].setdefault(column, []).append(output)
        findings = _profile(con, sides, keys, sums, filters, coverage=coverage)
        if findings["status"] == "no_repeat_observed" and (incomplete or not selected):
            return _unknown("aggregate_shape") | ({"coverage": findings["coverage"]} if "coverage" in findings else {})
        return findings
    except (duckdb.Error, OSError, ValueError, KeyError, TypeError, RecursionError, MemoryError):
        return _unknown("diagnostic_unavailable")
