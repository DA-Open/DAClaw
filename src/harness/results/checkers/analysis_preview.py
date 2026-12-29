"""Bounded, exact period disclosures for the rows of a visible query preview."""
from __future__ import annotations

import csv
import io
import json
import re
from itertools import islice

PREVIEW_WIDTH = 40
MAX_PERIOD = 128
MAX_NOTICE = 1024
PERIOD_PREFIX = "Complete period by row0 (JSON): "


_TOTAL = re.compile(r"\s*select\s+(.+?)\s+from\s+([a-z_]\w{0,47})\s*;?\s*", re.I | re.S | re.ASCII)

def _aggregate_field(field: dict) -> bool:
    """Admit column expressions, including casts and row-level CASE, never a subquery."""
    if (field.get("class") != "FUNCTION" or field.get("filter") or field.get("schema")
            or field.get("order_bys", {}).get("orders") or field.get("export_state")):
        return False
    name = field.get("function_name")
    args = field.get("children", [])
    if name == "count_star":
        return not args
    if name not in {"count", "sum", "avg", "min", "max"} or len(args) != 1:
        return False
    nodes = list(args)
    column = False
    while nodes:
        child = nodes.pop()
        if isinstance(child, list):
            nodes.extend(child)
        elif isinstance(child, dict):
            kind = child.get("class")
            if kind == "OPERATOR":
                if child.get("type") not in {"OPERATOR_IS_NULL", "OPERATOR_IS_NOT_NULL"}:
                    return False
            elif kind and kind not in {"COLUMN_REF", "CAST", "CASE", "COMPARISON", "CONJUNCTION", "CONSTANT"}:
                return False
            column |= kind == "COLUMN_REF"
            nodes.extend(child.values())
    return column


def _select_node(sql: str) -> dict:
    import duckdb

    try:
        # Parse only. The bound parameter is never executed by this connection.
        with duckdb.connect(":memory:", config={"threads": 1, "enable_external_access": False}) as con:
            raw, = con.execute("SELECT json_serialize_sql(?, skip_null:=true, skip_empty:=true)", [sql]).fetchone()
        statement, = json.loads(raw)["statements"]
        return statement["node"]
    except (duckdb.Error, KeyError, ValueError, TypeError, RecursionError):
        return {}


def unscoped_measure(sql: str) -> bool:
    """Ask once before spending the last query on explicit numbers without a scope."""
    node = _select_node(sql)
    if node.get("type") != "SELECT_NODE":
        return False
    fields = node.get("select_list", [])
    if any(f["class"] == "STAR" or (f.get("alias") or (f.get("column_names") or [""])[-1]) == "period"
           for f in fields):
        return False
    return any(f.get("function_name") in {"sum", "count", "count_star", "avg", "round"} for f in fields)


def scoped_total(sql: str) -> str:
    """Append a real scope column only for a complete, unfiltered base-table aggregate.

    Match the entire restricted grammar, including every expression. A one-row
    preview is never proof of scope. Existing column positions stay unchanged.
    """
    match = _TOTAL.fullmatch(sql) if len(sql) <= 4096 else None
    if not match or "--" in sql or "/*" in sql or ";" in match[1]:
        return sql
    try:
        node = _select_node(sql)
        table = node["from_table"]
        if (node["type"] != "SELECT_NODE" or table["type"] != "BASE_TABLE"
                or table["table_name"] != match[2] or table.get("alias")
                or node.get("aggregate_handling") != "STANDARD_HANDLING"
                or set(node) - {"type", "select_list", "from_table", "aggregate_handling"}):
            return sql
        fields = node["select_list"]
        names = {field.get("alias", "").casefold() for field in fields}
        if (not fields or len(names) != len(fields) or names & {"", "period"}
                or not all(_aggregate_field(field) for field in fields)):
            return sql
    except (KeyError, ValueError, TypeError, RecursionError):
        return sql
    end = match.end(1)
    scope = "Input rows of" if re.search(r"\bcase\b", match[1], re.I) else "All rows of"
    return sql[:end] + f", '{scope} {match[2]}' AS period" + sql[end:]


def period_notice(periods: dict[str, str]) -> str:
    if not periods:
        return ""
    encoded = json.dumps(periods, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
    # One line of quoted data. Keep HTML, Markdown and template delimiters inert.
    for char in "<>|&\x60":
        encoded = encoded.replace(char, f"\\u{ord(char):04x}")
    return PERIOD_PREFIX + encoded.replace("{{", r"\u007b\u007b").replace("}}", r"\u007d\u007d")


def period_problem(period: str, shown: str | None = None) -> str | None:
    if not period.strip():
        return "cell_period_missing"
    if not period.isprintable() or len(period) > MAX_PERIOD:
        return "cell_period"
    if len(period.replace("|", "\\|")) > PREVIEW_WIDTH and shown != period:
        return "cell_period"
    return None


def period_disclosures(csv_text: str, columns: list[str], rows: int, room: int):
    """Use only locked preview rows. Never displace existing evidence or emit a partial key."""
    periods, blocked = {}, {}
    if columns.count("period") != 1:
        return periods, blocked
    index = columns.index("period")
    reader = csv.reader(io.StringIO(csv_text))
    try:
        if next(reader, None) != columns:
            return {}, {}
        for i, row in enumerate(islice(reader, rows)):
            if len(row) != len(columns):
                return {}, {}
            value = row[index]
            reason = period_problem(value)
            if not reason:
                continue
            key = str(i)
            if not period_problem(value, value):
                candidate = {**periods, key: value}
                if len(period_notice(candidate)) <= min(room, MAX_NOTICE):
                    periods = candidate
                    continue
            blocked[key] = reason
    except csv.Error:
        return {}, {}
    return periods, blocked


def visible_periods(receipt) -> dict[str, str]:
    """A metadata flag, a partial notice or a row outside the preview grants no extra visibility."""
    data = receipt.data or {}
    periods = data.get("citation_periods")
    limit = data.get("citation_rows", 0)
    if not isinstance(periods, dict) or not periods or type(limit) is not int:
        return {}
    if any(not isinstance(k, str) or not k.isascii() or not k.isdigit() or len(k) > 3
           or str(int(k)) != k or int(k) >= limit or not isinstance(v, str) or period_problem(v, v)
           for k, v in periods.items()):
        return {}
    notice = period_notice(periods)
    if len(notice) > MAX_NOTICE or notice not in getattr(receipt, "summary", "").splitlines():
        return {}
    return periods
