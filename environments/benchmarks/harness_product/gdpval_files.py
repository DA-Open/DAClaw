"""File formats available to the GDPval product track. No execution of generated code."""
from datetime import date
from decimal import Decimal
from io import BytesIO
import math
from pathlib import Path
from xml.sax.saxutils import escape
import re

READABLE = {".txt", ".pdf", ".docx", ".pptx", ".xlsx"}
WRITABLE = READABLE | {".md", ".csv", ".json", ".py", ".yaml", ".ipynb", ".overpassql"}


def valid_name(name):
    return (isinstance(name, str) and re.fullmatch(r'[^<>:"/\\|?*\x00-\x1f]{1,150}', name)
            and not name.startswith(".")
            and not re.match(r"(?i)^(?:con|nul|prn|aux|com[1-9]|lpt[1-9])\s*\.", name)
            and Path(name).suffix.lower() in WRITABLE)


def extract(path, *, tables=None):
    suffix = path.suffix.lower()
    if suffix == ".pdf":
        from pypdf import PdfReader
        return "\n".join(page.extract_text() or "" for page in PdfReader(path).pages)
    if suffix == ".xlsx":
        from openpyxl import load_workbook
        book = load_workbook(path, read_only=True, data_only=False, keep_links=False)
        try:
            lines = []
            for sheet in book.worksheets:
                if sheet.sheet_state != "visible":
                    continue
                if (sheet.max_column or 0) * (sheet.max_row or 0) > 2_000_000:
                    raise ValueError("oversize workbook")
                sheet.reset_dimensions()
                lines.append(f"Sheet: {sheet.title}")
                records = []
                width = 0
                for i, row in enumerate(sheet.values, 1):
                    if any(v is not None for v in row):
                        lines.append(f"{i}\t" + "\t".join("" if v is None else str(v) for v in row).rstrip())
                        if tables is not None:
                            width = max(width, max(j for j, v in enumerate(row, 1) if v is not None))
                            records.append((i, row))
                if tables is not None:
                    tables.append((sheet.title, width, records))
            return "\n".join(lines)
        finally:
            book.close()
    if suffix in {".docx", ".pptx"}:
        from ..gdpval.gdpval_grader import extract_file_text
        return extract_file_text(path, limit=4_000_000)
    if suffix in WRITABLE:
        return path.read_text(encoding="utf-8-sig")
    raise ValueError("unsupported document")


def worksheet_rows(spec, results):
    if not isinstance(spec, dict):
        return spec
    if set(spec) - {"rows", "result", "formats", "totals"} or ("result" in spec) == ("rows" in spec):
        raise ValueError("invalid worksheet")
    if "rows" in spec:
        return spec["rows"]
    key = spec["result"]
    if type(key) is not int or not results or key not in results:
        raise ValueError("unknown query result")
    return results[key]


def _format_sheet(sheet, rows, options):
    from openpyxl.styles import Alignment, Font
    from openpyxl.utils import get_column_letter
    from openpyxl.worksheet.table import Table, TableStyleInfo

    formats = options.get("formats", {})
    totals = options.get("totals", [])
    headers = rows[0]
    tabular = (len(rows) > 1 and bool(headers) and all(len(r) == len(headers) for r in rows)
               and all(isinstance(v, str) and v.strip() and len(v) <= 255 for v in headers)
               and len({v.strip().casefold() for v in headers}) == len(headers)
               and all(c.data_type == "s" for c in sheet[1]))
    if not tabular or len(headers) == 1 and not options:
        if formats or totals:
            raise ValueError("invalid table options")
        if sheet.max_column == 1:
            sheet.column_dimensions["A"].width = 90
            for row in sheet.rows:
                row[0].alignment = Alignment(wrap_text=True, vertical="top")
        return
    numbers = {"currency": '"$"#,##0.00;[Red]("$"#,##0.00)', "percent": "0.00%", "date": "yyyy-mm-dd"}
    columns = {get_column_letter(j): j for j in range(1, len(headers) + 1)}
    if (not isinstance(formats, dict) or not isinstance(totals, list)
            or any(k not in columns or not isinstance(v, str) or v not in numbers for k, v in formats.items())
            or any(not isinstance(k, str) or k not in columns for k in totals)):
        raise ValueError("invalid table options")
    sheet.freeze_panes = "A2"
    tab = Table(displayName=f"Data_{sheet.parent.index(sheet) + 1}", ref=sheet.dimensions)
    tab.tableStyleInfo = TableStyleInfo(name="TableStyleMedium2", showRowStripes=True)
    sheet.add_table(tab)
    for key, j in columns.items():
        style = formats.get(key)
        if style is None and re.search(r"[$]|\bUSD\b", headers[j-1], re.I):
            style = "currency"
        width = len(headers[j-1]) + 6
        amount = Decimal(0)
        count = 0
        for i in range(2, len(rows) + 1):
            cell = sheet.cell(i, j)
            value = cell.value
            if value is None or value == "":
                continue
            kind = style
            if isinstance(value, str) and re.fullmatch(r"\d{4}-\d\d-\d\d(?: 00:00:00)?", value):
                try:
                    day = date.fromisoformat(value[:10])
                except ValueError:
                    day = None
                if day and day.year >= 1900 and kind in (None, "date"):
                    cell.value, kind = day, "date"
            elif isinstance(value, str) and re.fullmatch(r"[+-]?\d+(?:\.\d+)?%", value) and kind in (None, "percent"):
                cell.value, kind = float(value[:-1]) / 100, "percent"
            numeric = type(cell.value) in (float, int) and math.isfinite(cell.value)
            if key in formats and not (numeric if kind != "date" else isinstance(cell.value, date)):
                raise ValueError("invalid table options")
            if kind and (numeric or isinstance(cell.value, date)):
                cell.number_format = numbers[kind]
            if key in totals:
                if not numeric or kind in ("percent", "date"):
                    raise ValueError("invalid table options")
                amount += Decimal(str(cell.value))
                count += 1
            width = max(width, len(str(value)) + 3)
        sheet.column_dimensions[key].width = min(55, max(14, width))
        if key in totals:
            if not count:
                raise ValueError("invalid table options")
            total = sheet.cell(len(rows) + 1, j, float(amount))
            total.font = Font(bold=True)
            total.number_format = numbers.get(style, "#,##0.00")
    if totals and "A" not in totals:
        sheet.cell(len(rows) + 1, 1, "Total").font = Font(bold=True)


def workbook_evidence(path):
    """Inspect actual serialized cells. Sum only table body columns, never a trailing total."""
    from openpyxl import load_workbook
    from openpyxl.utils import get_column_letter, range_boundaries
    book = load_workbook(path, keep_links=False)
    sheets = []
    try:
        for sheet in book:
            info = dict(sheet=sheet.title, filter=sheet.auto_filter.ref, tables=[])
            sheets.append(info)
            for table in sheet.tables.values():
                x, y, last, end = range_boundaries(table.ref)
                cols = {}
                for j in range(x, last + 1):
                    values = [sheet.cell(i, j) for i in range(y+1, end+1) if sheet.cell(i, j).value is not None]
                    col = dict(types=sorted({cell.data_type for cell in values}),
                               formats=sorted({cell.number_format for cell in values}))
                    if values and all(type(v.value) in (int, float) for v in values):
                        col["numeric_sum"] = str(sum(Decimal(str(v.value)) for v in values))
                    cols[get_column_letter(j)] = col
                info["tables"].append(dict(ref=table.ref, filter=table.autoFilter.ref if table.autoFilter else None,
                                           columns=cols))
    finally:
        book.close()
    return sheets


def render(name, body, *, results=None):
    if not valid_name(name):
        raise ValueError("invalid output filename")
    suffix = Path(name).suffix.lower()
    buf = BytesIO()
    if suffix == ".xlsx":
        from openpyxl import Workbook
        from openpyxl.utils.exceptions import IllegalCharacterError
        if not isinstance(body, dict) or not body:
            raise ValueError("expected worksheets")
        book = Workbook()
        book.remove(book.active)
        cells = 0
        for title, spec in body.items():
            options = spec if isinstance(spec, dict) else {}
            rows = worksheet_rows(spec, results)
            if not title or len(title) > 31 or not isinstance(rows, list) or not rows:
                raise ValueError("invalid worksheet")
            sheet = book.create_sheet(title)
            if sheet.title != title:
                raise ValueError("duplicate worksheet")
            for row_number, row in enumerate(rows, 1):
                if not isinstance(row, list) or len(row) > 16384:
                    raise ValueError("expected row array")
                cells += len(row)
                if cells > 250_000 or any(isinstance(v, str) and len(v) > 32767 for v in row):
                    raise ValueError("workbook exceeds export limits")
                try:
                    sheet.append(row)
                except IllegalCharacterError as exc:
                    raise ValueError("invalid worksheet text") from exc
                # Query strings are data, even when a source cell looks like an Excel formula or error.
                if "result" in options:
                    for j, value in enumerate(row, 1):
                        if isinstance(value, str):
                            sheet.cell(row_number, j).data_type = "s"
            _format_sheet(sheet, rows, options)
        book.save(buf)
    elif suffix == ".pptx":
        from pptx import Presentation
        if not isinstance(body, list) or not body:
            raise ValueError("expected slides")
        deck = Presentation()
        for item in body:
            slide = deck.slides.add_slide(deck.slide_layouts[1])
            slide.shapes.title.text = item["title"]
            slide.placeholders[1].text = item["text"]
        deck.save(buf)
    elif not isinstance(body, str) or not body.strip():
        raise ValueError("expected document text")
    elif suffix == ".docx":
        from docx import Document
        doc = Document()
        for line in body.splitlines():
            doc.add_paragraph(line)
        doc.save(buf)
    elif suffix == ".pdf":
        from reportlab.lib.styles import getSampleStyleSheet
        from reportlab.platypus import Paragraph, SimpleDocTemplate
        styles = getSampleStyleSheet()
        SimpleDocTemplate(buf).build([Paragraph(escape(line), styles["BodyText"]) for line in body.splitlines()])
    else:
        return body.encode()
    return buf.getvalue()
