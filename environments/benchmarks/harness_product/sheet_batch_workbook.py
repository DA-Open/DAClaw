"""Bounded workbook observations and loss-minimizing OOXML cell edits."""

from collections import defaultdict
from graphlib import CycleError, TopologicalSorter
from io import BytesIO
from itertools import islice
import json
import math
from pathlib import PurePosixPath
import posixpath
import re
from zipfile import ZipFile

from lxml import etree
from openpyxl import load_workbook
from openpyxl.cell.read_only import ReadOnlyCell
from openpyxl.worksheet._reader import WorkSheetParser
from openpyxl.formula import Tokenizer
from openpyxl.formula.tokenizer import Token, TokenizerError
from openpyxl.formula.translate import Translator, TranslatorError
from openpyxl.utils.cell import coordinate_to_tuple, get_column_letter, range_boundaries

from harness.tools.formula_workbook import _FUNCTIONS, _OPERATORS, _formula_syntax

_MAIN = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
_OFFICE_RELS = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
_PACKAGE_RELS = "{http://schemas.openxmlformats.org/package/2006/relationships}"
_XML = "{http://www.w3.org/XML/1998/namespace}"
_COORD = re.compile(r"[A-Z]{1,3}[1-9][0-9]{0,6}")
_REFERENCE = re.compile(r"\$?[A-Z]{1,3}\$?[1-9][0-9]{0,6}", re.I)
_EXTERNAL_REFERENCE = re.compile(r"\[[^\[\]]+\][^!,()+*/]*!")
_MAX_AREA = 400_000
_MAX_EDITS = 180
_MAX_READ = 180
_MAX_FIND = 4_000
_MAX_OBSERVATION = 3_900
_ACTIVE_PARTS = ("externallinks/", "vbaproject", "xl/embeddings/", "xl/activex/", "xl/connections",
                 "xl/querytables/", "xl/macrosheets/")
_ADDITIONAL_FUNCTIONS = {
    "ABS", "ACCRINT", "AVERAGEIF", "AVERAGEIFS", "CEILING", "CHOOSE", "COUNT", "COUNTA", "COUNTBLANK",
    "COUNTIF", "COUNTIFS", "DATE", "DATEDIF", "DAY", "DB", "DDB", "DAYS", "EDATE", "EOMONTH",
    "EXACT", "FIND", "FLOOR", "HLOOKUP", "IFNA", "IFS", "INDEX", "INT", "ISBLANK", "ISERROR", "ISNA",
    "ISNUMBER", "ISTEXT", "LEFT", "LEN", "LN", "LOG", "LOG10", "LOOKUP", "MATCH", "MEDIAN", "MID",
    "MIRR", "MOD", "MONTH", "NETWORKDAYS", "N", "NPER", "NUMBERVALUE", "POWER", "PRODUCT", "PROPER",
    "RATE", "REPLACE", "RIGHT", "ROW", "ROWS", "COLUMN", "COLUMNS", "SEARCH", "SIGN", "SQRT",
    "SUBSTITUTE", "SUBTOTAL", "TEXT", "TRIM", "TRUNC", "UPPER", "LOWER", "VALUE", "VLOOKUP", "WORKDAY",
    "XIRR", "XLOOKUP", "XMATCH", "XNPV", "YEAR", "YEARFRAC",
}
FUNCTIONS = frozenset(_FUNCTIONS) | _ADDITIONAL_FUNCTIONS


def _xml(payload):
    root = etree.fromstring(payload, parser=etree.XMLParser(resolve_entities=False, load_dtd=False, no_network=True))
    if root.getroottree().docinfo.doctype:
        raise ValueError("workbook XML must not contain a document type")
    return root


def check_package(archive):
    parts = archive.infolist()
    names = [item.filename for item in parts]
    if (len(parts) > 256 or len(set(names)) != len(names) or
            sum(item.file_size for item in parts) > 96_000_000 or
            any(item.file_size > 16_000_000 or item.flag_bits & 1 for item in parts)):
        raise ValueError("unsupported workbook package size or structure")
    for name in names:
        if (PurePosixPath(name).is_absolute() or ".." in PurePosixPath(name).parts or "\\" in name
                or any(marker in name.casefold() for marker in _ACTIVE_PARTS)):
            raise ValueError("the workbook contains active content or external workbook connections")
        if name.endswith(".rels"):
            relationships = _xml(archive.read(name))
            for relation in relationships:
                if (relation.get("TargetMode", "").casefold() == "external"
                        and not relation.get("Type", "").endswith("/hyperlink")):
                    raise ValueError("only passive source hyperlinks are allowed in the workbook")


def _sheet_parts(archive):
    workbook = _xml(archive.read("xl/workbook.xml"))
    relationships = _xml(archive.read("xl/_rels/workbook.xml.rels"))
    targets = {link.get("Id"): link.get("Target") for link in relationships.findall(_PACKAGE_RELS + "Relationship")
               if link.get("Type", "").endswith("/worksheet")}
    sheets = {}
    for sheet in workbook.findall(f"{_MAIN}sheets/{_MAIN}sheet"):
        target = targets.get(sheet.get(_OFFICE_RELS + "id"))
        if not target or sheet.get("state", "visible") != "visible":
            continue
        part = posixpath.normpath(target.lstrip("/") if target.startswith("/") else "xl/" + target)
        if not part.startswith("xl/worksheets/") or part not in archive.namelist():
            raise ValueError("invalid workbook worksheet target")
        sheets[sheet.get("name")] = part
    return sheets


def _coordinate(value):
    if not isinstance(value, str) or not _COORD.fullmatch(value.upper()):
        raise ValueError("expected an A1 cell address")
    row, column = coordinate_to_tuple(value.upper())
    if not 1 <= row <= 1_048_576 or not 1 <= column <= 16_384:
        raise ValueError("cell address is outside Excel bounds")
    return row, column


def _bounds(address, limit):
    if not isinstance(address, str) or len(address) > 25:
        raise ValueError("expected a bounded A1 range")
    endpoints = address.split(":")
    if len(endpoints) not in (1, 2):
        raise ValueError("expected a bounded A1 range")
    top, left = _coordinate(endpoints[0])
    bottom, right = _coordinate(endpoints[-1])
    if top > bottom or left > right or (bottom - top + 1) * (right - left + 1) > limit:
        raise ValueError(f"use an ordered range of at most {limit} cells")
    return left, top, right, bottom


def _in_range(position, bounds):
    row, column = position
    left, top, right, bottom = bounds
    return top <= row <= bottom and left <= column <= right


def _review_formula(tokens, ranges):
    tokens = [t for t in tokens if t.type != Token.WSPACE]
    if not any(t.type == Token.FUNC for t in tokens):
        if (len(tokens) == 3 and tokens[1].value == "/" and tokens[2].subtype == Token.NUMBER
                and tokens[2].value == "0"):
            raise ValueError("division by zero: check the denominator")
        # A multi-cell reference in scalar arithmetic can use implicit intersection.
        return ranges.values() if all(":" not in ref for ref in ranges) else ()

    # Standalone calls with simple arguments only. Nested expressions may guard errors.
    if (tokens[0].type != Token.FUNC or any(t.type != Token.OPERAND for t in tokens[1:-1:2])
            or any(t.type != Token.SEP for t in tokens[2:-1:2])):
        return ()
    name = tokens[0].value[:-1].upper().removeprefix("_XLFN.")
    if name in {"SUM", "AVERAGE", "MIN", "MAX", "PRODUCT"}:
        return ranges.values()
    args = tokens[1:-1:2]
    if name in {"ROUND", "ROUNDUP", "ROUNDDOWN", "IFERROR"} and len(args) != 2:
        raise ValueError(f"{name} needs two arguments")
    if name in {"VLOOKUP", "HLOOKUP"}:
        if len(args) not in (3, 4):
            raise ValueError(f"{name} needs three or four arguments")
        if args[1].subtype == Token.RANGE and args[2].subtype == Token.NUMBER and args[2].value.isdigit():
            _, (left, top, right, bottom) = ranges[args[1].value]
            axis, size = ("column", right - left + 1) if name == "VLOOKUP" else ("row", bottom - top + 1)
            if not 1 <= int(args[2].value) <= size:
                raise ValueError(f"{name} {axis} index is outside its table (1 to {size})")
    if name in {"SUMIFS", "AVERAGEIFS", "COUNTIFS"}:
        offset = int(name != "COUNTIFS")
        if len(args) < offset + 2 or (len(args) - offset) % 2:
            raise ValueError(f"{name} needs paired criteria range and criterion arguments")
        sizes = set()
        for arg in args[:offset] + args[offset::2]:
            if arg.subtype == Token.RANGE:
                _, (left, top, right, bottom) = ranges[arg.value]
                sizes.add((right - left, bottom - top))
        if len(sizes) > 1:
            raise ValueError(f"{name} ranges must have the same size")
    return ()


class _FormulaIssue(ValueError):
    def __init__(self, message, targets):
        super().__init__(message)
        self.targets = targets


def _check_cycles(formulas):
    graph = TopologicalSorter()
    for (sheet, _, _), (label, ranges) in formulas.items():
        for source, area in ranges:
            for (name, r, c), (other, _) in formulas.items():
                if (source or sheet) == name and _in_range((r, c), area):
                    graph.add(label, other)
    try:
        graph.prepare()
    except CycleError as exc:
        loop = exc.args[1]
        targets = {(name, _cell_name(row, col)) for (name, row, col), (label, _) in formulas.items()
                   if label in loop}
        raise _FormulaIssue(f"{loop[0]}: circular reference. Check ranges and resend all edits.", targets) from None


def _parse_formula(value, sheets):
    if not isinstance(value, str) or not 2 <= len(value) <= 512 or not value.startswith("="):
        raise ValueError("expected an Excel formula beginning with =")
    if any(ord(char) < 32 for char in value):
        raise ValueError("formulas must fit on one line")
    try:
        tokens = Tokenizer(value).items
        _formula_syntax(tokens)
    except (TokenizerError, IndexError) as exc:
        raise ValueError("invalid Excel formula structure") from exc
    ranges = {}
    for token in tokens:
        kind = (token.type, token.subtype)
        if kind == (Token.OPERAND, Token.RANGE):
            sheet, ref = None, token.value
            if "!" in ref:
                sheet, ref = ref.rsplit("!", 1)
                if sheet.startswith("'") and sheet.endswith("'"):
                    sheet = sheet[1:-1].replace("''", "'")
                sheet = sheet.casefold()
                if sheet not in sheets:
                    raise ValueError("formulas may refer only to visible input worksheets")
            if not all(_REFERENCE.fullmatch(end) for end in ref.split(":")):
                raise ValueError("use direct internal cell references or ranges")
            ranges[token.value] = sheet, _bounds(ref.replace("$", ""), _MAX_AREA)
        elif kind == (Token.OPERAND, Token.ERROR) and token.value == "#REF!":
            raise ValueError("replace the broken #REF! reference with an internal cell or range")
        elif kind == (Token.FUNC, Token.OPEN):
            name = token.value[:-1].upper().removeprefix("_XLFN.")
            if name not in FUNCTIONS:
                raise ValueError("formula uses an unsupported function")
        elif token.type in {Token.OP_IN, Token.OP_PRE, Token.OP_POST}:
            if token.value not in _OPERATORS | {"&"}:
                raise ValueError("formula uses an unsupported operator")
        elif token.type not in {Token.PAREN, Token.WSPACE} and kind not in {
            (Token.FUNC, Token.CLOSE), (Token.SEP, Token.ARG), (Token.OPERAND, Token.NUMBER),
            (Token.OPERAND, Token.TEXT), (Token.OPERAND, Token.LOGICAL),
        }:
            raise ValueError("external, executable and array expressions cannot be written")
    return tokens, ranges


def _formula(value, sheets, *, review=False):
    tokens, ranges = _parse_formula(value, sheets)
    return _review_formula(tokens, ranges) if review else ()


def _signature(formula):
    return tuple((t.type, t.subtype, t.value if t.subtype == Token.TEXT else t.value.upper())
                 for t in Tokenizer(formula).items if t.type != Token.WSPACE)


def _scope_conflicts(instruction, area, shown, edits):
    """Check explicit, unconditional A1 constraints against a complete single-sheet observation."""
    text = instruction.strip().rstrip(".。")
    directive = re.split(r"(?<=\.)\s+|。", text)[-1]
    prior = text[:-len(directive)]
    if re.search(r'\b(if|unless|except|example|ignore|instead|otherwise|when|conditional|not|never|optional)\b'
                 r'|["“”\n]|如果|除非|例如|例外|不要|示例', prior, re.IGNORECASE):
        return {}
    directive = directive.lower()
    changes = {e["cell"].upper(): e for e in edits}
    address = r"[a-z]{1,3}[1-9][0-9]{0,6}"
    link = re.fullmatch(rf"({address}) must directly reference ({address})", directive)
    if link:
        output, source = (part.upper() for part in link.groups())
        edit = changes.get(output, {})
        try:
            position = _coordinate(source)
            if not _in_range(position, area) and source not in changes:
                return {}
            if (not edit.keys() & {"formula", "value", "clear"}
                    and (output in shown or not _in_range(_coordinate(output), area))):
                return {}
        except ValueError:
            return {}
        if "formula" in edit:
            # A direct reference is syntactic. Even guarded arguments count, quoted addresses do not.
            _, refs = _parse_formula(edit["formula"], {edit["sheet"].casefold()})
            if any(_in_range(position, bounds) for _, bounds in refs.values()):
                return {}
        return {output: "missing the required direct dependency"}

    span = rf"({address}(?::{address})?)"
    constraints = (
        ("only", rf"(?:edit only |only edit |仅编辑\s*){span}"),
        ("fill", rf"(?:fill every cell in |fill all cells in |填满\s*){span}"),
        ("blank", rf"(?:leave |保持\s*){span}(?: blank|\s*为空)"),
        ("keep", rf"(?:keep |leave |保持\s*){span}(?: unchanged|\s*不变)"),
        ("number", rf"(?:set |将\s*){span}(?: to |\s*设为\s*)(zero|-?\d{{1,15}})"),
    )
    for action, pattern in constraints:
        match = re.fullmatch(pattern, directive)
        if match:
            break
    else:
        return {}
    try:
        left, top, right, bottom = _bounds(match[1], _MAX_EDITS)
    except ValueError:
        return {}
    if not (_in_range((top, left), area) and _in_range((bottom, right), area)):
        return {}
    scope = {_cell_name(row, col) for row in range(top, bottom + 1) for col in range(left, right + 1)}
    conflicts = {}
    for cell in sorted(scope | changes.keys(), key=_coordinate):
        edit = changes.get(cell, {})
        before = shown.get(cell)
        after = None if edit.get("clear") else edit.get("formula", edit.get("value", before))
        changed = before != after or isinstance(before, bool) != isinstance(after, bool)
        if cell not in scope:
            if action == "only" and changed:
                conflicts[cell] = "outside the stated edit range"
        elif action == "fill" and after in (None, ""):
            conflicts[cell] = "still empty in a required range"
        elif action == "blank" and before is None and after is not None:
            conflicts[cell] = "occupied despite the blank requirement"
        elif action == "keep" and changed:
            conflicts[cell] = "changed despite the preservation requirement"
        elif (action == "number" and (after is None or type(after) in (float, int))
              and after != int(match[2].replace("zero", "0"))):
            conflicts[cell] = "inconsistent with the explicit numeric requirement"
    return conflicts


def _literal(value):
    if type(value) is bool:
        return "b", "1" if value else "0"
    if type(value) in (float, int) and abs(value) <= 1e15 and math.isfinite(value):
        return "n", str(value)
    if isinstance(value, str) and len(value) <= 512 and not any(ord(c) < 32 and c not in "\t\n" for c in value):
        if value.startswith(("=", "+", "-", "@")):
            raise ValueError("use a numeric literal or a validated formula instead of formula-like text")
        return "inlineStr", value
    raise ValueError("use a bounded text, numeric or boolean cell value")


def _hidden(attrs, size):
    return attrs.get("hidden", "").lower() in {"1", "true"} or float(attrs.get(size, 1)) == 0


def _display_value(raw):
    if raw is None or type(raw) in {str, int, bool}:
        return raw
    if isinstance(raw, float):
        return raw if math.isfinite(raw) else str(raw)
    return getattr(raw, "text", None) or str(raw)


def _visible_rows(ws, bounds=None):
    """Apply the same visibility rules to the sparse preview and bounded read/find requests."""
    with ws._get_source() as stream:
        # Read-only iter_rows pads gaps and drops row/column visibility. Use its sparse parser.
        parser = WorkSheetParser(stream, ws._shared_strings, epoch=ws.parent.epoch,
                                 date_formats=ws.parent._date_formats,
                                 timedelta_formats=ws.parent._timedelta_formats)
        hidden = set()
        scanned = 0
        for index, (number, row) in enumerate(islice(parser.parse(), 128 if bounds is None else None)):
            if index == 0:
                if getattr(parser, "sheet_format", None) and parser.sheet_format.zeroHeight:
                    return
                for dim in parser.column_dimensions.values():
                    if _hidden(dim, "width"):
                        hidden.update(range(max(1, int(dim["min"])), min(16384, int(dim["max"])) + 1))
            if bounds is not None:
                if number > bounds[3]:
                    break
                if number < bounds[1]:
                    continue
            scanned += len(row)
            if _hidden(parser.row_dimensions.get(str(number), {}), "ht"):
                if bounds is None and scanned >= 8192:
                    break
                continue
            cells = []
            for i, data in enumerate(row):
                if data["row"] != number or data["column"] in hidden:
                    continue
                if bounds is None:
                    if 16 <= i < len(row) - 4 and data["data_type"] != "f":
                        continue
                elif not bounds[0] <= data["column"] <= bounds[2]:
                    continue
                if data["value"] is None and (bounds is None or not data["style_id"]):
                    continue
                cell = ReadOnlyCell(ws, **data)
                if not cell.protection.hidden and cell.number_format != ";;;":
                    cells.append((i, cell))
            yield index, len(row), cells
            if bounds is None and scanned >= 8192:
                break


class WorkbookView:
    def __init__(self, raw):
        self.raw = raw
        with ZipFile(BytesIO(raw)) as archive:
            check_package(archive)
            self.sheets = _sheet_parts(archive)
        self.book = load_workbook(BytesIO(raw), read_only=True, keep_links=False)
        self.cached = None

    def close(self):
        self.book.close()
        if self.cached is not None:
            self.cached.close()

    def overview(self):
        return [{"sheet": name, "rows": self.book[name].max_row, "columns": self.book[name].max_column}
                for name in self.sheets]

    def preview_cells(self, sheet, *, text_limit=96):
        """Sample actual records, never expand a sparse worksheet to its declared rectangle."""
        if sheet not in self.sheets:
            raise ValueError("select a visible worksheet")
        ws = self.book[sheet]
        visible = {name.casefold() for name in self.sheets}
        samples = []
        for index, width, cells in _visible_rows(ws):
            interior_formula = False
            for i, cell in cells:
                interior = 16 <= i < width - 4
                if interior and interior_formula:
                    continue
                value = _display_value(cell.value)
                formula = cell.data_type == "f"
                if formula:
                    try:
                        _formula(value, visible)
                    except ValueError:
                        continue
                    if "://" in value:
                        continue
                    interior_formula |= interior
                if isinstance(value, str) and len(value) > (96 if formula else text_limit):
                    value = value[:95] + "…"
                header = index < 3 and (i < 6 or i == width - 1)
                samples.append(((not header, not (i == 0 or formula)), cell.coordinate, value))
        return [(address, value) for _, address, value in sorted(samples, key=lambda s: s[0])]

    def query(self, sheet, address, *, find=None):
        if not isinstance(sheet, str) or sheet not in self.sheets:
            raise ValueError("select a visible worksheet")
        if find is not None and (not isinstance(find, str) or not find.strip() or len(find) > 80):
            raise ValueError("supply a nonempty literal search string of at most 80 characters")
        left, top, right, bottom = _bounds(address, _MAX_FIND if find is not None else _MAX_READ)
        cells, omitted, size = [], False, 0
        bounds = {"min_row": top, "max_row": bottom, "min_col": left, "max_col": right}
        if find is None and self.cached is None:
            self.cached = load_workbook(BytesIO(self.raw), read_only=True, keep_links=False, data_only=True)
        # Keep cached values aligned by address when entire rows or columns are suppressed.
        cached = {c.coordinate: c.value for row in self.cached[sheet].iter_rows(**bounds)
                  for c in row if c.value is not None} if find is None else {}
        for _, _, row in _visible_rows(self.book[sheet], (left, top, right, bottom)):
            for _, cell in row:
                value = _display_value(cell.value)
                external = (cell.data_type == "f" and isinstance(value, str)
                            and ("://" in value or _EXTERNAL_REFERENCE.search(value)))
                if external:
                    value = "[external formula omitted]"
                if find is not None and find.casefold() not in str(value).casefold():
                    continue
                clipped = isinstance(value, str) and len(value) > 512
                detail = {"cell": cell.coordinate, "value": value[:512] if clipped else value, "format": cell.number_format,
                          "style": cell._style_id}
                if cell.data_type == "f" and not external and cell.coordinate in cached:
                    saved = _display_value(cached[cell.coordinate])
                    detail["cached_value"] = saved[:512] if isinstance(saved, str) else saved
                if clipped:
                    detail["value_truncated"] = True
                color = cell.font.color if cell.font else None
                if color is not None:
                    detail["font_color"] = {color.type: color.value}
                size += len(json.dumps(detail, ensure_ascii=False, separators=(",", ":"))) + 1
                if len(cells) == 48 or size > _MAX_OBSERVATION:
                    omitted = True
                    break
                cells.append(detail)
            if omitted:
                break
        return {"sheet": sheet, "range": address, "cells": cells, "more_matches_or_cells": omitted}

    def preview_layout(self, sample):
        """Return the certified review area and a separate, optional map of visible cell types."""
        if len(self.book.sheetnames) != 1 or len(self.sheets) != 1:
            return None, ""
        name, = self.sheets
        shown = sample.get(name, {})
        if not shown or any(isinstance(value, str) and value.endswith("…") for value in shown.values()):
            return None, ""
        with ZipFile(BytesIO(self.raw)) as archive:
            part = self.sheets[name]
            if archive.getinfo(part).file_size > 256_000:
                return None, ""
            doc = _xml(archive.read(part))
        dimension = doc.find(_MAIN + "dimension")
        if dimension is None or doc.find(_MAIN + "mergeCells") is not None:
            return None, ""
        try:
            area = _bounds(dimension.get("ref"), _MAX_FIND)
            if (any(fmt.get("zeroHeight", "").lower() in {"1", "true"} for fmt in doc.iter(_MAIN + "sheetFormatPr"))
                    or any(_hidden(c.attrib, "width") for c in doc.iter(_MAIN + "col"))
                    or any(_hidden(r.attrib, "ht") for r in doc.iter(_MAIN + "row"))
                    or any(f.get("ref") for f in doc.iter(_MAIN + "f"))):
                return None, ""
            records = list(doc.iter(_MAIN + "c"))
            addresses = {cell.get("r") for cell in records}
            if (len(records) != len(addresses) or not addresses.issuperset(shown)
                    or not all(_in_range(_coordinate(a), area) for a in addresses)):
                return None, ""
            # Styled blanks may be shown as empty, but must not activate additional edit checks.
            certified = area if len(records) == len(shown) else None
            left, top, right, bottom = area
            if not 1 < right - left + 1 <= 24 or bottom - top >= 48:
                return certified, ""
            formulas = set()
            for cell in records:
                address = cell.get("r")
                if address not in shown:
                    if len(cell) or cell.get("t", "n") != "n":
                        return None, ""
                    blank = ReadOnlyCell(self.book[name], *_coordinate(address), None, style_id=int(cell.get("s", 0)))
                    if blank.protection.hidden or blank.number_format == ";;;":
                        return None, ""
                elif cell.find(_MAIN + "f") is not None:
                    formulas.add(address)
        except (ValueError, IndexError):
            return None, ""
        if certified and not formulas and not any(isinstance(v, str) and v.startswith("=") for v in shown.values()):
            return certified, ""
        span = f"{get_column_letter(left)}:{get_column_letter(right)}"
        lines = [f"Row map {span} (v value, f formula, . blank). Task sets edit scope."]
        for row in range(top, bottom + 1):
            cells = (_cell_name(row, col) for col in range(left, right + 1))
            line = "".join("f" if a in formulas else "v" if a in shown else "." for a in cells)
            lines.append(f"{row} {line}")
        return certified, "\n".join(lines)

    def reviewed_copy(self, instruction, sample, edits):
        """Keep the fully validated bytes together with any optional correction request."""
        try:
            candidate = self.patched(edits, review=True)
        except _FormulaIssue as error:
            # Only an advisory failure passes the ordinary write and package checks.
            return self.patched(edits), str(error), error.targets
        issue = self._copy_issue(instruction, sample, edits)
        return candidate, f"{issue}. Correct and resend all edits." if issue else None, None

    def _copy_issue(self, instruction, sample, edits):
        """Check explicit, single-sheet copy requests only. Never infer a fill from layout."""
        match = re.fullmatch(
            r"(?:please )?(?:copy (?:the )?formula (?:from |in )?|[将把]\s*)"
            r"([A-Z]{1,3}[1-9][0-9]{0,6})(?: (?:to|into) |\s*的?公式复制到\s*)"
            r"([A-Z]{1,3}[1-9][0-9]{0,6}(?::[A-Z]{1,3}[1-9][0-9]{0,6})?)[.。]?",
            instruction.strip(), re.IGNORECASE,
        )
        if len(self.sheets) != 1 or not match:
            return None
        name, = self.sheets
        origin, target = (part.upper() for part in match.groups())
        formula = sample.get(name, {}).get(origin)
        if not isinstance(formula, str) or not formula.startswith("="):
            return None
        ws = self.book[name]
        anchor = ws[origin]
        if anchor.data_type != "f" or anchor.value != formula:
            return None
        try:
            left, top, right, bottom = _bounds(target, _MAX_EDITS)
            if ws.max_column is None or ws.max_row is None or right > ws.max_column or bottom > ws.max_row:
                return None
            translator = Translator(formula, origin=origin)
            expected = {}
            for row in range(top, bottom + 1):
                for col in range(left, right + 1):
                    address = _cell_name(row, col)
                    if address == origin:
                        continue
                    translated = translator.translate_formula(address)
                    _formula(translated, {name.casefold()})
                    expected[address] = _signature(translated)
        except (ValueError, IndexError, TranslatorError, TokenizerError):
            return None
        # Absence from a preview does not imply a blank. Only use an unambiguous empty rectangle.
        with ZipFile(BytesIO(self.raw)) as archive:
            doc = _xml(archive.read(self.sheets[name]))
        if (not expected or doc.find(_MAIN + "mergeCells") is not None
                or any(_hidden(col.attrib, "width") for col in doc.iter(_MAIN + "col"))
                or any(_hidden(row.attrib, "ht") for row in doc.iter(_MAIN + "row"))
                or any(c.get("r") in expected for c in doc.iter(_MAIN + "c"))
                or any(f.get("ref") for f in doc.iter(_MAIN + "f"))):
            return None
        pending = set(expected)
        for edit in edits:
            cell = edit["cell"].upper()
            if cell not in expected:
                return f"{cell} is outside the requested copy range"
            if "formula" not in edit or _signature(edit["formula"]) != expected[cell]:
                return f"{cell} does not follow the requested formula copy. Check relative and fixed references"
            pending.remove(cell)
        if pending:
            return f"{min(pending)} is missing from the requested copy range"
        return None

    def patched(self, edits, *, review=False):
        if not isinstance(edits, list) or not 1 <= len(edits) <= _MAX_EDITS:
            raise ValueError(f"provide one to {_MAX_EDITS} cell edits")
        grouped, targets = defaultdict(list), set()
        sheets = {name.casefold(): n for n, name in enumerate(self.sheets, 1)}
        formulas = {}
        for index, edit in enumerate(edits, 1):
            if (not isinstance(edit, dict) or not {"sheet", "cell"} <= edit.keys()
                    or edit.keys() - {"sheet", "cell", "formula", "value", "clear", "style_from"}):
                raise ValueError("use worksheet cell edits with a formula, value, clear or style_from")
            sheet, cell = edit["sheet"], edit["cell"]
            if not isinstance(sheet, str) or sheet not in self.sheets:
                raise ValueError("only visible worksheets may be edited")
            try:
                row, column = _coordinate(cell)
            except ValueError as exc:
                raise ValueError(f"edit {index}: {exc}. Correct and resend all edits.") from exc
            target = sheet, cell.upper()
            if target in targets:
                raise ValueError("each target cell may be edited only once")
            targets.add(target)
            operations = edit.keys() & {"formula", "value", "clear"}
            if len(operations) > 1 or (not operations and "style_from" not in edit):
                raise ValueError("choose at most one cell-content edit")
            if "formula" in edit:
                label = f"edit {index} ({cell.upper()} on visible sheet {sheets[sheet.casefold()]})"
                try:
                    refs = _formula(edit["formula"], sheets, review=review)
                except ValueError as exc:
                    raise _FormulaIssue(f"{label}: {exc}. Correct and resend all edits.",
                                        {(sheet.casefold(), cell.upper())}) from exc
                if refs:
                    formulas[sheet.casefold(), row, column] = label, refs
            if "value" in edit:
                _literal(edit["value"])
            if "clear" in edit and edit["clear"] is not True:
                raise ValueError("clear must be true when provided")
            if "style_from" in edit:
                source = edit["style_from"]
                if (not isinstance(source, dict) or set(source) != {"sheet", "cell"}
                        or not isinstance(source["sheet"], str) or source["sheet"] not in self.sheets):
                    raise ValueError("style_from must name a visible worksheet and a cell")
                _coordinate(source["cell"])
            grouped[sheet].append((row, column, edit))

        if formulas and not getattr(self.book.calculation, "iterate", False):
            _check_cycles(formulas)

        output = BytesIO()
        with ZipFile(BytesIO(self.raw)) as archive, ZipFile(output, "w") as target:
            required = set(grouped) | {edit["style_from"]["sheet"] for edit in edits if "style_from" in edit}
            documents = {name: _xml(archive.read(self.sheets[name])) for name in required}
            styles = {}
            for edit in edits:
                if "style_from" not in edit:
                    continue
                source = edit["style_from"]
                cell = documents[source["sheet"]].find(
                    f"{_MAIN}sheetData/{_MAIN}row/{_MAIN}c[@r='{source['cell'].upper()}']",
                )
                if cell is None:
                    raise ValueError("copy formatting from an existing worksheet cell")
                styles[(edit["sheet"], edit["cell"].upper())] = cell.get("s")
            replacements = {}
            for sheet, operations in grouped.items():
                document = documents[sheet]
                _edit_sheet(document, operations, sheet, styles)
                replacements[self.sheets[sheet]] = etree.tostring(document, encoding="UTF-8", xml_declaration=True)
            for info in archive.infolist():
                payload = replacements[info.filename] if info.filename in replacements else archive.read(info)
                target.writestr(info, payload)
        return output.getvalue()


def _edit_sheet(document, operations, sheet, styles):
    if document.find(_MAIN + "sheetProtection") is not None:
        raise ValueError("protected worksheets cannot be edited")
    dimension = document.find(_MAIN + "dimension")
    if dimension is None:
        raise ValueError("worksheet does not declare used bounds")
    left, top, right, bottom = _bounds(dimension.get("ref"), 1_048_576 * 16_384)
    # Verified sanitization can remove a last row or column of answer cells.
    editable = (max(1, left - 12), max(1, top - 40), right + 12, bottom + 40)
    data = document.find(_MAIN + "sheetData")
    if data is None:
        raise ValueError("worksheet data is missing")
    rows = {int(row.get("r")): row for row in data.findall(_MAIN + "row")}
    cells = {cell.get("r"): cell for row in rows.values() for cell in row.findall(_MAIN + "c")}
    merge_ranges = [_bounds(item.get("ref"), 1_048_576 * 16_384)
                    for item in document.findall(f"{_MAIN}mergeCells/{_MAIN}mergeCell")]
    formula_ranges, shared = [], defaultdict(list)
    for address, cell in cells.items():
        formula = cell.find(_MAIN + "f")
        if formula is None:
            continue
        kind = formula.get("t")
        if kind in {"array", "dataTable"} and formula.get("ref"):
            formula_ranges.append(_bounds(formula.get("ref"), 1_048_576 * 16_384))
        if kind == "shared":
            shared[formula.get("si")].append((address, formula))
    for row, column, edit in operations:
        coordinate = _cell_name(row, column)
        if not _in_range((row, column), editable) or any(_in_range((row, column), area) for area in formula_ranges):
            raise ValueError("edit too far from the used area or within a protected formula range")
        if any(_in_range((row, column), area) and (row, column) != (area[1], area[0]) for area in merge_ranges):
            raise ValueError("edit touches a covered merged cell")
        cell = cells.get(coordinate)
        existing_formula = cell.find(_MAIN + "f") if cell is not None else None
        if (existing_formula is not None and existing_formula.get("t") == "shared"
                and edit.keys() & {"formula", "value", "clear"}):
            _expand_shared(shared.pop(existing_formula.get("si"), ()))
        if cell is None:
            if row not in rows:
                rows[row] = _ordered_element(data, "row", {"r": str(row)}, row, lambda item: int(item.get("r")))
            cell = _ordered_element(rows[row], "c", {"r": coordinate}, column,
                                    lambda item: _coordinate(item.get("r"))[1])
            left, top = min(left, column), min(top, row)
            right, bottom = max(right, column), max(bottom, row)
        if "style_from" in edit:
            style = styles[(sheet, coordinate)]
            if style is None:
                cell.attrib.pop("s", None)
            else:
                cell.set("s", style)
        if edit.keys() & {"formula", "value", "clear"}:
            _write(cell, edit)
    first, last = _cell_name(top, left), _cell_name(bottom, right)
    dimension.set("ref", first if first == last else f"{first}:{last}")


def _cell_name(row, column):
    return f"{get_column_letter(column)}{row}"


def _ordered_element(parent, tag, attrs, key, rank):
    new = etree.Element(_MAIN + tag, attrib=attrs)
    for index, child in enumerate(parent):
        if child.tag != new.tag or rank(child) > key:
            parent.insert(index, new)
            return new
    parent.append(new)
    return new


def _expand_shared(group):
    anchor = next(((address, item.text) for address, item in group if item.text), None)
    if anchor is None:
        raise ValueError("shared formula group has no readable anchor")
    origin, formula = anchor
    for address, item in group:
        try:
            expression = Translator("=" + formula, origin=origin).translate_formula(address)
        except (ValueError, IndexError, TokenizerError) as exc:
            raise ValueError("cannot safely translate the shared formula group") from exc
        item.text = expression[1:]
        for key in ("t", "si", "ref"):
            item.attrib.pop(key, None)


def _write(cell, edit):
    for child in list(cell):
        if child.tag in {_MAIN + "f", _MAIN + "v", _MAIN + "is"}:
            cell.remove(child)
    cell.attrib.pop("t", None)
    if "formula" in edit:
        formula = etree.Element(_MAIN + "f")
        formula.text = edit["formula"][1:]
        cell.insert(0, formula)
    elif "value" in edit:
        kind, value = _literal(edit["value"])
        cell.set("t", kind)
        if kind == "inlineStr":
            text = etree.Element(_MAIN + "is")
            content = etree.SubElement(text, _MAIN + "t")
            content.set(_XML + "space", "preserve")
            content.text = value
        else:
            text = etree.Element(_MAIN + "v")
            text.text = value
        cell.insert(0, text)
