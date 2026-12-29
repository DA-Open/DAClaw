"""File formats available to the GDPval product track. No execution of generated code."""
from datetime import date, datetime
from decimal import Decimal
from io import BytesIO
import math
from pathlib import Path
from xml.sax.saxutils import escape
import re
from textwrap import wrap
from unicodedata import east_asian_width

from . import gdpval_calculation as calculation

READABLE = {".txt", ".pdf", ".docx", ".pptx", ".xlsx"}
WRITABLE = READABLE | {".md", ".csv", ".json", ".py", ".yaml", ".ipynb", ".overpassql"}


def valid_name(name):
    return (isinstance(name, str) and re.fullmatch(r'[^<>:"/\\|?*\x00-\x1f]{1,150}', name)
            and not name.startswith(".")
            and not re.match(r"(?i)^(?:con|nul|prn|aux|com[1-9]|lpt[1-9])\s*\.", name)
            and Path(name).suffix.lower() in WRITABLE)


def extract(path, *, tables=None, require_cells=False, cached=False):
    suffix = path.suffix.lower()
    if suffix == ".pdf":
        from pypdf import PdfReader
        return "\n".join(page.extract_text() or "" for page in PdfReader(path).pages)
    if suffix == ".xlsx":
        from openpyxl import load_workbook
        from openpyxl.styles.numbers import is_datetime

        book = load_workbook(path, read_only=True, data_only=cached, keep_links=False)
        try:
            lines = []
            has_content = not require_cells
            for sheet in book.worksheets:
                if sheet.sheet_state != "visible":
                    continue
                if (sheet.max_column or 0) * (sheet.max_row or 0) > 2_000_000:
                    raise ValueError("oversize workbook")
                sheet.reset_dimensions()
                lines.append(f"Sheet: {sheet.title}")
                records = []
                width = 0
                for i, cells in enumerate(sheet.iter_rows(), 1):
                    row = tuple(c.value for c in cells)
                    if any(v is not None for v in row):
                        # A generated sheet heading alone is not a deliverable. Keep zeros and False.
                        if not has_content:
                            has_content = any(v is not None and str(v).strip() for v in row)
                        lines.append(f"{i}\t" + "\t".join("" if v is None else str(v) for v in row).rstrip())
                        if tables is not None:
                            width = max(width, max(j for j, v in enumerate(row, 1) if v is not None))
                            # Excel readers also return midnight for calendar dates. SQLite
                            # compares their text lexically, so a time suffix can exclude the last day.
                            records.append((i, tuple(
                                v.date() if isinstance(v, datetime) and v.time() == datetime.min.time()
                                and is_datetime(cell.number_format) == "date" else v
                                for v, cell in zip(row, cells)
                            )))
                if tables is not None:
                    tables.append((sheet.title, width, records))
            return "\n".join(lines) if has_content else ""
        finally:
            book.close()
    if suffix in {".docx", ".pptx"}:
        from ..gdpval.gdpval_grader import extract_file_text
        return extract_file_text(path, limit=4_000_000)
    if suffix in WRITABLE:
        return path.read_text(encoding="utf-8-sig")
    raise ValueError("unsupported document")


def calculated_sheet(spec):
    return (isinstance(spec, dict) and "fill_to" in spec
            and calculation.has_formula(spec.get("rows")))


def worksheet_rows(spec, results):
    if not isinstance(spec, dict):
        return spec
    if "0" in spec:
        # Bound lookups by the supplied row count, never by an untrusted index.
        rows = [spec.get(str(i)) for i in range(len(spec))]
        if not all(isinstance(row, list) and row and len(row) == len(rows[0]) for row in rows):
            raise ValueError("invalid worksheet")
        return rows
    unsupported = set(spec) - {"rows", "result", "formats", "totals", "fill_to"}
    if "rows" in spec and unsupported:
        raise calculation.CalculationError("Unsupported worksheet fields. Use rows, formats, totals or fill_to. "
                                           "Put notes in ordinary rows on a separate sheet.")
    if unsupported or ("result" in spec) == ("rows" in spec):
        raise ValueError("invalid worksheet")
    if "fill_to" in spec:
        if "rows" not in spec:
            raise calculation.CalculationError("Use fill_to only with authored rows, not a query result.")
        return calculation.fill(spec["rows"], spec["fill_to"])
    if "rows" in spec:
        return spec["rows"]
    key = spec["result"]
    if type(key) is not int or not results or key not in results:
        raise ValueError("unknown query result")
    return results[key]


class _QueryRow(list):
    """SQL strings must stay literal after mixing them with author-written rows."""


def append_rows(saved, extra, results):
    if calculated_sheet(saved):
        raise calculation.CalculationError("Replace the workbook to change a filled sheet, or append a new sheet.")
    if isinstance(extra, dict) and "0" not in extra and set(extra) not in ({"result"}, {"rows"}):
        raise ValueError("invalid row append")

    def rows(spec):
        data = worksheet_rows(spec, results)
        if not isinstance(data, list) or not data or not all(isinstance(row, list) for row in data):
            raise ValueError("invalid row append")
        return list(map(_QueryRow, data)) if isinstance(spec, dict) and "result" in spec else data

    before, more = rows(saved), rows(extra)
    header = before[0]
    if (not header or len(more) < 2 or header != more[0]
            or not all(isinstance(v, str) and v.strip() for v in header)
            or len({v.strip().casefold() for v in header}) != len(header)
            or any(len(row) != len(header) for row in before + more)):
        raise ValueError("invalid row append")
    options = {k: v for k, v in saved.items() if k in ("formats", "totals")} if isinstance(saved, dict) else {}
    return dict(options, rows=before + more[1:])


def _existing_total(rows, columns, totals, formats):
    """A labelled aggregate must reconcile to the detail before leaving the filter range."""
    label = rows[-1][0]
    if (len(rows) < 4 or not isinstance(label, str)
            or not re.fullmatch(r"(?i)\s*(?:grand\s+)?total(?:\s*\([^()]+\))?\s*", label)):
        return False
    matches = 0
    for key in totals or columns:
        j = columns[key] - 1
        values = [row[j] for row in rows[1:]]
        if (formats.get(key) in ("percent", "date")
                or not all(type(v) in (int, float) and math.isfinite(v) for v in values)):
            if totals:
                return False
            continue
        expected = sum(Decimal(str(v)) for v in values[:-1])
        if abs(Decimal(str(values[-1])) - expected) <= Decimal("1e-9"):
            matches += 1
        elif totals:
            return False
    return matches >= (1 if totals else 2)


def _format_sheet(sheet, rows, options, *, calculate=False):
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
    existing = _existing_total(rows, columns, totals, formats)
    if existing:
        totals = []
        for cell in sheet[len(rows)]:
            cell.font = Font(bold=True)
    end = len(rows) - int(existing)
    tab = Table(displayName=f"Data_{sheet.parent.index(sheet) + 1}", ref=f"A1:{get_column_letter(len(headers))}{end}")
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
            if calculate and cell.data_type == "f":
                if kind or key in totals:
                    cell.number_format = numbers.get(kind, "#,##0.00")
                width = max(width, 18)
                continue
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
            if calculate and any(sheet.cell(i, j).data_type == "f" for i in range(2, len(rows) + 1)):
                if style in ("date", "percent"):
                    raise ValueError("invalid table options")
                total = sheet.cell(len(rows) + 1, j, f"=SUM({key}2:{key}{len(rows)})")
            elif count:
                total = sheet.cell(len(rows) + 1, j, float(amount))
            else:
                raise ValueError("invalid table options")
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


def _document_body(doc, body):
    """Render only rectangular pipe blocks with a header. Leave ambiguous text untouched."""
    lines = body.splitlines()
    index, fenced = 0, False
    while index < len(lines):
        line = lines[index]
        if line.lstrip().startswith(("~~~", chr(96) * 3)):
            fenced = not fenced
        if fenced or "|" not in line:
            paragraph = doc.add_paragraph(line)
            if (not fenced and len(line) <= 95 and not line.rstrip().endswith((".", ";", ","))
                    and re.match(r"(?i)^\s*(?:part\s+\w+\b|\d+(?:\.\d+)*[.)]?\s+[^\W\d_])", line)):
                paragraph.paragraph_format.keep_with_next = True
            index += 1
            continue
        end = index + 1
        while end < len(lines) and "|" in lines[end]:
            end += 1
        lead = next((s.strip() for s in reversed(lines[max(0, index-2):index]) if s.strip()), "")
        caption = re.search(r"(?i)^Table\s+\d+\s*[.:\-–—]\s*\S|\b(?:following (?:table|criteria|matrix|"
                            r"comparison|columns)|this table|table below)\b", lead)
        # A restriction on the contents of a table need not prohibit the table itself.
        literal = re.search(r"(?i)\b(?:(?:not|never) (?:use|format|render|convert|create|make) "
                            r"(?:[^.!?]{0,50} (?:as|into) )?(?:a |the )?table|"
                            r"(?:remain|keep|preserve) (?:as )?(?:plain|pipe-delimited) text)\b", lead)
        block = lines[index:end]
        index = end
        rows = [[v.strip() for v in row.strip().split("|")] for row in block]
        # Strip outer delimiters only for a uniformly framed block. A trailing
        # delimiter in an unframed form may instead represent an empty cell.
        framed = all(not r[0] and not r[-1] for r in rows)
        if framed:
            rows = [r[1:-1] for r in rows]
        width = len(rows[0])
        rule = len(rows) >= 3 and all(re.fullmatch(r":?-{3,}:?", v) for v in rows[1])
        plain = width >= 3 and all(" |" in row for row in block)
        # Require a numbered caption or repeated padding for ambiguous two-column lists.
        padded = r"\S[ \t]{2,}\|[ \t]+\S"
        pair = (width == 2 and len(rows) >= 3 and all(" | " in row for row in block)
                and (caption or (re.search(padded, block[0]) and any(re.search(padded, s) for s in block[1:]))))
        if (literal or len(rows) < 2 or not 2 <= width <= 12 or not all(rows[0]) or not (rule or plain or pair)
                or any(len(row) != width for row in rows) or any(r"\|" in line for line in block)):
            for line in block:
                doc.add_paragraph(line)
            continue
        if rule:
            del rows[1]
        from docx.oxml import OxmlElement

        table = doc.add_table(rows=len(rows), cols=width, style="Table Grid")
        for n, (row, values) in enumerate(zip(table.rows, rows, strict=True)):
            props = row._tr.get_or_add_trPr()
            props.append(OxmlElement("w:cantSplit"))
            if n == 0:
                props.append(OxmlElement("w:tblHeader"))
            for cell, value in zip(row.cells, values, strict=True):
                if n == 0:
                    cell.paragraphs[0].paragraph_format.keep_with_next = True
                cell.paragraphs[0].add_run(value).bold = n == 0


def _format_document(doc, style):
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn
    from docx.shared import Pt
    from docx.text.parfmt import ParagraphFormat

    if not isinstance(style, dict) or not style or style.keys() - {"font", "size_pt", "line_spacing"}:
        raise ValueError("invalid document style")
    if "font" in style and (not isinstance(style["font"], str)
                            or not re.fullmatch(r"[^\W_](?:[\w .-]{0,62}\w)?", style["font"])):
        raise ValueError("invalid document style")
    for key, low, high, scale in (("size_pt", 6, 72, 2), ("line_spacing", 1, 3, 20)):
        if key in style:
            value = style[key]
            if type(value) not in (int, float) or not low <= value <= high or value * scale % 1:
                raise ValueError("invalid document style")
    styles = [doc.styles[name] for name in ("Normal", "Table Grid")]
    if "line_spacing" in style:
        for item in styles:
            item.paragraph_format.line_spacing = style["line_spacing"]
        for paragraph in doc.element.body.xpath(".//w:p"):
            ParagraphFormat(paragraph).line_spacing = style["line_spacing"]
    if "font" not in style and "size_pt" not in style:
        return
    properties = doc.styles.element.xpath("./w:docDefaults/w:rPrDefault/w:rPr")
    properties.extend(item.element.get_or_add_rPr() for item in styles)
    properties.extend(run.get_or_add_rPr() for run in doc.element.body.xpath(".//w:r"))
    for props in properties:
        if "font" in style:
            fonts = props.get_or_add_rFonts()
            fonts.attrib.clear()  # Theme keys take precedence over explicit names.
            for script in ("ascii", "hAnsi", "eastAsia", "cs"):
                fonts.set(qn("w:" + script), style["font"])
        if "size_pt" in style:
            size = props.get_or_add_sz()
            size.val = Pt(style["size_pt"])
            complex_size = props.find(qn("w:szCs"))
            if complex_size is None:
                complex_size = OxmlElement("w:szCs")
                size.addnext(complex_size)
            complex_size.set(qn("w:val"), size.get(qn("w:val")))


def _slide_text(shape, text, *, max_size, title=False, cover=False):
    """Preserve authored text. The default slide master adds a second list marker."""
    from pptx.dml.color import RGBColor
    from pptx.enum.text import MSO_ANCHOR, PP_ALIGN
    from pptx.oxml.xmlchemy import OxmlElement
    from pptx.util import Pt

    shape.text = text
    frame = shape.text_frame
    frame.vertical_anchor = MSO_ANCHOR.MIDDLE if title else MSO_ANCHOR.TOP
    width = shape.width.pt - frame.margin_left.pt - frame.margin_right.pt - (0 if title else 28)
    height = shape.height.pt - frame.margin_top.pt - frame.margin_bottom.pt
    # Estimate wrapping without requiring installed font files. Reserve room for
    # bullets, wide glyphs and line leading. Count intentional blank lines too.
    lines = ["".join("xx" if east_asian_width(c) in "WF" else c for c in line)
             for line in text.replace("\v", "\n").split("\n")]
    minimum = 16 if title else 14
    for size in range(max_size, minimum - 1, -2):
        columns = int(width / (0.58 * size))
        rows = sum(max(1, len(wrap(line, width=columns))) for line in lines)
        if rows * size * 1.3 <= height:
            break
    frame.word_wrap = True
    for paragraph in frame.paragraphs:
        props = paragraph._p.get_or_add_pPr()
        props.set("marL", "0")
        props.set("indent", "0")
        props.insert_element_before(OxmlElement("a:buNone"), "a:tabLst", "a:defRPr", "a:extLst")
        paragraph.alignment = PP_ALIGN.LEFT
        heading = paragraph.text.rstrip().endswith(":") and len(paragraph.text) <= 80
        paragraph.font.name = "Calibri"
        paragraph.font.bold = title or heading
        accent = "94E4D7" if cover else "09695F"
        ink = "FFFFFF" if cover else "162E46"
        paragraph.font.color.rgb = RGBColor.from_string(accent if heading or (title and cover) else ink)
        paragraph.font.size = Pt(size)
        paragraph.space_before = Pt(0)
        paragraph.space_after = Pt(0)
    return size


def chart_values(spec, books):
    """Resolve only the author's own numeric columns. No paths, formulas or external links."""
    from openpyxl.utils import column_index_from_string

    error = calculation.CalculationError(
        'A chart needs one saved fill_to sheet, a distinct category column x and 1–3 numeric columns y.')
    if (not isinstance(spec, dict) or set(spec) != {"sheet", "x", "y"}
            or not isinstance(spec["sheet"], str) or not isinstance(spec["y"], list)
            or not 1 <= len(spec["y"]) <= 3):
        raise error
    cols = [spec["x"], *spec["y"]]
    if not all(isinstance(k, str) and re.fullmatch("[A-Za-z]{1,3}", k) for k in cols):
        raise error
    indices = [column_index_from_string(k) - 1 for k in cols]
    matches = [s[spec["sheet"]] for s in books.values() if spec["sheet"] in s]
    if len(matches) != 1 or len(set(indices)) != len(indices) or not 3 <= len(matches[0]) <= 251:
        raise error
    rows = matches[0]
    if any(max(indices) >= len(row) for row in rows):
        raise error
    headers = tuple(rows[0][j] for j in indices)
    labels = tuple(str(int(v)) if type(v) is float and v.is_integer() else str(v)
                   for v in (row[indices[0]] for row in rows[1:]) if v is not None)

    def literal(s, heading=False):
        if not isinstance(s, str) or not s.strip() or len(s) > 100:
            return False
        # Only allow a plain caption after a colon, never a workbook link or URI.
        if heading and re.fullmatch(r"[A-Za-z]+: +[^\W\d_][\w ()%,-]*", s):
            return not re.match(r"(?i)(?:https?|ftps?|file|mailto|internal|external|data|javascript|smb|tel):", s)
        return not re.search(r"(?i)^\s*(?:[=+@]|[a-z]+:|[\\/])", s)

    if (not all(literal(s, True) for s in headers) or not all(literal(s) for s in labels)
            or len(set(headers)) != len(headers) or len(labels) != len(rows) - 1):
        raise error
    seen = {}
    for i, label in enumerate(labels, 2):
        if label in seen:
            col = spec["x"].upper()
            raise calculation.CalculationError(
                f"The chart category repeats in {col}{seen[label]} and {col}{i}. "
                "Check the saved series before plotting. Use a distinct category per row.")
        seen[label] = i
    values = tuple(tuple(row[j] for row in rows[1:]) for j in indices[1:])
    if not all(type(n) in (int, float) and math.isfinite(n) for col in values for n in col):
        raise error
    return headers, labels, values


def _line_chart(slide, data):
    from pptx.chart.data import CategoryChartData
    from pptx.enum.chart import XL_CHART_TYPE, XL_LEGEND_POSITION
    from pptx.util import Inches, Pt

    headers, labels, series = data
    source = CategoryChartData()
    source.categories = labels
    for name, values in zip(headers[1:], series, strict=True):
        source.add_series(name, values)
    plot = slide.shapes.add_chart(XL_CHART_TYPE.LINE, Inches(5.98), Inches(1.62), Inches(6.94),
                                  Inches(5.39), source).chart
    plot.has_legend = True
    plot.legend.position = XL_LEGEND_POSITION.BOTTOM
    plot.legend.include_in_layout = False
    plot.legend.font.size = Pt(13)
    plot.category_axis.tick_labels.font.size = Pt(11)
    plot.category_axis.has_title = True
    caption = plot.category_axis.axis_title.text_frame
    caption.text = headers[0]
    caption.paragraphs[0].font.size = Pt(12)
    plot.value_axis.tick_labels.font.size = Pt(12)
    plot.value_axis.has_major_gridlines = True


def render(name, body, *, results=None, style=None, calculated_books=None):
    if not valid_name(name):
        raise ValueError("invalid output filename")
    suffix = Path(name).suffix.lower()
    if style is not None and suffix != ".docx":
        raise ValueError("invalid document style")
    buf = BytesIO()
    if suffix == ".xlsx":
        from openpyxl import Workbook
        from openpyxl.utils.exceptions import IllegalCharacterError
        if not isinstance(body, dict) or not body:
            raise ValueError("expected worksheets")
        book = Workbook()
        book.remove(book.active)
        calculate = any(calculated_sheet(s) for s in body.values())
        cells = 0
        for title, spec in body.items():
            options = spec if isinstance(spec, dict) and "0" not in spec else {}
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
                if "result" in options or isinstance(row, _QueryRow):
                    for j, value in enumerate(row, 1):
                        if isinstance(value, str):
                            sheet.cell(row_number, j).data_type = "s"
            _format_sheet(sheet, rows, options, calculate=calculate)
        book.save(buf)
        if calculate:
            seeds = {k: len(v["rows"]) for k, v in body.items() if calculated_sheet(v)}
            return calculation.cache_results(book, buf, seeds)
    elif suffix == ".pptx":
        from pptx import Presentation
        from pptx.dml.color import RGBColor
        from pptx.util import Inches

        if not isinstance(body, list) or not body:
            raise ValueError("expected slides")
        deck = Presentation()
        deck.slide_width = Inches(13 + 1/3)
        for index, item in enumerate(body):
            if not isinstance(item, dict) or not isinstance(item.get("title"), str):
                raise ValueError("expected slides")
            text = item.get("text")
            if isinstance(text, list) and text and all(isinstance(s, str) for s in text):
                text = "\n".join(text)
            if not isinstance(text, str):
                raise ValueError("expected slides")
            chart = chart_values(item["chart"], calculated_books or {}) if "chart" in item else None
            cover = index == 0 and not chart
            slide = deck.slides.add_slide(deck.slide_layouts[1])
            if cover:
                slide.background.fill.solid()
                slide.background.fill.fore_color.rgb = RGBColor.from_string("142E48")
            heading, content = slide.shapes.title, slide.placeholders[1]
            heading.left = content.left = Inches(0.58)
            heading.top = Inches(0.24)
            heading.height = Inches(1.54 if cover else 1.15)
            heading.width = Inches(12.15)
            content.top = Inches(1.98 if cover else 1.58)
            content.height = Inches(7.14) - content.top
            content.width = Inches(5.13) if chart else heading.width
            title_size = _slide_text(heading, item["title"], max_size=44, title=True, cover=cover)
            _slide_text(content, text, max_size=min(32, title_size - 2), cover=cover)
            if chart:
                _line_chart(slide, chart)
        deck.save(buf)
    elif not isinstance(body, str) or not body.strip():
        raise ValueError("expected document text")
    elif suffix == ".docx":
        from docx import Document
        doc = Document()
        _document_body(doc, body)
        if style is not None:
            _format_document(doc, style)
        doc.save(buf)
    elif suffix == ".pdf":
        from reportlab.lib.styles import getSampleStyleSheet
        from reportlab.platypus import Paragraph, SimpleDocTemplate
        styles = getSampleStyleSheet()
        SimpleDocTemplate(buf).build([Paragraph(escape(line), styles["BodyText"]) for line in body.splitlines()])
    else:
        return body.encode()
    return buf.getvalue()
