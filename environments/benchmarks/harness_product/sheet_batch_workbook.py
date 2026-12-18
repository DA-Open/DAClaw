"""Bounded workbook observations and loss-minimizing OOXML cell edits."""

from collections import defaultdict
from io import BytesIO
import json
import math
from pathlib import PurePosixPath
import posixpath
import re
from zipfile import ZipFile

from lxml import etree
from openpyxl import load_workbook
from openpyxl.formula import Tokenizer
from openpyxl.formula.tokenizer import Token, TokenizerError
from openpyxl.formula.translate import Translator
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


def _formula(value, sheets):
    if not isinstance(value, str) or not 2 <= len(value) <= 512 or not value.startswith("="):
        raise ValueError("expected an Excel formula beginning with =")
    if any(ord(char) < 32 for char in value):
        raise ValueError("formulas must fit on one line")
    try:
        tokens = Tokenizer(value).items
        _formula_syntax(tokens)
    except (TokenizerError, IndexError) as exc:
        raise ValueError("invalid Excel formula structure") from exc
    for token in tokens:
        kind = (token.type, token.subtype)
        if kind == (Token.OPERAND, Token.RANGE):
            ref = token.value
            if "!" in ref:
                sheet, ref = ref.rsplit("!", 1)
                if sheet.startswith("'") and sheet.endswith("'"):
                    sheet = sheet[1:-1].replace("''", "'")
                if sheet.casefold() not in sheets:
                    raise ValueError("formulas may refer only to visible input worksheets")
            if not all(_REFERENCE.fullmatch(end) for end in ref.split(":")):
                raise ValueError("use direct internal cell references or ranges")
            _bounds(ref.replace("$", ""), _MAX_AREA)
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


def _display_value(raw):
    if raw is None or type(raw) in {str, int, bool}:
        return raw
    if isinstance(raw, float):
        return raw if math.isfinite(raw) else str(raw)
    return getattr(raw, "text", None) or str(raw)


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
        cached_rows = self.cached[sheet].iter_rows(**bounds) if find is None else None
        for row in self.book[sheet].iter_rows(**bounds):
            cached = next(cached_rows, ()) if cached_rows is not None else ()
            for index, cell in enumerate(row):
                raw = cell.value
                if not hasattr(cell, "coordinate") or (raw is None and not cell._style_id):
                    continue
                value = _display_value(raw)
                external = (cell.data_type == "f" and isinstance(value, str)
                            and ("://" in value or _EXTERNAL_REFERENCE.search(value)))
                if external:
                    value = "[external formula omitted]"
                if find is not None and find.casefold() not in str(value).casefold():
                    continue
                clipped = isinstance(value, str) and len(value) > 512
                detail = {"cell": cell.coordinate, "value": value[:512] if clipped else value, "format": cell.number_format,
                          "style": cell._style_id}
                if cell.data_type == "f" and not external and index < len(cached) and cached[index].value is not None:
                    saved = _display_value(cached[index].value)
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

    def patched(self, edits):
        if not isinstance(edits, list) or not 1 <= len(edits) <= _MAX_EDITS:
            raise ValueError(f"provide one to {_MAX_EDITS} cell edits")
        grouped, targets = defaultdict(list), set()
        sheets = {name.casefold() for name in self.sheets}
        for edit in edits:
            if (not isinstance(edit, dict) or not {"sheet", "cell"} <= edit.keys()
                    or edit.keys() - {"sheet", "cell", "formula", "value", "clear", "style_from"}):
                raise ValueError("use worksheet cell edits with a formula, value, clear or style_from")
            sheet, cell = edit["sheet"], edit["cell"]
            if not isinstance(sheet, str) or sheet not in self.sheets:
                raise ValueError("only visible worksheets may be edited")
            row, column = _coordinate(cell)
            target = sheet, cell.upper()
            if target in targets:
                raise ValueError("each target cell may be edited only once")
            targets.add(target)
            operations = edit.keys() & {"formula", "value", "clear"}
            if len(operations) > 1 or (not operations and "style_from" not in edit):
                raise ValueError("choose at most one cell-content edit")
            if "formula" in edit:
                _formula(edit["formula"], sheets)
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
