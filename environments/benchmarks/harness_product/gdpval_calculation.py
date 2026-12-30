"""Fill one authored worksheet row and cache only bounded, local Excel expressions."""
from io import BytesIO
import math
import re
from zipfile import ZipFile


class CalculationError(ValueError):
    """A bounded diagnostic for a rejected draft, without library or host details."""


def has_formula(rows):
    return isinstance(rows, list) and any(isinstance(v, str) and v.startswith("=")
                                          for row in rows if isinstance(row, list) for v in row)


def repeated_steps(sheet, values):
    """Check evaluated time coordinates. Neither a literal nor a valid formula implies movement."""
    from openpyxl.utils import get_column_letter

    start = len(sheet["rows"])
    if start >= len(values):
        return []
    steps = []
    for j, header in enumerate(values[0]):
        if not re.search(r"(?i)\b(?:step|day|week|month|quarter|year|period|age|cycle)\b",
                         str(header).replace("_", " ")):
            continue
        tail = [r[j] for r in values[start - 1:] if j < len(r)]
        if (len(tail) == len(values) - start + 1 and all(type(v) in (int, float) for v in tail)
                and min(tail) == max(tail)):
            col = get_column_letter(j + 1)
            steps.append(f"{col}{start}:{col}{len(values)}")
    return steps[:4]


def depends_on_saved_sheets(saved, additions):
    """Infer an extension only when a replacement would lose every named dependency."""
    from openpyxl.formula.tokenizer import Tokenizer, TokenizerError

    previous = {name.casefold() for name in saved}
    incoming = {name.casefold() for name in additions}
    if not previous or previous & incoming:
        return False
    targets = set()
    for spec in additions.values():
        if not isinstance(spec, dict) or "fill_to" not in spec or not has_formula(spec.get("rows")):
            continue
        for row in spec["rows"]:
            if not isinstance(row, list):
                return False
            for value in row:
                if not isinstance(value, str) or not value.startswith("="):
                    continue
                try:
                    tokens = Tokenizer(value).items
                except (TokenizerError, IndexError):
                    return False
                for tok in tokens:
                    if tok.subtype == "RANGE" and "!" in tok.value:
                        name = tok.value.rsplit("!", 1)[0]
                        if name.startswith("'") and name.endswith("'"):
                            name = name[1:-1].replace("''", "'")
                        targets.add(name.casefold())
    return targets - incoming == previous


def edit_formulas(book, edits):
    """Change authored cells only. Render and validate the entire candidate before publishing."""
    from openpyxl.utils import coordinate_to_tuple

    error = CalculationError("Use edit_formulas with an existing calculated sheet and uppercase authored "
                             "cell addresses. Edit the source row of a fill, never a generated row or header.")
    if not isinstance(edits, dict) or not edits or not isinstance(book, dict):
        raise error
    revised = book.copy()
    for title, changes in edits.items():
        spec = book.get(title)
        if (not isinstance(spec, dict) or "fill_to" not in spec or not has_formula(spec.get("rows"))
                or not isinstance(changes, dict) or not changes):
            raise error
        rows = [r.copy() for r in spec["rows"]]
        for address, value in changes.items():
            if (not re.fullmatch(r"[A-Z]{1,3}[1-9]\d{0,3}", address) or not isinstance(value, str)
                    or not value.startswith("=") or not 2 <= len(value) <= 512):
                raise error
            i, j = coordinate_to_tuple(address)
            if not 2 <= i <= len(rows) or not 1 <= j <= len(rows[i - 1]):
                raise error
            rows[i - 1][j - 1] = value
        revised[title] = {**spec, "rows": rows}
    return revised


def _row_numbers(cell):
    """Resolve the zero-argument worksheet ROW function for the local evaluator only."""
    from openpyxl.formula import Tokenizer
    from openpyxl.formula.tokenizer import TokenizerError

    raw = cell.value
    if "ROW(" not in raw.upper():
        return raw
    if len(raw) > 512 or any(ord(c) < 32 for c in raw):
        raise ValueError("invalid formula")
    try:
        tokens = Tokenizer(raw).items
    except TokenizerError as exc:
        raise ValueError("invalid formula") from exc
    parts = []
    for tok in tokens:
        if tok.type == "WHITE-SPACE" and parts and parts[-1].upper() == "ROW(":
            continue
        if tok.type == "FUNC" and tok.subtype == "CLOSE" and parts and parts[-1].upper() == "ROW(":
            parts[-1] = f"({cell.row})"
        else:
            parts.append(tok.value)
    return "=" + "".join(parts)


def fill(rows, end):
    from openpyxl.formula.translate import Translator, TranslatorError
    from openpyxl.formula.tokenizer import TokenizerError
    from openpyxl.utils import get_column_letter

    if (not isinstance(rows, list) or len(rows) < 2 or type(end) is not int or not len(rows) <= end <= 4096
            or not all(isinstance(r, list) and r for r in rows) or len(rows[-1]) * end > 16_384):
        raise CalculationError("Use rectangular rows and an inclusive fill_to row (max 4096 rows, 16384 cells).")
    for i, row in enumerate(rows, 1):
        if len(row) != len(rows[0]):
            raise CalculationError(f"Row {i} has {len(row)} cells. Match all {len(rows[0])} header columns.")
    last = rows[-1]
    output = rows.copy()
    # A literal lookup may already contain every requested row. Never invent more data.
    if end == len(rows) and not has_formula(rows):
        return output
    try:
        formulas = {j: Translator(v, f"{get_column_letter(j+1)}{len(rows)}") for j, v in enumerate(last)
                    if isinstance(v, str) and v.startswith("=") and 2 <= len(v) <= 512}
        if not formulas:
            raise CalculationError("Omit fill_to on static rows. To extend a table, the final row needs "
                                   "an Excel formula (max 512 characters).")
        for delta in range(1, end - len(rows) + 1):
            row = last.copy()
            for j, expr in formulas.items():
                row[j] = expr.translate_formula(row_delta=delta)
            output.append(row)
    except (TokenizerError, TranslatorError, IndexError) as exc:
        raise CalculationError("Invalid formula or cell reference in the last row.") from exc
    return output


def _summed_ranges(tokens):
    """Find direct numeric arguments, not criteria or references inside expressions."""
    stack = []
    positions = set()
    for i, token in enumerate(tokens):
        if token.type == "FUNC" and token.subtype == "OPEN":
            stack.append([i])
        elif token.type == "SEP":
            stack[-1].append(i)
        elif token.type == "FUNC" and token.subtype == "CLOSE":
            edges = stack.pop()
            name = tokens[edges[0]].value[:-1].upper()
            if name == "SUMPRODUCT":
                args = range(len(edges))
            elif name in {"SUMIFS", "AVERAGEIFS"}:
                args = (0,)
            elif name in {"SUMIF", "AVERAGEIF"} and len(edges) in (2, 3):
                args = (2 if len(edges) == 3 else 0,)
            else:
                continue
            edges.append(i)
            for arg in args:
                first, last = edges[arg] + 1, edges[arg + 1] - 1
                while first < last and tokens[first].value == "(" and tokens[last].value == ")":
                    first, last = first + 1, last - 1
                if first == last and tokens[first].subtype == "RANGE":
                    positions.add(first)
    return positions


def _padded_lookup(tokens, index, functions, first, last, columns):
    """A bounded exact VLOOKUP may include empty rows after a populated table."""
    if (not functions or functions[-1] != "VLOOKUP" or not 1 <= first <= last <= 4096
            or index == 0 or tokens[index-1].value != ","):
        return False
    tail = [t.value.upper() for t in tokens[index+1:index+6]]
    return (len(tail) == 5 and tail[0] == tail[2] == "," and tail[4] == ")"
            and tail[3] in {"FALSE", "0"} and bool(re.fullmatch(r"[1-9]\d{0,4}", tail[1]))
            and int(tail[1]) <= columns)


def _check(cell, sheets, remaining, numeric_refs, seed, expression):
    from openpyxl.formula import Tokenizer
    from openpyxl.utils import range_boundaries
    from .sheet_batch_workbook import _formula

    _formula(expression, sheets)
    cost = 0
    tokens = [t for t in Tokenizer(expression).items if t.type != "WHITE-SPACE"]
    summed = _summed_ranges(tokens)
    functions = []
    for i, token in enumerate(tokens):
        if token.type == "FUNC":
            if token.subtype == "OPEN":
                functions.append(token.value[:-1].upper())
            else:
                functions.pop()
        if token.type == "OPERATOR-INFIX" and token.value == "&":
            raise ValueError("unbounded text")
        if token.subtype != "RANGE":
            continue
        title, _, ref = token.value.rpartition("!")
        target = title[1:-1].replace("''", "'") if title.startswith("'") else title
        worksheet, width, height = sheets[(target or cell.parent.title).casefold()]
        x, y, last, end = range_boundaries(ref.replace("$", ""))
        if (worksheet is cell.parent and (x, y) == (last, end) == (cell.column, cell.row)
                and not any(f in {"ROW", "COLUMN", "ROWS", "COLUMNS"} for f in functions)):
            raise CalculationError(f"{cell.coordinate}: circular formula refers to its own value.")
        if (x, y) != (last, end) and (not functions or functions[-1] not in {
                "SUM", "AVERAGE", "MIN", "MAX", "COUNT", "COUNTA", "COUNTBLANK", "PRODUCT", "MEDIAN",
                "SUMIF", "SUMIFS", "COUNTIF", "COUNTIFS", "AVERAGEIF", "AVERAGEIFS", "SUMPRODUCT",
                "INDEX", "MATCH", "VLOOKUP", "HLOOKUP", "LOOKUP", "XLOOKUP", "ROWS", "COLUMNS"}):
            raise CalculationError(f"{cell.coordinate}: use a range inside an aggregate or lookup.")
        cost += (last - x + 1) * (end - y + 1)
        # Preserve the authored range. A missing key still produces an Excel error, and all
        # referenced cells (including the blank tail) count towards the computation limit.
        if (last > width or y > height or
                (end > height and not _padded_lookup(tokens, i, functions, y, end, last - x + 1))):
            hint = f"The target sheet has {height} rows and {width} columns."
            if seed and cell.row > seed:
                from openpyxl.formula.translate import Translator
                offset = seed - cell.row
                start = Translator.translate_range(ref, offset, 0)
                if start != ref:
                    following = Translator.translate_range(ref, offset + 1, 0)
                    hint += (f" Filling {cell.column_letter}{seed} down on {cell.parent.title!r} moved "
                             f"{worksheet.title!r} references {start} -> {following} -> {ref}. "
                             "Use $ before fixed row numbers only. Keep varying series relative.")
            raise CalculationError(f"{cell.coordinate}: reference outside supplied rows or columns. {hint}")
        if cost > remaining:
            raise CalculationError("Reduce the number of referenced ranges.")
        if i in summed or functions and functions[-1] in {
                "SUM", "AVERAGE", "COUNT", "MIN", "MAX", "ISNUMBER", "PRODUCT", "MEDIAN"}:
            # Excel excludes numeric text in sums over references. Some offline engines coerce it.
            for row in worksheet.iter_rows(min_row=y, max_row=end, min_col=x, max_col=last):
                numeric_refs.update(row)
    return cost


def _check_number(cell, value):
    if isinstance(value, str) and re.fullmatch(r"[-+]?(?:\d+\.?\d*|\.\d+)(?:[Ee][-+]?\d+)?", value.strip()):
        raise CalculationError(f"{cell.coordinate}: numeric text in a numeric range. "
                               "Use numbers for quantities or keep identifiers outside the range.")


def _values(book, seeds):
    from formulas import ExcelModel
    from formulas.cell import Cell
    from formulas.tokens.operand import XlError
    from openpyxl.utils import quote_sheetname
    from openpyxl.utils.datetime import to_excel

    sheets = {sheet.title.casefold(): (sheet, sheet.max_column, sheet.max_row) for sheet in book}
    if sum(width * height for _, width, height in sheets.values()) > 16_384:
        raise CalculationError("Calculated workbook exceeds 16384 cells.")
    inputs, calculated = {}, {}
    numeric_refs = set()
    cost = 0
    for sheet in book:
        name = quote_sheetname(sheet.title)
        for row in sheet.rows:
            for cell in row:
                ref = f"{name}!{cell.coordinate}"
                if cell.data_type == "f":
                    try:
                        expression = _row_numbers(cell)
                        cost += _check(cell, sheets, 120_000 - cost, numeric_refs, seeds.get(sheet.title), expression)
                        key = Cell(ref, None).output
                    except CalculationError:
                        raise
                    except (ValueError, KeyError, IndexError) as exc:
                        raise CalculationError(f"{cell.coordinate}: use supported internal A1 formulas only.") from exc
                    if len(calculated) >= 4096:
                        raise CalculationError("Reduce the number of formulas.")
                    if key in calculated:
                        raise CalculationError("Use distinct sheet names and formula addresses.")
                    calculated[key] = cell
                    inputs[ref] = expression
                elif cell.data_type == "e":
                    raise CalculationError(f"{cell.coordinate}: resolve the worksheet error before filling.")
                elif cell.value is not None:
                    # Pass literals as arrays so SQL strings and Excel error lookalikes are never parsed.
                    inputs[ref] = [[to_excel(cell.value) if cell.is_date else cell.value]]
    for cell in numeric_refs:
        if cell.data_type == "s":
            _check_number(cell, cell.value)
    solution = ExcelModel().from_dict(inputs).calculate()
    cache = {}
    for key, cell in calculated.items():
        address = cell.coordinate
        if key not in solution:
            raise CalculationError(f"{address}: circular or unresolved formula.")
        value = solution[key].value[0, 0]
        if isinstance(value, XlError):
            raise CalculationError(f"{address}: formula returned {value}.")
        if hasattr(value, "item"):
            value = value.item()
        if cell in numeric_refs:
            _check_number(cell, value)
        if cell.number_format != "General" and type(value) not in (int, float):
            raise CalculationError(f"{address}: a formatted or totaled column requires numeric values.")
        if type(value) is bool:
            kind, text = "b", str(int(value))
        elif type(value) in (float, int) and math.isfinite(value):
            kind, text = "n", str(value)
        elif isinstance(value, str) and len(value) <= 32767 and cell.number_format == "General":
            kind, text = "str", value
        else:
            raise CalculationError(f"{address}: expected a finite scalar compatible with the column format.")
        cache.setdefault(cell.parent.path.lstrip("/"), {})[address] = kind, text
    return cache


def cache_results(book, source, seeds):
    """Add values to openpyxl's own XML. Never import or execute a supplied workbook."""
    from lxml import etree
    from openpyxl.xml.constants import SHEET_MAIN_NS

    try:
        cache = _values(book, seeds)
    except CalculationError:
        raise
    except ImportError as exc:
        raise CalculationError("Offline calculation requires the data extra. Use static rows or SQLite.") from exc
    except Exception as exc:
        raise CalculationError("Could not calculate workbook. Check formulas and internal sheet names.") from exc
    output = BytesIO()
    ns = "{" + SHEET_MAIN_NS + "}"
    with ZipFile(source) as src, ZipFile(output, "w") as dest:
        for part in src.infolist():
            data = src.read(part)
            if values := cache.pop(part.filename, None):
                root = etree.fromstring(data)
                for cell in root.iter(ns + "c"):
                    if cell.get("r") in values:
                        kind, value = values.pop(cell.get("r"))
                        cell.set("t", kind)
                        cell.find(ns + "v").text = value
                if values:
                    raise CalculationError("Calculated cells missing from saved sheet.")
                data = etree.tostring(root)
            dest.writestr(part, data)
    if cache:
        raise CalculationError("Calculated sheets missing from saved workbook.")
    return output.getvalue()
