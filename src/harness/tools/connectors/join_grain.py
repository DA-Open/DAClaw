"""Bounded contribution and JOIN checks for simple SUMs over admitted sources."""
from collections import Counter
from dataclasses import dataclass
import json
import re

import duckdb

from .data import ReadonlySource, _literal, _quoted
from .data_preparation import _KEY, _NUMERIC, _UNIT


MAX_SIDE_ROWS = 4_096
MAX_INPUT_BYTES = 4 * 1024 * 1024
MAX_SUMS = 4
MAX_FILTERS = 6
_KEY_TYPES = frozenset({
    "BOOLEAN", "DATE", "VARCHAR", "TINYINT", "SMALLINT", "INTEGER", "BIGINT", "HUGEINT",
    "UTINYINT", "USMALLINT", "UINTEGER", "UBIGINT", "UHUGEINT",
})
_SOURCE_KINDS = {"csv", "tsv", "xlsx", "sqlite", "pgdump"}
_HAS_JOIN = re.compile(r"\bjoin\b", re.IGNORECASE)


@dataclass(frozen=True)
class _Side:
    table: str
    alias: str
    source: ReadonlySource


def _unknown(reason, unchecked=()):
    result = {"status": "unknown", "reason": reason}
    if unchecked:
        result["unchecked_columns"] = unchecked
    return result


def _side(node, catalog):
    if (node.get("type") != "BASE_TABLE" or any(node.get(field) for field in
            ("catalog_name", "schema_name", "sample", "at_clause", "column_name_alias"))):
        return None
    table = node["table_name"].lower()
    source = catalog.get(table)
    return _Side(table, (node.get("alias") or table).lower(), source) if source else None


def _sum_function(node):
    if node.get("class") == "CAST" and not node.get("try_cast"):
        return _sum_function(node["child"])
    if (node.get("class") != "FUNCTION" or node.get("catalog") or node.get("schema")
            or node.get("filter")):
        return None
    children = node["children"]
    if (node["function_name"] == "round" and children
            and all(arg.get("class") == "CONSTANT" for arg in children[1:])):
        return _sum_function(children[0])
    if node["function_name"] == "sum" and len(children) == 1:
        return node
    return None


def _sum_argument(node):
    function = _sum_function(node)
    if not function or function.get("distinct"):
        return None
    argument = function["children"][0]
    if argument.get("class") == "CAST" and not argument.get("try_cast"):
        argument = argument["child"]
    return argument


def _sum_column(node):
    argument = _sum_argument(node)
    return argument if argument and argument.get("class") == "COLUMN_REF" else None


def _arithmetic_sum_is_single_match(field, sides, schemas, observed):
    expr = _sum_argument(field)
    if (not expr or expr.get("class") != "FUNCTION" or not expr.get("is_operator")
            or expr.get("function_name") not in {"+", "-", "*"} or len(expr["children"]) != 2):
        return False
    operands = set()
    for arg in expr["children"]:
        if arg.get("class") == "CAST" and not arg.get("try_cast"):
            arg = arg["child"]
        column = _identifier(arg, sides, schemas)
        if not column:
            return False
        side, name = column
        if any(other["repeated_keys"] for i, other in enumerate(observed) if i != side):
            return False
        operands.add((side, name.lower()))
    return len(operands) == 2


def _plain_projection(node):
    # These expressions cannot hide aggregation. Leave computed projections
    # conservative when their full expression tree wasn't checked.
    if node.get("class") == "CAST":
        return _plain_projection(node["child"])
    return node.get("class") in {"CONSTANT", "COLUMN_REF"}


def _contains_sum(node):
    """Look only inside the outer projection, never a separate subquery."""
    if isinstance(node, list):
        return any(_contains_sum(child) for child in node)
    if not isinstance(node, dict) or node.get("class") == "SUBQUERY":
        return False
    if node.get("class") in {"FUNCTION", "WINDOW"} and node.get("function_name") == "sum":
        return not node.get("distinct")
    return any(_contains_sum(child) for child in node.values())


def _joined_input(node):
    """Follow the actual FROM input, ignoring unused CTEs and scalar subqueries."""
    pending = [(node, {})]
    seen = set()
    while pending:
        node, ctes = pending.pop()
        if id(node) in seen:
            continue  # Shared or recursive CTE.
        seen.add(id(node))
        if entries := node["cte_map"]["map"]:
            ctes = ctes | {entry["key"].lower(): entry["value"]["query"]["node"] for entry in entries}
        if node["type"] in {"SET_OPERATION_NODE", "RECURSIVE_CTE_NODE"}:
            pending.extend((node[side], ctes) for side in ("left", "right"))
            continue
        if node["type"] != "SELECT_NODE":
            continue
        source = node["from_table"]
        # A presence filter preserves any fanout already on its left.
        while source["type"] == "JOIN" and source.get("join_type") in {"SEMI", "ANTI"}:
            source = source["left"]
        if source["type"] == "JOIN":
            return True
        if source["type"] == "SUBQUERY":
            pending.append((source["subquery"]["node"], ctes))
        elif source["type"] == "BASE_TABLE" and not source.get("schema_name"):
            if child := ctes.get(source["table_name"].lower()):
                pending.append((child, ctes))
    return False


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
    condition = join["condition"]
    if using:
        if len(using) > 4 or any(k.lower() not in schema for k in using for schema in schemas):
            return None
        return using, using
    if not condition:
        return None
    parts = condition["children"] if condition["type"] == "CONJUNCTION_AND" else [condition]
    if not 1 <= len(parts) <= 4:
        return None
    keys = ([], [])
    for part in parts:
        if part["type"] != "COMPARE_EQUAL":
            return None
        a = _identifier(part["left"], sides, schemas, qualified=True)
        b = _identifier(part["right"], sides, schemas, qualified=True)
        if not a or not b or a[0] == b[0]:
            return None
        for side, column in (a, b):
            keys[side].append(column)
    return keys


def _common_keys(joins, sides, schemas):
    """Each inner join must extend the very same tuple of equality keys."""
    keys = []
    for index, join in enumerate(joins, 1):
        for anchor in range(index):
            pair = _join_keys(join, [sides[anchor], sides[index]], [schemas[anchor], schemas[index]])
            if pair is None:
                continue
            if not keys:
                keys.append(pair[0])
            if list(map(str.lower, pair[0])) != list(map(str.lower, keys[anchor])):
                return None
            keys.append(pair[1])
            break
        else:
            return None
    return keys


def _group_key(names):
    columns = [_quoted(name) for name in names]
    if len(columns) == 1:
        return columns[0]
    # DuckDB compares NULL fields inside structs as equal. SQL '=' on each
    # component instead requires every component to be present.
    present = " AND ".join(f"{col} IS NOT NULL" for col in columns)
    return f"CASE WHEN {present} THEN row({', '.join(columns)}) END"


def _filters(where, sides, schemas):
    parts = where["children"] if where and where["type"] == "CONJUNCTION_AND" else [where] if where else []
    filters = [[] for _ in sides]
    if len(parts) > MAX_FILTERS:
        return None
    for part in parts:
        # Both supported predicates reject NULL-extended rows on the
        # non-preserved side of an outer join. IS NULL would not.
        if part["type"] == "OPERATOR_IS_NOT_NULL":
            child, = part["children"]
            column = _identifier(child, sides, schemas)
            if column is None:
                return None
            index, name = column
            filters[index].append((name, "IS NOT NULL"))
            continue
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
        scalar = value["value"]
        if type(scalar) not in (str, int, bool) or (isinstance(scalar, str) and "\x00" in scalar):
            return None
        literal = _literal(scalar) if isinstance(scalar, str) else str(scalar)
        filters[index].append((name, f"= {literal}"))
    return filters


def _present_key(key, kind):
    column = _quoted(key)
    if kind == "VARCHAR":
        return rf"CASE WHEN NOT regexp_full_match({column}, '[\s\p{{Z}}]*') THEN {column} END"
    return column


def _counted_ids(fields, sides, schemas):
    """An explicit distinct count proposes an identity, never a definition."""
    candidates = []
    for field in fields:
        if (field.get("class") != "FUNCTION" or field.get("function_name") != "count"
                or field.get("catalog") or field.get("schema") or not field.get("distinct")
                or field.get("filter") or len(field["children"]) != 1):
            continue
        column = _identifier(field["children"][0], sides, schemas)
        if column and column not in candidates:
            index, name = column
            if schemas[index][name.lower()] in _KEY_TYPES:
                candidates.append(column)
    return candidates[:MAX_SUMS]


def _contributions(con, table, schema, where, key, value):
    # Compare complete typed rows, not just price or the proposed identifier.
    # No source values or alternative totals leave the diagnostic query.
    identity = _present_key(key, schema[key])
    fields = ", ".join(map(_quoted, schema))
    counts = con.execute(f"""
        WITH inspected AS MATERIALIZED (
            SELECT * FROM main.{_quoted(table)} LIMIT {MAX_SIDE_ROWS + 1}
        ), contributions AS MATERIALIZED (
            SELECT {identity} AS k, {value} AS v, row({fields}) AS original
            FROM inspected WHERE {where}
        ), by_key AS (
            SELECT k, count(*) AS copies, count(distinct v) AS variants
            FROM contributions WHERE k IS NOT NULL GROUP BY k
        ), shared AS (
            SELECT v FROM contributions WHERE v IS NOT NULL
            GROUP BY v HAVING count(distinct k)>1
        )
        SELECT (SELECT count(*) FROM inspected), count(*), count(*)-count(k), count(*)-count(v),
               count(v)-count(distinct original) FILTER (WHERE v IS NOT NULL),
               (SELECT count(*) FROM by_key), (SELECT count(*) FROM by_key WHERE copies>1),
               (SELECT count(*) FROM by_key WHERE variants>1), (SELECT count(*) FROM shared)
        FROM contributions
    """).fetchone()
    if counts[0] > MAX_SIDE_ROWS:
        return None
    return dict(zip(("rows", "missing_keys", "missing_values", "duplicate_rows", "keys",
                     "repeated_keys", "conflicting_keys", "shared_values"), counts[1:], strict=True))


def review_identity(con, sources, node, outputs, locked_paths, budget_expired):
    """Report candidate units only for the same scalar SUM population."""
    if (node["type"] != "SELECT_NODE" or node["cte_map"]["map"] or node["from_table"]["type"] != "BASE_TABLE"
            or node["group_expressions"] or node["group_sets"] or node["aggregate_handling"] != "STANDARD_HANDLING"
            or node.get("sample") or node.get("having") or node.get("qualify")
            or any(m["type"] != "ORDER_MODIFIER" for m in node["modifiers"])
            or len(node["select_list"]) != len(outputs) or len(set(outputs)) != len(outputs)
            or not any(_sum_function(field) for field in node["select_list"])):
        return []
    catalog = {view.lower(): source for source in sources
               for view in (source.tables or {source.primary: source.primary}).values()}
    side = _side(node["from_table"], catalog)
    if (not side or str(side.source.path) not in locked_paths or side.source.kind not in _SOURCE_KINDS
            or budget_expired() or side.source.path.stat().st_size > MAX_INPUT_BYTES):
        return []
    schema = {name: kind for name, kind, *_ in con.execute(f"DESCRIBE {_quoted(side.table)}").fetchall()}
    if len(schema) > 16 or any(len(name) > 96 or not name.isprintable() for name in schema):
        return []
    schemas = [{name.lower(): kind for name, kind in schema.items()}]
    explicit = {name.lower() for _, name in _counted_ids(node["select_list"], [side], schemas)}
    keys = [name for name, kind in schema.items() if kind in _KEY_TYPES and
            (name.lower() in explicit or (_KEY.search(name) and not _UNIT.search(name)))]
    keys.sort(key=lambda name: name.lower() not in explicit)
    filters = _filters(node.get("where_clause"), [side], schemas)
    if not keys or filters is None:
        return []
    where = " AND ".join(f"{_quoted(name)} {predicate}" for name, predicate in filters[0]) or "true"
    reviewed = []
    profiles = {}
    for output, field in zip(outputs, node["select_list"]):
        function = _sum_function(field)
        if not function:
            continue
        arg = function["children"][0]
        cast = arg.get("cast_type")
        if cast and not arg.get("try_cast"):
            arg = arg["child"]
        col = _identifier(arg, [side], schemas)
        if not col:
            continue
        value = _quoted(col[1])
        if cast:
            kind = cast["id"]
            if kind == "DECIMAL":
                info = cast["type_info"]
                kind = f"DECIMAL({int(info['width'])},{int(info['scale'])})"
            if not _NUMERIC.fullmatch(kind):
                continue
            value = f"CAST({value} AS {kind})"
        elif not _NUMERIC.fullmatch(schemas[0][col[1].lower()]):
            continue
        for key in keys:
            if key.lower() == col[1].lower():
                continue
            if len(reviewed) >= MAX_SUMS or budget_expired():
                return reviewed
            if (key, value) not in profiles:
                profiles[key, value] = _contributions(con, side.table, schema, where, key, value)
            stats = profiles[key, value]
            if stats is None:
                return []
            distinct = function["distinct"]
            status = "observed"
            if stats["repeated_keys"] or stats["missing_keys"] or stats["missing_values"]:
                status = "candidate"
            if (distinct and stats["shared_values"]) or (not distinct and stats["duplicate_rows"]):
                status = "ambiguous"
            reviewed.append({"table": side.table, "column": col[1], "output_columns": [output],
                             "key": key, "distinct_sum": distinct, "status": status, **stats})
    return reviewed


def _profile(con, sides, keys, sums, filters, *, coverage, schemas, join_type, identities):
    prefixes = ("l", "r", "t", "u")[:len(sides)]

    def intersect(names):
        first, *rest = names
        return f"{first}_counts {first}" + "".join(f" JOIN {p}_counts {p} USING(k)" for p in rest)

    ctes = []
    for index, table in enumerate(sides):
        prefix = prefixes[index]
        columns = [f"{_group_key(keys[index])} AS k"]
        columns.extend(f"{_quoted(col)} AS m{slot}" for slot, col in enumerate(sums[index]))
        columns.extend(f"{_quoted(col)} AS f{slot}" for slot, (col, _) in enumerate(filters[index]))
        counts = "".join(f", count(m{slot}) AS m{slot}" for slot in range(len(sums[index])))
        for slot, (side, name) in enumerate(identities):
            if side == index:
                columns.append(f"{_present_key(name, schemas[index][name.lower()])} AS id{slot}")
                counts += (f", count(distinct id{slot}) AS choices{slot}, count(id{slot}) AS known{slot}, "
                           f"min(id{slot}) AS proposed{slot}")
        # A connected view may itself be named l_sample, l_selected or l_counts.
        # Resolve it in the connection's schema, outside the diagnostic CTEs.
        ctes.append(f"{prefix}_sample AS MATERIALIZED ("
                    f"SELECT {', '.join(columns)} FROM main.{_quoted(table.table)} LIMIT {MAX_SIDE_ROWS + 1})")
        conditions = "".join(f" AND f{slot} {predicate}" for slot, (_, predicate) in enumerate(filters[index]))
        ctes.append(f"{prefix}_selected AS (SELECT * FROM {prefix}_sample WHERE true{conditions})")
        ctes.append(f"{prefix}_counts AS (SELECT k, count(*) AS n{counts} FROM {prefix}_selected "
                    "WHERE k IS NOT NULL GROUP BY k)")

    measures = []
    for index, columns in enumerate(sums):
        own = prefixes[index]
        others = [p for p in prefixes if p != own]
        # Per-key counts multiply across independent inner joins. Join only
        # grouped keys so the check never materializes an expanded relation.
        factor = " * ".join(f"{p}.n" for p in others)
        opposite = (f"{others[0]}_counts" if len(others) == 1 else
                    f"(SELECT k, {factor} AS n FROM {intersect(others)})")
        for slot, column in enumerate(columns):
            condition = f"{own}.m{slot} > 0 AND {factor} > 1"
            measures.extend((f"count(*) FILTER (WHERE {condition})", f"max({factor}) FILTER (WHERE {condition})"))
            if coverage:
                # Match each source row to one key count, never to expanded
                # detail rows. A supported filter on the other side rejects
                # the NULL-extended rows of an otherwise preserving join.
                preserved = len(sides) == 2 and join_type == ("LEFT", "RIGHT")[index] and not filters[1 - index]
                keep = "true" if preserved else "b.n IS NOT NULL"
                value = f"a.m{slot}"
                zero = (f"count(*) FILTER (WHERE {keep} AND {value}=0)"
                        if _NUMERIC.fullmatch(schemas[index][column.lower()]) else "NULL")
                measures.append(f"""(SELECT struct_pack(
                    kept_rows := count(*) FILTER (WHERE {keep}),
                    null_rows := count(*) FILTER (WHERE {keep} AND {value} IS NULL),
                    zero_rows := {zero},
                    dropped_nonnull := count({value}) FILTER (WHERE NOT ({keep})),
                    extra_terms := coalesce(sum(b.n-1) FILTER (WHERE {value} IS NOT NULL), 0))
                    FROM {own}_selected a LEFT JOIN {opposite} b ON a.k=b.k)""")
    projections = [f"(SELECT count(*) FROM {p}_sample)" for p in prefixes] + measures
    if coverage:
        # The grouped inner join has one row per matched key. Count source rows
        # before expansion, separating SQL matches on whitespace from usable keys.
        whitespace = r"'[\s\p{Z}]*'"
        strings = ["k" if len(keys[0]) == 1 else f"k[{pos}]"
                   for pos, key in enumerate(keys[0], 1) if schemas[0][key.lower()] == "VARCHAR"]

        def blank_test(prefix):
            tests = [f"regexp_full_match({prefix}{col}, {whitespace})" for col in strings]
            return "(" + " OR ".join(tests) + ")" if tests else "false"

        blank, matched_blank = blank_test(""), blank_test("l.")
        if len(sides) == 2:
            projections.extend(["count(*) FILTER (WHERE l.n > 1 AND r.n > 1)",
                                "coalesce(sum(l.n * r.n) FILTER (WHERE l.n > 1 AND r.n > 1), 0)"])
        for own in prefixes:
            projections.extend((f"(SELECT count(*) FROM {own}_selected)",
                                f"(SELECT count(*) FROM {own}_selected WHERE k IS NULL)",
                                f"(SELECT count(*) FROM {own}_selected WHERE {blank})",
                                f"(SELECT count(*) FROM {own}_counts WHERE n > 1)",
                                f"coalesce(sum({own}.n), 0)",
                                f"coalesce(sum({own}.n) FILTER (WHERE {matched_blank}), 0)"))
        repeated = " + ".join(f"({p}.n>1)::INT" for p in prefixes)
        projections.append(f"count(*) FILTER (WHERE {repeated}>=2 AND NOT {matched_blank})")
        for slot, (index, _) in enumerate(identities):
            side = prefixes[index]
            usable = f"NOT {matched_blank}"
            present = f"{side}.known{slot}={side}.n"
            resolved = f"{usable} AND {present} AND {side}.choices{slot}=1"
            projections.append(f"""struct_pack(
                matched_keys := count(*) FILTER (WHERE {usable}),
                missing_keys := count(*) FILTER (WHERE {usable} AND NOT ({present})),
                conflicting_keys := count(*) FILTER (WHERE {usable} AND {side}.choices{slot}>1),
                extra_matched_keys := count(*) FILTER (WHERE {resolved}) -
                    count(distinct {side}.proposed{slot}) FILTER (WHERE {resolved}))""")
    row = con.execute(f"WITH {', '.join(ctes)} SELECT {', '.join(projections)}"
                      + (f" FROM {intersect(prefixes)}" if measures or coverage else "")).fetchone()
    if any(count > MAX_SIDE_ROWS for count in row[:len(sides)]):
        return _unknown("row_budget")
    findings, metrics = [], []
    counts = iter(row[len(sides):])
    for index, columns in enumerate(sums):
        for column, outputs in columns.items():
            count, largest = next(counts), next(counts)
            if coverage:
                metrics.append({"table": sides[index].table, "column": column,
                                "output_columns": outputs, **next(counts)})
            if count:
                others = " × ".join(side.table for i, side in enumerate(sides) if i != index)
                findings.append({"table": sides[index].table, "column": column, "other_table": others,
                                 "output_columns": outputs, "matched_keys": count, "max_matches": largest})
    review = {"status": "suspected", "findings": findings} if findings else {"status": "no_repeat_observed"}
    if coverage:
        shared_repeats, pairs = (next(counts), next(counts)) if len(sides) == 2 else (0, 0)
        observed = []
        for side, key in zip(sides, keys):
            total, null, blank, repeated, matched, blank_matches = (next(counts) for _ in range(6))
            observed.append({"table": side.table, "key": key[0] if len(key) == 1 else "(" + ", ".join(map(_quoted, key)) + ")",
                             "rows": total, "null_key_rows": null,
                             "blank_key_rows": blank, "missing_key_rows": null + blank,
                             "repeated_keys": repeated, "unmatched_rows": total - matched,
                             "matched_blank_rows": blank_matches, "matched_nonblank_rows": matched - blank_matches})
        review["coverage"] = {"scope": "filtered_inputs", "sides": observed}
        if shared_repeats:
            review["coverage"]["many_to_many"] = {"keys": shared_repeats, "pairs": pairs}
        review["coverage"]["many_to_many_nonblank_keys"] = next(counts)
        if identities:
            review["coverage"]["identity_mappings"] = [
                {"table": sides[i].table, "column": name, **next(counts)} for i, name in identities]
        if metrics:
            review["coverage"]["sum_inputs"] = metrics
    return review


def review_join_grain(con, sources, statement, output_columns, locked_paths, *, budget_expired, coverage=False):
    """Inspect the executed statement only; diagnostics never replace its rows."""
    if not _HAS_JOIN.search(statement):
        return None
    unchecked = []
    try:
        # Parse only the already validated statement as a string constant.
        # As in _filters, avoid a cold Python parameter bind in the SQL worker.
        tree = json.loads(con.execute(f"SELECT json_serialize_sql({_literal(statement)})").fetchone()[0])
        if tree["error"]:
            return _unknown("parser")
        sql, = tree["statements"]
        node = sql["node"]
        if node["type"] != "SELECT_NODE":
            return _unknown("query_shape")
        join = node["from_table"]
        if not _joined_input(node):
            return None
        fields = node["select_list"]
        if len(fields) != len(output_columns):
            return _unknown("output_shape")
        counts = Counter(output_columns)
        projections = [(name, field, _sum_column(field)) for name, field in zip(output_columns, fields)]
        selected = [(name, col) for name, _, col in projections if col is not None]
        # A checked SUM on another column does not cover a calculated sum.
        derived = [name for name, field, col in projections
                   if col is None and counts[name] == 1 and _contains_sum(field)]
        mapped = [name for name, _ in selected if counts[name] == 1] + derived
        # For opaque inputs the SQL shape can justify a warning, never a
        # diagnosis. Require every possible source to be version bound.
        if sources and all(str(source.path) in locked_paths for source in sources):
            unchecked = mapped
        if (join.get("join_type") not in {"INNER", "LEFT", "RIGHT"} or join.get("ref_type") != "REGULAR"
                or node["cte_map"]["map"] or node.get("sample") or join.get("sample") or join.get("alias")
                or node.get("having") or node.get("qualify") or any(
                    modifier["type"] != "ORDER_MODIFIER" for modifier in node["modifiers"])):
            return _unknown("query_shape", unchecked)

        catalog = {str(view).lower(): source for source in sources
                   for view in (source.tables or {source.primary: source.primary}).values()}
        joins = [join]
        while joins[0]["left"]["type"] == "JOIN":
            child = joins[0]["left"]
            if (not coverage or len(joins) >= 3 or join["join_type"] != "INNER"
                    or child["join_type"] != "INNER" or child["ref_type"] != "REGULAR"
                    or child.get("sample") or child.get("alias")):
                return _unknown("source_shape", unchecked)
            joins.insert(0, child)
        sides = [_side(joins[0]["left"], catalog)] + [_side(edge["right"], catalog) for edge in joins]
        if not all(sides) or len({side.alias for side in sides}) != len(sides):
            return _unknown("source_shape", unchecked)
        if any(str(side.source.path) not in locked_paths for side in sides):
            return _unknown("source_version")
        unchecked = mapped
        if (not selected and not coverage) or len(selected) > MAX_SUMS:
            return _unknown("aggregate_shape", unchecked)
        # Static projection mapping needs no source reads. Never start a
        # schema lookup or fanout probe once the original deadline has passed.
        if budget_expired():
            return _unknown("time_budget", unchecked)
        if (any(side.source.kind not in _SOURCE_KINDS for side in sides)
                or sum(side.source.path.stat().st_size for side in sides) > MAX_INPUT_BYTES):
            return _unknown("source_budget", unchecked)
        schemas = [{name.lower(): str(kind) for name, kind, *_ in
                    con.execute(f"DESCRIBE SELECT * FROM {_quoted(side.table)}").fetchall()} for side in sides]
        keys = _common_keys(joins, sides, schemas)
        if keys is None:
            return _unknown("join_condition", unchecked)
        for columns in zip(*keys):
            kind = schemas[0][columns[0].lower()]
            if kind not in _KEY_TYPES or any(schema[col.lower()] != kind for schema, col in zip(schemas, columns)):
                return _unknown("key_type", unchecked)
        filters = _filters(node["where_clause"], sides, schemas)
        if filters is None:
            return _unknown("filters", unchecked)
        sums = [{} for _ in sides]
        for output, node in selected:
            measure = _identifier(node, sides, schemas)
            if measure is None:
                return _unknown("aggregate_columns", unchecked)
            index, column = measure
            if counts[output] != 1:
                return _unknown("output_shape", unchecked)
            sums[index].setdefault(column, []).append(output)
        if budget_expired():
            return _unknown("time_budget", unchecked)
        identities = []
        if coverage:
            for i, name in _counted_ids(fields, sides, schemas):
                if name.lower() not in map(str.lower, keys[i]) and any(group for j, group in enumerate(sums) if i != j):
                    identities.append((i, name))
        findings = _profile(con, sides, keys, sums, filters, coverage=coverage, schemas=schemas,
                            join_type=join["join_type"], identities=identities)
        if findings["status"] == "unknown":
            return _unknown(findings["reason"], unchecked)
        proven = set()
        if derived and coverage and len(mapped) <= MAX_SUMS:
            observed = findings["coverage"]["sides"]
            proven = {name for name, field, _ in projections if name in derived
                      and _arithmetic_sum_is_single_match(field, sides, schemas, observed)}
            derived = [name for name in derived if name not in proven]
        incomplete = any(col is None and name not in proven and not _plain_projection(field)
                         for name, field, col in projections)
        if findings["status"] == "no_repeat_observed" and (incomplete or not (selected or proven)):
            findings.update(_unknown("aggregate_shape", derived))
        elif derived:
            findings["unchecked_columns"] = derived
        return findings
    except (duckdb.Error, OSError, ValueError, KeyError, TypeError, RecursionError, MemoryError):
        return _unknown("diagnostic_unavailable", unchecked)
