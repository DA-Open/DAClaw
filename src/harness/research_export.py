"""Encode research outputs; historic downloads read stored output bytes."""
import csv
from io import BytesIO, StringIO
import json

from .contracts import InvalidRequest


def export_bytes(rows, format):
    columns = list(dict.fromkeys(name for row in rows for name in row))
    try:
        encoded_size = len(json.dumps(rows, ensure_ascii=False, allow_nan=False).encode())
    except (ValueError, TypeError, RecursionError):
        raise InvalidRequest("导出数据包含无法保存的 JSON 值。") from None
    if not columns or len(columns) > 256 or encoded_size > 2_000_000:
        raise InvalidRequest("请导出包含 1–256 列且不超过 2 MB 的数据。")

    def cell(value):
        return json.dumps(value, ensure_ascii=False) if isinstance(value, (list, dict)) else value

    if format == "jsonl":
        content = "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows).encode()
    elif format == "csv":
        text = StringIO(newline="")
        writer = csv.writer(text)
        for row in [columns, *[[cell(r.get(c)) for c in columns] for r in rows]]:
            writer.writerow(["'" + v if isinstance(v, str) and v.lstrip().startswith(("=", "+", "-", "@")) else v for v in row])
        content = text.getvalue().encode("utf-8-sig")
    elif format == "xlsx":
        from openpyxl import Workbook
        from openpyxl.cell import WriteOnlyCell

        book = Workbook(write_only=True)
        sheet = book.create_sheet("research")
        for row in [columns, *[[cell(r.get(c)) for c in columns] for r in rows]]:
            values = []
            for value in row:
                item = WriteOnlyCell(sheet, value=value)
                if isinstance(value, str):
                    item.data_type = "s"
                values.append(item)
            sheet.append(values)
        buf = BytesIO()
        book.save(buf)
        content = buf.getvalue()
    else:
        import pyarrow as pa
        import pyarrow.parquet as pq

        buf = BytesIO()
        try:
            table = pa.table({name: [cell(row.get(name)) for row in rows] for name in columns})
            pq.write_table(table, buf)
        except (pa.ArrowInvalid, pa.ArrowTypeError):
            raise InvalidRequest("该列包含不同类型的数据，请先统一列类型，或导出 JSONL。") from None
        content = buf.getvalue()
    return content
