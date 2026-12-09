"""Read one tabular worksheet inside the same restricted parser as SQL sources."""
import datetime as dt
from pathlib import Path
from zipfile import BadZipFile, ZipFile
from xml.etree.ElementTree import ParseError

import pyarrow as pa


def _values(cells):
    populated = [index for index, value in enumerate(cells) if value is not None]
    return list(cells[:populated[-1] + 1]) if populated else []


def excel_table(path: Path):
    from openpyxl import load_workbook
    from openpyxl.utils.exceptions import InvalidFileException

    try:
        with ZipFile(path) as archive:
            if len(archive.infolist()) > 2048 or sum(i.file_size for i in archive.infolist()) > 48 * 1024 * 1024:
                raise ValueError("workbook exceeds the expanded size limit")
        workbook = load_workbook(path, read_only=True, data_only=True, keep_links=False)
        try:
            sheet = next((s for s in workbook.worksheets if s.sheet_state == "visible"), None)
            if sheet is None:
                raise ValueError("workbook has no visible worksheet")
            if (sheet.max_column or 0) > 256 or (sheet.max_row or 0) > 100_001:
                raise ValueError("worksheet exceeds the supported dimensions")
            sheet.reset_dimensions()
            records = sheet.values
            names = [str(cell).strip() if cell is not None else "" for cell in _values(next(records, ()))]
            if not names or len(names) > 256 or any(not name for name in names) or len({n.casefold() for n in names}) != len(names):
                raise ValueError("first worksheet must have distinct non-empty column headers")
            columns = [[] for _ in names]
            count = 0
            for row_number, row in enumerate(records, start=2):
                if row_number > 100_001 or len(row) > 256:
                    raise ValueError("worksheet exceeds the supported dimensions")
                values = _values(row)
                if not values:
                    continue
                count += 1
                if len(values) > len(names) or count * len(names) > 500_000 or count > 100_000:
                    raise ValueError("worksheet exceeds the supported data range")
                for i, column in enumerate(columns):
                    column.append(values[i] if i < len(values) else None)
            arrays = []
            for values in columns:
                try:
                    array = pa.array(values)
                except (pa.ArrowInvalid, pa.ArrowTypeError, OverflowError):
                    array = pa.array([v.isoformat() if isinstance(v, (dt.time, dt.date)) else
                                      str(v) if v is not None else None for v in values], type=pa.string())
                arrays.append(array)
            return pa.Table.from_arrays(arrays, names=names)
        finally:
            workbook.close()
    except (BadZipFile, InvalidFileException, ParseError, KeyError) as exc:
        raise ValueError("invalid Excel workbook") from exc
