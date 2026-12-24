"""Per-task, read-only SQL on public workbook cells, with bounded previews and full exports."""
from contextlib import closing
import json
import math
import re
import sqlite3
from time import monotonic

from .sql_benchmark_replay import _authorizer

INTERFACE = """
For XLSX inputs use {"sheets":1} with the input id to see tables and first rows.
{"query":"SELECT ..."} runs one SQLite SELECT over entire sheets. _row is the original
Excel row number. Use A,B,... in SQL, not header names. Headers are rows. Blank rows are omitted.
Formulas and dates are text. A preview and a saved result id are returned.
Keep XLSX writes short: prefer "body":{"Data":{"result":1}} for a full saved result
with column names. Each sheet can use a different result or literal rows.
Rectangular data sheets with unique headers get an Excel table and filters. ISO dates and
percent strings become typed values. Optional sheet spec: {"result":1,"formats":{"C":"currency",
"D":"percent"},"totals":["C"]}. Use Excel letters, numeric fractions for percent, totals sum
additive columns below the table. You can use "rows":[...] in place of "result":1.
{"task":true} recalls the public request and input list.
"""

PREVIEW = 4000


class QueryError(ValueError):
    """A short diagnostic safe to return to the solver."""


def _cell(value):
    if value is None or isinstance(value, (int, float, str)):
        return value
    return str(value)


def _preview(info, rows):
    used = len(json.dumps(info, ensure_ascii=False))
    if used > PREVIEW:
        raise QueryError("Too many columns for a preview. Select fewer or shorter column names.")
    info["preview"] = []
    for row in rows:
        size = len(json.dumps(row, ensure_ascii=False)) + 2
        if used + size > PREVIEW or len(info["preview"]) >= 25:
            break
        info["preview"].append(row)
        used += size
    info["preview_truncated"] = len(info["preview"]) < len(rows)
    return json.dumps(info, ensure_ascii=False)


class Tables:
    def __init__(self):
        self.sources = {}
        self.results = {}

    def add(self, index, sheets):
        from openpyxl.utils import get_column_letter

        for n, (title, width, records) in enumerate(sheets, 1):
            name = f"f{index}_s{n}"
            self.sources[name] = (index, title, width, records, get_column_letter(width) if width else None)

    def describe(self, index):
        if type(index) is not int:
            raise QueryError("Expected an XLSX input id.")
        items = []
        for name, (source, title, width, rows, last) in self.sources.items():
            if source != index:
                continue
            item = dict(table=name, sheet=title, rows=len(rows), last_column=last)
            if rows:
                i, first = rows[0]
                sample = [_cell(v) for v in first[:width]]
                if len(json.dumps(sample, ensure_ascii=False)) <= 600:
                    item.update(first_row=i, values=sample)
            items.append(item)
        if not items:
            raise QueryError("Unknown XLSX input id.")
        if len(json.dumps(items, ensure_ascii=False)) > PREVIEW:
            items = [{k: v for k, v in x.items() if k != "values"} for x in items]
        text = json.dumps(items, ensure_ascii=False)
        if len(text) > PREVIEW:
            raise QueryError("Worksheet list exceeds the preview limit.")
        return text

    def _load(self, db):
        from openpyxl.utils import get_column_letter

        for name, (_, _, width, records, _) in self.sources.items():
            if width > 512 or len(records) * width > 2_000_000:
                raise QueryError("Sheet exceeds the SQL size limit.")
            columns = ["_row INTEGER PRIMARY KEY", *(f'"{get_column_letter(i)}"' for i in range(1, width + 1))]
            db.execute(f"CREATE TABLE {name} ({','.join(columns)})")
            db.executemany(f"INSERT INTO {name} VALUES ({','.join('?' for _ in columns)})",
                           ([i] + [_cell(row[j]) if j < len(row) else None for j in range(width)]
                            for i, row in records))
        db.execute("PRAGMA query_only=ON")
        db.execute("PRAGMA trusted_schema=OFF")
        if hasattr(sqlite3, "SQLITE_DBCONFIG_DQS_DML"):
            db.setconfig(sqlite3.SQLITE_DBCONFIG_DQS_DML, False)
        db.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, 1_048_576)
        self._modules = {name.casefold() for name, in db.execute("PRAGMA module_list")}
        db.set_authorizer(self._authorize)

    def _authorize(self, action, first, second, db, source):
        if action == sqlite3.SQLITE_READ:
            # COUNT(*) can report the name of an intermediate CTE with no
            # column or database. Its underlying column reads are checked separately.
            # This fresh in-memory connection has only the public worksheet tables.
            if db is None and second == "" and first:
                name = first.casefold()
                if name.startswith(("sqlite_", "pragma_")) or name in self._modules:
                    return sqlite3.SQLITE_DENY
                return sqlite3.SQLITE_OK
            if first not in self.sources:
                return sqlite3.SQLITE_DENY
        return _authorizer(action, first, second, db, source)

    def query(self, sql):
        if not self.sources or not isinstance(sql, str) or len(sql) > 20_000 or not re.match(
                r"(?i)^\s*(select|with)\b", sql):
            raise QueryError("Expected one read-only SQLite SELECT over the input tables.")
        try:
            with closing(sqlite3.connect(":memory:")) as db:
                self._load(db)
                deadline = monotonic() + 8
                ticks = iter(range(10_000))
                db.set_progress_handler(lambda: next(ticks, None) is None or monotonic() > deadline, 4000)
                cursor = db.execute(sql)
                header = [field[0] for field in cursor.description]
                result = [header]
                remaining = 4_000_000
                for row in cursor:
                    if any(isinstance(v, bytes) or (isinstance(v, float) and not math.isfinite(v)) for v in row):
                        raise QueryError("Expected finite numbers, text or NULL.")
                    remaining -= len(json.dumps(row, ensure_ascii=False))
                    if len(result) > 50_000 or len(result) * len(header) > 250_000 or remaining < 0:
                        raise QueryError("Result too large. Select fewer columns or rows.")
                    result.append(list(row))
        except sqlite3.Error as exc:
            if getattr(exc, "sqlite_errorcode", None) == sqlite3.SQLITE_AUTH:
                raise QueryError("SQLite refused access. Use a read-only SELECT on the listed sheets.") from exc
            if getattr(exc, "sqlite_errorcode", None) == sqlite3.SQLITE_INTERRUPT:
                raise QueryError("SQLite execution limit reached. Simplify the query.") from exc
            raise QueryError(f"SQLite: {str(exc)[:240]}") from exc
        key = len(self.results) + 1
        reply = _preview(dict(result=key, columns=header, rows=len(result) - 1), result[1:])
        self.results[key] = result
        return reply
