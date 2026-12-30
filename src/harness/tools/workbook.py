"""Read bounded visible worksheets inside the same restricted parser as SQL sources."""
from collections.abc import Sequence
from contextlib import contextmanager
from dataclasses import dataclass
import datetime as dt
from itertools import chain
from pathlib import Path
import re
from zipfile import BadZipFile, ZipFile
from xml.etree.ElementTree import ParseError, XMLPullParser

import pyarrow as pa


MAX_VISIBLE_SHEETS = 8
_MAX_COLUMNS = 256
_MAX_ROWS = 100_000
_MAX_SHEET_CELLS = 500_000
_MAX_WORKBOOK_CELLS = 1_000_000
_MAX_EXPANDED_BYTES = 48 * 1024 * 1024
_MAX_EXTRA_SCAN_SLOTS = 1_500_000
_FORMULA_PREFIX = 64 * 1024
_FORMULA_EXAMPLES = 3
_MAIN = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
_REF = r"\$?[A-Za-z]{1,2}\$?[1-9][0-9]{0,5}"
_LOCAL_RANGE = re.compile(rf"(?:SUM|COUNT|AVERAGE|MIN|MAX)\(({_REF}):({_REF})\)", re.I | re.ASCII)
_ARITHMETIC = re.compile(_REF + r"|(?:0|[1-9][0-9]{0,2})(?:\.[0-9]{1,3})?|[ ()+*/-]")


def _coordinate(address):
    from openpyxl.utils import coordinate_to_tuple

    if not re.fullmatch(r"[A-Za-z]{1,2}[1-9][0-9]{0,5}", address):
        return None
    row, col = coordinate_to_tuple(address)
    return (row, col) if row <= _MAX_ROWS + 1 and col <= _MAX_COLUMNS else None


def _displayable_formula(text):
    """Accept complete local expressions only. Excel spaces can mean intersection."""
    if len(text) > 48:
        return False
    if aggregate := _LOCAL_RANGE.fullmatch(text):
        return all(_coordinate(ref.replace("$", "")) for ref in aggregate.groups())
    tokens = _ARITHMETIC.findall(text)
    if "".join(tokens) != text:
        return False
    depth = literal_digits = 0
    needs_value, has_ref = True, False
    for token in tokens:
        if token == " ":
            continue
        if needs_value:
            if token == "(" and depth < 4:
                depth += 1
                continue
            if token[0].isdigit():
                # Also bound long identifiers split into short numeric groups.
                literal_digits += len(token.replace(".", ""))
                if literal_digits > 8:
                    return False
            elif _coordinate(token.replace("$", "")):
                has_ref = True
            else:
                return False
            needs_value = False
        elif token == ")" and depth:
            depth -= 1
        elif token in "+-*/":
            needs_value = True
        else:
            return False
    return has_ref and not needs_value and depth == 0


def _formula_evidence(sheet):
    """Sample admitted sheet XML only. Never evaluate or echo arbitrary Excel text."""
    from openpyxl.cell.read_only import ReadOnlyCell

    examples = []
    try:
        # openpyxl's data_only iterator cannot distinguish missing caches from
        # blanks. Use its existing archive binding, never a workbook-supplied URL.
        with sheet._get_source() as stream:
            xml = stream.read(_FORMULA_PREFIX + 1)
        partial = len(xml) > _FORMULA_PREFIX
        xml = xml[:_FORMULA_PREFIX]
        if b"\x00" in xml or b"<!" in xml:
            return {"partial": True}
        if b"<f" not in xml and b":f" not in xml:
            if partial:
                return {"partial": True}
            # Keep the fast path for plain addressed cells. Any col tag, unusual
            # cell layout or explicit row visibility needs the structural checks.
            if not re.search(rb'[<:]c(?! r="[^"])|\s(?:ht|hidden)\s*=', xml):
                return None
        parser = XMLPullParser(events=("start", "end"))
        parser.feed(xml)
        if not partial:
            parser.close()
        hidden = set()
        column_styles = {}
        stack = []
        for event, row in parser.read_events():
            if event == "start":
                stack.append(row.tag)
                continue
            stack.pop()
            if row.tag == _MAIN + "sheetFormatPr" and stack == [_MAIN + "worksheet"]:
                if row.get("zeroHeight", "0").lower() not in ("0", "1", "false", "true"):
                    return {"partial": True}
            if row.tag == _MAIN + "col" and stack == [_MAIN + "worksheet", _MAIN + "cols"]:
                columns = range(max(1, int(row.attrib["min"])), min(_MAX_COLUMNS, int(row.attrib["max"])) + 1)
                if row.get("hidden", "0").lower() not in ("0", "false"):
                    hidden.update(columns)
                elif "width" in row.attrib and not 0 < float(row.attrib["width"]) < float("inf"):
                    hidden.update(columns)
                    partial = True
                style = row.get("style")
                if style is not None:
                    for column in columns:
                        if column_styles.setdefault(column, style) != style:
                            return {"partial": True}
            if row.tag != _MAIN + "row" or stack != [_MAIN + "worksheet", _MAIN + "sheetData"]:
                continue
            # zeroHeight affects implicit gaps. Explicit rows have their own hidden flag.
            hidden_row = row.get("hidden", "0").lower()
            if hidden_row in ("1", "true"):
                continue
            if hidden_row not in ("0", "false") or (
                "ht" in row.attrib and not 0 < float(row.attrib["ht"]) < float("inf")
            ):
                partial = True
                continue
            for cell in row.iterfind(_MAIN + "c"):
                if not cell.get("r"):
                    partial = True
                    continue
                formula = cell.find(_MAIN + "f")
                if formula is None or (not formula.text and partial and len(examples) == _FORMULA_EXAMPLES):
                    continue
                # Only a string result can have a present, intentionally empty cache.
                cache = cell.find(_MAIN + "v")
                if cache is not None and (cache.text or cell.get("t") == "str"):
                    continue
                address = cell.get("r", "")
                pos = _coordinate(address)
                if not pos:
                    partial = True
                    continue
                if pos[1] in hidden:
                    continue
                # Explicit cell formatting wins. With competing inherited styles
                # suppress an example if either would protect the formula.
                if "s" in cell.attrib:
                    styles = [cell.attrib["s"]]
                else:
                    inherited = (row.get("s"), column_styles.get(pos[1]))
                    styles = [s for s in inherited if s is not None] or ["0"]
                if any(not re.fullmatch("[0-9]+", s) for s in styles):
                    return {"partial": True}
                if any(ReadOnlyCell(sheet, *pos, None, style_id=int(s)).protection.hidden for s in styles):
                    continue
                item = {"cell": address}
                text = formula.text or ""
                if text and _displayable_formula(text):
                    item["expression"] = "=" + text
                if len(examples) == _FORMULA_EXAMPLES:
                    partial = True
                    # A shared follower has an address but no expression of its own.
                    replace = next((x for x in reversed(examples) if "expression" not in x), None)
                    if replace is None:
                        return {"cells": examples, "partial": True}
                    if "expression" not in item:
                        continue
                    examples.remove(replace)
                examples.append(item)
                if partial and len(examples) == _FORMULA_EXAMPLES and all("expression" in x for x in examples):
                    return {"cells": examples, "partial": True}
    except (AttributeError, BadZipFile, LookupError, OSError, ParseError, ValueError):
        return {"partial": True}
    if examples:
        return {"cells": examples, "partial": partial}
    return {"partial": True} if partial else None


class _WorksheetIssue(ValueError):
    pass


class _HeaderIssue(_WorksheetIssue):
    """Only structural header problems can fall back to a coordinate view."""


@dataclass
class _Budget:
    cells: int = _MAX_WORKBOOK_CELLS
    text_bytes: int = _MAX_EXPANDED_BYTES
    scan_slots: int = _MAX_EXTRA_SCAN_SLOTS

    def text(self, values):
        self.text_bytes -= sum(len(value.encode("utf-8")) for value in values if isinstance(value, str))
        if self.text_bytes < 0:
            raise _WorksheetIssue("workbook exceeds the decoded text limit")

    def scan(self, width):
        self.scan_slots -= max(1, width)
        if self.scan_slots < 0:
            raise _WorksheetIssue("workbook exceeds the additional worksheet scan limit")


def _values(cells):
    populated = [index for index, value in enumerate(cells) if value is not None]
    return list(cells[:populated[-1] + 1]) if populated else []


@contextmanager
def _visible_sheets(path: Path):
    from openpyxl import load_workbook
    from openpyxl.utils.exceptions import InvalidFileException

    try:
        with path.open("rb") as stream:
            with ZipFile(stream) as archive:
                if len(archive.infolist()) > 2048 or sum(i.file_size for i in archive.infolist()) > _MAX_EXPANDED_BYTES:
                    raise ValueError("workbook exceeds the expanded size limit")
            # Load the checked bytes even if an OOXML file has a legacy suffix.
            workbook = load_workbook(stream, read_only=True, data_only=True, keep_links=False)
            try:
                sheets = [s for s in workbook.worksheets if s.sheet_state == "visible"]
                if not sheets:
                    raise ValueError("workbook has no visible worksheet")
                yield sheets
            finally:
                workbook.close()
    except BadZipFile as exc:
        if path.suffix.lower() == ".xls":
            raise ValueError("save the legacy .xls workbook as .xlsx to profile its visible worksheets") from exc
        raise ValueError("invalid Excel workbook") from exc
    except (InvalidFileException, ParseError, KeyError) as exc:
        raise ValueError("invalid Excel workbook") from exc


def _sheet_table(sheet, budget, *, primary: bool, grid_fallback=False) -> pa.Table:
    if (sheet.max_column or 0) > _MAX_COLUMNS or (sheet.max_row or 0) > _MAX_ROWS + 1:
        raise _WorksheetIssue("worksheet exceeds the supported dimensions")
    sheet.reset_dimensions()
    records = sheet.values
    header = next(records, ())
    if len(header) > _MAX_COLUMNS:
        raise _WorksheetIssue("worksheet exceeds the supported dimensions")
    names = [str(value).strip() if value is not None else "" for value in _values(header)]
    if not names or any(not name for name in names) or len({name.casefold() for name in names}) != len(names):
        if grid_fallback:
            return _grid_table(chain((header,), records), budget)
        raise _HeaderIssue("worksheet must have distinct non-empty column headers")
    # Keep raw coordinates only while a fallback grid can still fit. A late
    # wider row can then switch layouts without reopening the worksheet XML.
    prefix = [header] if grid_fallback else None
    widest = len(header)
    text_before, slots_before = budget.text_bytes, budget.scan_slots
    budget.text(names)
    width = len(names)
    limit = min(_MAX_SHEET_CELLS, budget.cells)
    columns = [[] for _ in names]
    count = 0
    for row_number, row in enumerate(records, start=2):
        if not primary:
            budget.scan(len(row))
        if row_number > _MAX_ROWS + 1 or len(row) > _MAX_COLUMNS:
            raise _WorksheetIssue("worksheet exceeds the supported dimensions")
        if prefix is not None:
            widest = max(widest, len(row))
            if row_number > _MAX_ROWS or row_number * (widest + 1) > limit:
                prefix = None
            else:
                prefix.append(row)
        values = _values(row)
        if not values:
            continue
        count += 1
        if len(values) > width:
            if prefix is not None:
                # Charge this sheet once in its final layout, including the
                # header and holes. No cells were committed to the regular view.
                budget.text_bytes, budget.scan_slots = text_before, slots_before
                return _grid_table(chain(prefix, records), budget)
            if grid_fallback:
                raise _WorksheetIssue("worksheet exceeds the supported grid cell limit")
            raise _HeaderIssue("worksheet exceeds the supported data range of its header")
        if count * width > limit:
            raise _WorksheetIssue("worksheet exceeds the supported data range")
        budget.text(row)
        for i, column in enumerate(columns):
            column.append(row[i] if i < len(row) else None)
    arrays = []
    for values in columns:
        try:
            array = pa.array(values)
        except (pa.ArrowInvalid, pa.ArrowTypeError, OverflowError):
            array = pa.array([v.isoformat() if isinstance(v, (dt.time, dt.date)) else
                              str(v) if v is not None else None for v in values], type=pa.string())
        arrays.append(array)
    budget.cells -= count * width
    return pa.Table.from_arrays(arrays, names=names)


def _grid_table(records, budget) -> pa.Table:
    """Retain Excel coordinates, including empty rows, with no header inference."""
    from openpyxl.utils import get_column_letter

    columns = []
    rows = 0
    spans = []
    for rows, row in enumerate(records, 1):
        budget.scan(len(row))
        width = max(len(row), len(columns))
        if rows > _MAX_ROWS or width > _MAX_COLUMNS:
            raise _WorksheetIssue("worksheet exceeds the supported grid dimensions")
        if rows * (width + 1) > min(_MAX_SHEET_CELLS, budget.cells):
            raise _WorksheetIssue("worksheet exceeds the supported grid cell limit")
        # Check the dense rectangle before filling gaps in sparse rows.
        while len(columns) < width:
            columns.append([None] * (rows - 1))
        values = [v.isoformat() if isinstance(v, (dt.time, dt.date)) else
                  str(v) if v is not None else None for v in row]
        budget.text(values)
        # Locate sparse headers and the tail without projecting cell text.
        # A span bounds cached values only; interior gaps can still be NULL.
        filled = [i for i, v in enumerate(values, 1) if v is not None]
        if filled:
            if len(spans) == 4:
                spans.pop()
            spans.append(f"{get_column_letter(filled[0])}{rows}:{get_column_letter(filled[-1])}{rows}")
        for i, column in enumerate(columns):
            column.append(values[i] if i < len(values) else None)
    if not columns:
        raise _WorksheetIssue("worksheet has no cells to query")
    budget.cells -= rows * (len(columns) + 1)
    arrays = {"_row": pa.array(range(1, rows + 1), type=pa.int64())}
    arrays.update({get_column_letter(i): pa.array(values, type=pa.string())
                   for i, values in enumerate(columns, 1)})
    return pa.table(arrays, metadata={b"dara_layout": b"grid", b"dara_value_spans": ",".join(spans).encode()})


def excel_table(path: Path) -> pa.Table:
    """Legacy first-visible-sheet view used by the transform and old registrations."""
    with _visible_sheets(path) as sheets:
        return _sheet_table(sheets[0], _Budget(), primary=True)


def excel_tables(path: Path, titles: Sequence[str] | None = None, *,
                 allow_unavailable_primary: bool = False, grid_fallback: bool = False,
                 grid_titles: Sequence[str] = (), formula_notes: dict | None = None,
                 ) -> tuple[dict[str, pa.Table | str], bool]:
    """Discover visible views, or load precisely the previously admitted titles."""
    with _visible_sheets(path) as visible:
        if titles is None:
            sheets = visible[:MAX_VISIBLE_SHEETS]
            limited = len(visible) > len(sheets)
        else:
            by_title = {sheet.title: sheet for sheet in visible}
            if not titles or len(titles) > MAX_VISIBLE_SHEETS or any(title not in by_title for title in titles):
                raise ValueError("a previously connected worksheet is unavailable")
            sheets = [by_title[title] for title in titles]
            limited = len(sheets) < len(visible)
        budget = _Budget()
        result = {}
        for index, sheet in enumerate(sheets):
            required = titles is not None or (index == 0 and not allow_unavailable_primary)
            # Excel limits titles to 31 characters. Reject oversized identities
            # before they can inflate the registration or appear in model input.
            if len(sheet.title) > 128:
                if required:
                    raise ValueError("worksheet title exceeds the supported length")
                limited = True
                continue
            try:
                if sheet.title in grid_titles:
                    sheet.reset_dimensions()
                    result[sheet.title] = _grid_table(sheet.values, budget)
                else:
                    result[sheet.title] = _sheet_table(sheet, budget, primary=index == 0, grid_fallback=grid_fallback)
                if formula_notes is not None and (note := _formula_evidence(sheet)):
                    formula_notes[sheet.title] = note
            except _WorksheetIssue as exc:
                if required:
                    raise
                result[sheet.title] = str(exc)
                if isinstance(exc, _HeaderIssue):
                    result[sheet.title] += "; set xlsx_grid=true on the initial data.connect for this workbook"
            except (BadZipFile, ParseError, KeyError, IndexError, ValueError) as exc:
                if required:
                    raise ValueError("invalid worksheet") from exc
                result[sheet.title] = "invalid worksheet"
        return result, limited
