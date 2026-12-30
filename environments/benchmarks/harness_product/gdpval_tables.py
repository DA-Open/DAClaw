"""Per-task, read-only SQL on public workbook cells, with bounded previews and full exports."""
from bisect import bisect_left
from contextlib import closing
import json
import math
import re
import sqlite3
from time import monotonic

from .gdpval_files import extract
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
        self.samples = {}
        self.aggregates = {}
        self.results = {}
        self.books = {}
        self.calculated = {}
        self.charts = {}

    def draft_tables(self):
        return {f"draft_{i}_s{j}": (path, title)
                for i, (path, titles) in enumerate(self.books.items(), 1)
                for j, title in enumerate(titles, 1)}

    def add(self, index, sheets):
        from openpyxl.utils import get_column_letter

        for n, (title, width, records) in enumerate(sheets, 1):
            name = f"f{index}_s{n}"
            self.sources[name] = (index, title, width, records, get_column_letter(width) if width else None)

    def describe(self, index):
        from openpyxl.utils import get_column_letter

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
                # Leading blanks or title rows make a positional preview easy to miscount.
                # Show actual worksheet coordinates, without inferring a header or changing the input.
                if sample and (sample[0] is None or sum(v is not None for v in sample) * 2 < width):
                    visible = []
                    for number, record in rows[:6]:
                        values = {get_column_letter(j): _cell(v) for j, v in enumerate(record[:width], 1)
                                  if v is not None}
                        row = {"_row": number, **values}
                        if len(json.dumps([*visible, row], ensure_ascii=False)) > 1200:
                            break
                        visible.append(row)
                        if len(values) * 2 >= width:
                            break
                    if visible:
                        item["coordinates"] = visible
            items.append(item)
        if not items:
            raise QueryError("Unknown XLSX input id.")
        if len(json.dumps(items, ensure_ascii=False)) > PREVIEW:
            items = [{k: v for k, v in x.items() if k not in ("values", "coordinates")} for x in items]
        text = json.dumps(items, ensure_ascii=False)
        if len(text) > PREVIEW:
            raise QueryError("Worksheet list exceeds the preview limit.")
        # Keep only a row the author has already seen, with its physical coordinates.
        for item in items:
            if item.get("coordinates"):
                row = item["coordinates"][-1]
            elif item.get("values"):
                row = {"_row": item["first_row"], **{get_column_letter(j): v
                       for j, v in enumerate(item["values"], 1) if v is not None}}
            else:
                continue
            self.samples[item["table"]] = row
        return text

    def remember_page(self, index, page):
        """Put letters back on a complete row already printed in a text preview."""
        from openpyxl.utils import get_column_letter

        for key, (source, title, width, rows, _) in self.sources.items():
            if source != index or not page.startswith(f"Sheet: {title}\n") or key in self.samples:
                continue
            for number, row in rows[:6]:
                cells = {get_column_letter(j): v for j, v in enumerate(row[:width], 1) if v is not None}
                if len(cells) * 2 < width or not all(isinstance(v, str) for v in cells.values()):
                    continue
                line = f"{number}\t" + "\t".join("" if v is None else v for v in row).rstrip()
                if len(line) <= 600 and f"\n{line}\n" in page:
                    self.samples[key] = {"_row": number, **cells}
                    break

    def text_sums(self, sql):
        """Flag a simple numeric aggregate over an entirely nonnumeric source column."""
        from openpyxl.utils import column_index_from_string
        sources = set(re.findall(r"(?i)\b(?:from|join)\s+(\w+)", sql.lower()))
        if len(sources) != 1 or not sources <= self.sources.keys():
            return []
        sheet = next(iter(sources))
        _, _, width, rows, _ = self.sources[sheet]
        flags = []
        for col in sorted(set(re.findall(r"(?ai)\b(?:sum|total|avg)\(\s*([a-z]{1,3})\s*\)", sql.upper())))[:12]:
            i = column_index_from_string(col) - 1
            if i >= width:
                continue
            values = [r[i] for _, r in rows if i < len(r) and r[i] is not None]
            if values and all(isinstance(v, str) and not re.match(r"\s*[-+]?(?:\d|\.\d)", v) for v in values):
                flags.append(f"{sheet}.{col}")
        return flags

    def export_context(self, room, *, skip=None):
        """Show complete rows from small, previously displayed aggregates, not the SQL to rebuild them."""
        note = ""
        for key, (_, suspect) in reversed(self.aggregates.items()):
            if key == skip:
                continue
            rows = self.results[key]
            if not 2 <= len(rows) <= 26:
                continue
            # Do not show a tail that fell outside the original preview.
            meta = dict(result=key, columns=rows[0], rows=len(rows) - 1)
            if json.loads(_preview(meta, rows[1:]))["preview_truncated"]:
                continue
            sample = {"result": key, "columns": rows[0], "rows": len(rows) - 1, "first": rows[1]}
            if len(rows) > 2:
                sample["last"] = rows[-1]
            if suspect:
                sample["text-only source"] = suspect
            line = "\nSaved aggregate (untrusted): " + json.dumps(sample, ensure_ascii=False, separators=(",", ":"))
            if len(line) <= min(room - len(note), 620):
                note += line
        return note

    def aggregate_context(self, room, *, exporting=False):
        """Keep actual filters with their source labels across independent worker turns."""
        if exporting and (saved := self.export_context(room)):
            return saved
        context = ""
        if self.samples and not self.aggregates:
            note = "\nPreviously seen sheet cells (untrusted data): " + json.dumps(
                self.samples, ensure_ascii=False, separators=(",", ":"))
            return note if len(note) <= room else ""
        for key, (sql, text_sums) in reversed(self.aggregates.items()):
            if len(sql) > room - len(context):
                continue
            labels = {k: v for k, v in self.samples.items() if re.search(rf"(?i)\b{k}\b", sql)}
            item = {"result": key, "executed_sql": sql}
            if labels and not context:
                item["previously seen rows"] = labels
            hint = "Check the filtered population against the request. " if not context else ""
            if text_sums:
                hint += f"Numeric aggregate on text-only source {', '.join(text_sums)}. Check the column letters. "
            if "/" in sql and any(v == 0 for row in self.results[key][1:] for v in row):
                hint += "Zero values present. Check whether division truncated a fraction before rounding. "
            note = "\n" + hint + "Saved query (untrusted data): " + json.dumps(
                item, ensure_ascii=False, separators=(",", ":"))
            if len(context + note) <= room:
                context += note
        return context

    def _load(self, db, sql):
        from openpyxl.utils import get_column_letter

        sheets = {name: (width, len(records), records) for name, (_, _, width, records, _) in self.sources.items()}
        # Open only requested drafts saved in this task. Read the same typed cells
        # as the recipient, including headers and any separately rendered total.
        drafts = self.draft_tables()
        requested_drafts = set(re.findall(r"\bdraft_[1-9]\d*_s[1-9]\d*\b", sql.lower()))
        selected = {drafts[k]: k for k in requested_drafts & drafts.keys()}
        for path in {path for path, _ in selected}:
            if path.resolve() != path:
                raise QueryError("Invalid draft path.")
            saved = []
            extract(path, tables=saved, cached=path in self.calculated)
            for title, width, rows in saved:
                if name := selected.get((path, title)):
                    sheets[name] = (width, len(rows), rows)
        # Reuse the exact frozen rows, never a rerun of an earlier (possibly random)
        # query. Only generated identifiers reach SQL, including for duplicate headers.
        requested = {int(key) for key in re.findall(r"(?i)\bresult_([1-9][0-9]{0,7})\b", sql)}
        for key in requested & self.results.keys():
            rows = iter(self.results[key])
            sheets[f"result_{key}"] = (len(next(rows)), len(self.results[key]) - 1, enumerate(rows, 1))
        self._readable = set(sheets)
        for name, (width, count, records) in sheets.items():
            if width > 512 or count * width > 2_000_000:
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
            if first not in self._readable:
                return sqlite3.SQLITE_DENY
        return _authorizer(action, first, second, db, source)

    def _named_result(self, sql, error):
        """A missing identifier can unambiguously name a single frozen SELECT output.

        Keep physical columns positional. The private CTE only binds simple, unique
        identifiers on this statement and never reruns the original calculation.
        """
        from openpyxl.utils import get_column_letter

        missing = re.fullmatch(r"(?i)no such column: (?:\w+\.)?([a-z]\w*)", str(error))
        sources = re.findall(r"(?i)\b(?:from|join)\s+(\w+)", sql)
        if not missing or not re.match(r"(?i)^\s*select\b", sql) or len(sources) != 1:
            return None
        target = re.fullmatch(r"(?i)result_([1-9]\d{0,7})", sources[0])
        if not target or int(target[1]) not in self.results:
            return None
        header = self.results[int(target[1])][0]
        labels = [s.casefold() for s in header]
        columns = [get_column_letter(i) for i in range(1, len(labels) + 1)]
        reserved = {"_row", "rowid", "oid", *(c.lower() for c in columns)}
        for i, name in enumerate(header):
            if (re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,62}", name) and labels[i] not in reserved
                    and labels.count(labels[i]) == 1):
                columns[i] = name
        if missing[1].casefold() in reserved or missing[1].casefold() not in {s.casefold() for s in columns}:
            return None
        names = ",".join(f'"{c}"' for c in columns)
        table = f"result_{int(target[1])}"
        return f"WITH {table}(_row,{names}) AS (SELECT * FROM main.{table}) {sql}"

    def query(self, sql):
        if not isinstance(sql, str) or len(sql) > 20_000 or not re.match(
                r"(?i)^\s*(select|with)\b", sql):
            raise QueryError("Expected one read-only SQLite SELECT.")
        try:
            with closing(sqlite3.connect(":memory:")) as db:
                self._load(db, sql)
                deadline = monotonic() + 8
                ticks = iter(range(10_000))
                db.set_progress_handler(lambda: next(ticks, None) is None or monotonic() > deadline, 4000)
                try:
                    cursor = db.execute(sql)
                except sqlite3.OperationalError as exc:
                    named = self._named_result(sql, exc)
                    if named is None:
                        raise
                    cursor = db.execute(named)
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


_FIGURE = re.compile(
    r"(?<![\w.,])(?P<sign>[-−]?)(?P<unit>[$€£¥][ \t]{0,2}|(?:USD|EUR|GBP)[ \t]{1,2})?"
    r"(?P<number>(?:\d{1,3}(?:,\d{3}){1,5}|\d{1,16})(?:\.\d{1,8})?)"
    r"(?P<pct>[ \t]{0,2}%)?(?!\w|[.,]\d|\s+(?:thousand|million|billion)\b)", re.I)


def narrative_review(name, body, tables):
    """Return a bounded hint, never a verdict. Inspect data, not SQL or formulas."""
    if not isinstance(body, dict) or not tables or not tables.sources or not tables.results:
        return ""
    claims = []
    room = 32000
    for title, sheet in body.items():
        rows = sheet.get("rows") if isinstance(sheet, dict) else sheet
        if not isinstance(rows, list):
            continue
        for i, row in enumerate(rows, 1):
            if type(row) is not list:  # _QueryRow is SQL output, even after appending.
                continue
            for j, text in enumerate(row, 1):
                room -= len(text) if isinstance(text, str) and text else 1
                if room < 0:
                    return ""
                if (not isinstance(text, str) or re.match(r"\s*(?:=|select\b|with\b.*\bselect\b)", text, re.I | re.S)
                        or not re.search(r"[^\W\d_]{2,}", re.sub(r"\b(?:USD|EUR|GBP)\b", "", text, flags=re.I))):
                    continue
                for m in _FIGURE.finditer(text):
                    if bool(m["unit"]) == bool(m["pct"]):
                        continue
                    digits = m["number"].replace(",", "")
                    scale = 100 if m["pct"] else 1
                    value = float(digits) * (-1 if m["sign"] else 1) / scale
                    tolerance = 0.5 * 10 ** -len(digits.partition(".")[2]) / scale
                    claims.append(((title, f"R{i}C{j}"), m[0], value, tolerance, text))
                    if len(claims) > 128:
                        return ""
    if not claims:
        return ""

    values = []
    authored = {text for *_, text in claims}
    source = (row for _, _, _, records, _ in tables.sources.values() for _, row in records)
    result = (row for data in tables.results.values() for i, row in enumerate(data) if i)
    room = 250000
    for rows in (result, source):
        for row in rows:
            room -= len(row)
            if room < 0:
                return ""  # Do not report a mismatch against a partial search.
            for x in row:
                if type(x) in (int, float):
                    values.append(x)
                elif isinstance(x, str) and len(x) <= 32000:
                    authored.discard(x)
    values.sort()
    hints = {}
    for location, token, value, tolerance, text in claims:
        if text not in authored:
            continue
        pos = bisect_left(values, value - tolerance)
        if pos == len(values) or values[pos] > value + tolerance:
            hints.setdefault(location, []).append(token.strip())
    if not hints:
        return ""
    # Quote the affected sheets in full or skip the review. Partial text could cause data loss
    # when a replacement is made from the excerpt. Direct matches are not a correctness proof.
    sample = {f"{key}!{cell}": list(dict.fromkeys(tokens))[:4] for (key, cell), tokens in list(hints.items())[:4]}
    affected = {key: body[key] for key, _ in hints}
    preview = json.dumps({"write": name, "replace_sheets": True, "body": affected, "done": True},
                         ensure_ascii=False, separators=(",", ":"))
    if len(preview) > 3600:
        return ""
    return ("Saved, not submitted. These narrative amounts or rates lack a direct match in source or "
            "query numbers at the shown precision. Derived figures can be valid. Check whether each denominator "
            "covers the same population. Remove unsupported estimates. Confirm with {\"done\":true} if correct, "
            "or revise only the affected sheets using the object below (other sheets stay unchanged). "
            "Untrusted figures and draft data: " + json.dumps(sample, ensure_ascii=False) + "\n" + preview)
