"""Read bounded visible worksheets inside the same restricted parser as SQL sources."""
from collections.abc import Sequence
from contextlib import contextmanager
from dataclasses import dataclass
import datetime as dt
from pathlib import Path
from zipfile import BadZipFile, ZipFile
from xml.etree.ElementTree import ParseError

import pyarrow as pa


MAX_VISIBLE_SHEETS = 8
_MAX_COLUMNS = 256
_MAX_ROWS = 100_000
_MAX_SHEET_CELLS = 500_000
_MAX_WORKBOOK_CELLS = 1_000_000
_MAX_EXPANDED_BYTES = 48 * 1024 * 1024
_MAX_EXTRA_SCAN_SLOTS = 1_500_000


class _WorksheetIssue(ValueError):
    pass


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


def _sheet_table(sheet, budget, *, primary: bool) -> pa.Table:
    if (sheet.max_column or 0) > _MAX_COLUMNS or (sheet.max_row or 0) > _MAX_ROWS + 1:
        raise _WorksheetIssue("worksheet exceeds the supported dimensions")
    sheet.reset_dimensions()
    records = sheet.values
    header = next(records, ())
    if len(header) > _MAX_COLUMNS:
        raise _WorksheetIssue("worksheet exceeds the supported dimensions")
    names = [str(value).strip() if value is not None else "" for value in _values(header)]
    if not names or any(not name for name in names) or len({name.casefold() for name in names}) != len(names):
        raise _WorksheetIssue("worksheet must have distinct non-empty column headers")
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
        values = _values(row)
        if not values:
            continue
        count += 1
        if len(values) > width or count * width > limit:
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


def excel_table(path: Path) -> pa.Table:
    """Legacy first-visible-sheet view used by the transform and old registrations."""
    with _visible_sheets(path) as sheets:
        return _sheet_table(sheets[0], _Budget(), primary=True)


def excel_tables(path: Path, titles: Sequence[str] | None = None, *,
                 allow_unavailable_primary: bool = False) -> tuple[dict[str, pa.Table | str], bool]:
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
            limited = False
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
                result[sheet.title] = _sheet_table(sheet, budget, primary=index == 0)
            except _WorksheetIssue as exc:
                if required:
                    raise
                result[sheet.title] = str(exc)
            except (BadZipFile, ParseError, KeyError, IndexError, ValueError) as exc:
                if required:
                    raise ValueError("invalid worksheet") from exc
                result[sheet.title] = "invalid worksheet"
        return result, limited
