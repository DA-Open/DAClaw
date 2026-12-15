"""Verify the visible numbers in Markdown and the text passed to HTML renderers."""
from __future__ import annotations

import csv
import re
from collections.abc import Awaitable, Callable
from datetime import date
from decimal import Decimal, DecimalException, ROUND_HALF_EVEN, ROUND_HALF_UP

from pydantic import ValidationError

from ...contracts import HarnessError
from .analysis_evidence import AnalysisEvidence, AnalysisEvidenceError, NumberReference, QueryTable, decimal

_NUMBER_TEXT = r"[+−-]?(?:(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?|\.\d+)(?:[eE][+-]?\d+)?"
_NUMBER = re.compile(rf"(?<![\d.]){_NUMBER_TEXT}(?!\d|\.\d)")
_UNIT = (r"[%％]|percentage points?|percent|个百分点|万元|亿元|元|人民币|美元|件|台|个|人|千克|公斤|克|公里|米|小时|分钟"
         r"|USD|CNY|EUR|kg|mg|g|km|cm|mm|m|h|min|s|°[CF]")
_DISPLAY_UNIT = re.compile(rf"[ \t]*(?:{_UNIT})(?![A-Za-z])")
_CITATION = re.compile(rf"(?<![A-Za-z\d_.])(?P<value>{_NUMBER_TEXT})(?P<unit>[ \t]*(?:{_UNIT}))?[ \t]*"
                       rf"<!--\s*da-ref:\s*(?P<ref>\{{[^\r\n]*?\}})\s*-->")
_COMMENT = re.compile(r"<!--.*?-->")
_REFERENCE_MARKER = re.compile(r"<!--\s*da-(?:ref|history)(?![\w-])", re.I)
_REFERENCE_PLACEMENT = ("[invalid_reference] [misplaced_reference] Place da-ref: immediately after the numeric value "
                        "or its unit, inside any closing Markdown emphasis.")
_CHOICE_REFERENCE = re.compile(r"[ \t]*[A-Za-z][ \t]*<!--\s*da-ref:(?:(?!-->)[^\r\n])*-->[ \t]*")
_CHOICE_REFERENCE_HINT = ("[invalid_reference] [misplaced_reference] Keep the choice label plain "
                          "and cite the query in result evidence.")
_PLACEHOLDER = re.compile(r"\{\{([a-zA-Z_][a-zA-Z_0-9]*)\}\}")
_DAY = r"0?[1-9]|[12]\d|3[01]"
_EN_MONTH = (r"Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|Jun(?:e)?|Jul(?:y)?"
             r"|Aug(?:ust)?|Sep(?:t(?:ember)?)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?")
_PERIOD = re.compile(
    rf"(?<!\d)(?P<iso_year>\d{{4}})-(?P<iso_month>0[1-9]|1[0-2])"
    r"(?:-(?P<iso_day>0[1-9]|[12]\d|3[01])(?!\d|\.\d))?(?!\d|-\d)"
    rf"|(?<!\d)(?:(?P<year>\d{{4}})\s*年\s*)?(?P<month>0?[1-9]|1[0-2])\s*月"
    rf"(?:[ \t]*(?P<day>{_DAY})[ \t]*(?:日|号))?"
    r"|(?P<han>十[一二]?|[一二三四五六七八九])月"
    rf"|\b(?:(?P<en_day_first>{_DAY})[ \t]+(?P<en_first>{_EN_MONTH})[ \t]+(?P<en_year_first>\d{{4}})(?!\d|\.\d)"
    rf"|(?P<en>{_EN_MONTH})\b(?:[ \t]+(?P<en_day>{_DAY})[ \t]*,[ \t]*(?P<en_day_year>\d{{4}})(?!\d|\.\d)"
    r"|[ \t]+(?P<en_year>(?:19|20)\d{2})(?!\d|\.\d))?)",
    re.IGNORECASE,
)
_HAN_MONTHS = dict(zip(("一", "二", "三", "四", "五", "六", "七", "八", "九", "十", "十一", "十二"), range(1, 13)))
_EN_MONTHS = dict(zip(("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"), range(1, 13)))
_NON_AMOUNT = re.compile(
    r"(?m)^[ \t]*\d{1,9}[.)](?=[ \t])|(?<!\d)\d{4}\s*年|(?<!\w)art_[a-f0-9]{32}(?!\w)"
    r"|(?i:\bsection[ \t]+\d{1,3}(?:\.\d{1,3})+\b)|第[ \t]*\d{1,4}[ \t]*(?:章|节)",
)
_IDENTIFIER = re.compile(
    r"(?:\b(?:sku|asset id|device id|serial number|part number|product code)\b|(?:设备|资产|批次|型号|产品)(?:编号|代号|编码)?)"
    r"[ \t]*[:：]?[ \t]*(?P<value>[A-Za-z]{1,12}[-_]?\d+(?:[-_][A-Za-z0-9]+)*)(?![\w-])", re.I,
)
_NAMED_ENTITY = re.compile(
    r"(?:\b(?:company|organization|product|location|region|brand)\b|(?:机构|公司|产品|品牌|地区|门店)(?:名称)?)"
    r'[ \t]*[:：]?[ \t]*(?:"(?P<ascii>[^"\r\n]{1,96})"|“(?P<han>[^”\r\n]{1,96})”)', re.I,
)
ReportPeriod = tuple[str, int, int | None]
_HAN_DIGITS = "零〇一二两三四五六七八九"
_HAN_NUMERAL_CHARS = _HAN_DIGITS + "十百千万亿"
# A number starts with a digit or 十. Standalone place values can form unit labels.
_HAN_NUMBER = re.compile(
    rf"(?<![{_HAN_NUMERAL_CHARS}])[{_HAN_DIGITS}十][{_HAN_NUMERAL_CHARS}]*(?:点[{_HAN_DIGITS}]+)?"
)
_HAN_MONEY_UNIT = re.compile(r"[ \t]*(?:元(?!化|回归|分类|组)|块钱)")
# A noun in Chinese can follow 成 directly.
_HAN_SHARE_UNIT = re.compile(r"[ \t]*成(?=$|\W|[\u3400-\u4dbf\u4e00-\u9fff])")
_HAN_WEEKDAY_NUMBER = re.compile(r"(?:(?<=周)|(?<=星期)|(?<=礼拜))[一二三四五六]")
_TIME_WORDS_ENDING_IN_QIAN = ("目前", "当前", "此前", "先前", "从前", "以前", "之前")
_HAN_FRACTION = re.compile(r"[百千万]分之[ \t]*" + _HAN_NUMBER.pattern)
_SHARE_SUFFIX = re.compile(r"\s*(?:[%％]|percent\b|percentage points?\b|个百分点)", re.I)
_STATISTIC_PREFIX = re.compile(r"(?:\b(?:mean|average|median|difference|standard deviation|ratio|growth|change)\b"
                              r"|平均|中位数|标准差|差值|增长率|占比)[^,，;；\d]{0,14}$", re.I)


def _period(match: re.Match) -> ReportPeriod:
    if match["iso_year"]:
        return match["iso_year"], int(match["iso_month"]), int(match["iso_day"]) if match["iso_day"] else None
    if match["month"]:
        return match["year"] or "", int(match["month"]), int(match["day"]) if match["day"] else None
    if match["han"]:
        return "", _HAN_MONTHS[match["han"]], None
    english = match["en"] or match["en_first"]
    day = match["en_day"] or match["en_day_first"]
    return (match["en_day_year"] or match["en_year_first"] or match["en_year"] or "",
            _EN_MONTHS[english[:3].lower()], int(day) if day else None)


def _calendar_matches(text: str):
    for match in _PERIOD.finditer(text):
        year, month, day = _period(match)
        try:
            date(int(year) if year else 2000, month, day or 1)
        except ValueError:
            continue
        yield match


def _period_near(text: str, start: int) -> ReportPeriod | None:
    matches = list(_calendar_matches(text))
    if not matches:
        return None
    preceding = [match for match in matches if match.end() <= start]
    return _period(preceding[-1] if preceding else matches[0])


def _matches_period(period: ReportPeriod | None, candidate: str) -> bool:
    if period is None:
        return True
    year, month, day = period
    return any(month == cm and (not year or year == cy or (not cy and day is None)) and (day is None or day == cd)
               for cy, cm, cd in (_period(match) for match in _calendar_matches(candidate)))


def _fallback_evidence(value: str, period: ReportPeriod | None, tables: list[QueryTable]) -> tuple[str, str] | str:
    cells: dict[tuple[str, int, int], tuple[str, Decimal]] = {}
    for table in tables:
        if table.columns.count("period") != 1:
            continue
        period_col = table.columns.index("period")
        numeric = [index for index, name in enumerate(table.columns) if name in table.record.series_numeric_columns]
        for row_index, row in enumerate(table.rows):
            if not row[period_col] or not _matches_period(period, row[period_col]):
                continue
            for col_index in numeric:
                try:
                    measured = decimal(row[col_index])
                except AnalysisEvidenceError:
                    continue
                cells[table.ref, row_index, col_index] = table.columns[col_index], measured
                if len(cells) > 1:
                    return "ambiguous_cell"
    if not cells:
        return "no_same_period_cell"
    (ref, _, _), (column, measured) = next(iter(cells.items()))
    return (ref, column) if measured == decimal(value) else "no_matching_value"


def _number_kind(text: str, start: int, end: int) -> str:
    if _SHARE_SUFFIX.match(text, end):
        return "percentage"
    if _STATISTIC_PREFIX.search(text[max(0, start - 48):start]):
        return "derived_statistic"
    return "number"


def _mismatch_kind(displayed: Decimal, cell: Decimal, kind: str) -> str:
    try:
        if kind == "percentage" and (displayed == cell.scaleb(2) or cell == displayed.scaleb(2)):
            return "percentage_scale"
        if displayed.as_tuple().exponent > cell.as_tuple().exponent and any(
            cell.quantize(displayed, rounding=mode) == displayed for mode in (ROUND_HALF_EVEN, ROUND_HALF_UP)
        ):
            return "rounding_difference"
    except DecimalException:
        pass
    return f"{kind}_value_mismatch"


def _has_share_unit(text: str, number: re.Match[str]) -> bool:
    unit = _HAN_SHARE_UNIT.match(text, number.end())
    if unit is None:
        return False
    if number[0] in {"零", "〇"} and text.startswith(("本", "交"), unit.end()):
        return False
    if not text.startswith("交", unit.end()):
        return True

    # A weekday or a ranking prefix can qualify the complete word 成交.
    start = number.start()
    weekday = _HAN_WEEKDAY_NUMBER.fullmatch(text, start, number.end())
    ranking = text.endswith("前", 0, start) and not text.endswith(_TIME_WORDS_ENDING_IN_QIAN, 0, start)
    return weekday is None and not ranking


def _spelled_quantity(text: str) -> re.Match | None:
    if share := _HAN_FRACTION.search(text):
        return share
    for number in _HAN_NUMBER.finditer(text):
        if number[0] == "一" and text.startswith("成不变", number.end()):
            continue
        if _HAN_MONEY_UNIT.match(text, number.end()) or _has_share_unit(text, number):
            return number
        # A major unit between numerals also identifies forms such as 一万二千 without 元.
        if "万" in number[0][1:-1] or "亿" in number[0][1:-1]:
            return number
    return None


def _has_spelled_out_quantity(text: str) -> bool:
    return _spelled_quantity(text) is not None


def _entity_labels(line: str) -> list[tuple[str, int, int]]:
    labels = [(match["value"], *match.span("value")) for match in _IDENTIFIER.finditer(line)
              if not _DISPLAY_UNIT.match(line, match.end())]
    for match in _NAMED_ENTITY.finditer(line):
        field = "ascii" if match["ascii"] is not None else "han"
        name = match[field]
        # A visibly stated quantity remains a quantity even when quoted as a label.
        if (not any(char.isalpha() for char in name) or re.match(_NUMBER_TEXT, name.strip())
                or re.search(r"[%％$€£￥¥]|[百千万]分之", name)
                or any(_DISPLAY_UNIT.match(name, number.end()) for number in _NUMBER.finditer(name))
                or any(
                    _SHARE_SUFFIX.match(name, number.end()) or _has_share_unit(name, number)
                    for number in _HAN_NUMBER.finditer(name)
                )):
            continue
        if _NUMBER.search(name) or _has_spelled_out_quantity(name):
            labels.append((name, *match.span(field)))
    return labels


def _prove_labels(outstanding: set[str], tables: list[QueryTable]) -> set[str]:
    proved = set()
    for table in tables:
        text_columns = [index for index, name in enumerate(table.columns)
                        if name not in table.record.series_numeric_columns]
        for row in table.rows:
            for index in text_columns:
                if row[index] in outstanding:
                    proved.add(row[index])
                    outstanding.remove(row[index])
            if not outstanding:
                return proved
    return proved


def _mask_proven_labels(line: str, labels: list[tuple[str, int, int]], proved: set[str]) -> str:
    for label, start, end in labels:
        if label in proved:
            line = line[:start] + " " * (end - start) + line[end:]
    return line


def _mask_calendar(line: str) -> str:
    for match in _calendar_matches(line):
        line = line[:match.start()] + " " * len(match[0]) + line[match.end():]
    return line


def _reference_placement_hint(line: str, default: str = _REFERENCE_PLACEMENT) -> str:
    return _CHOICE_REFERENCE_HINT if _CHOICE_REFERENCE.fullmatch(line) else default


def _line_period(_: int, text: str, start: int) -> ReportPeriod | None:
    return _period_near(text, start)


async def _reference_table(evidence: AnalysisEvidence, ref: str) -> QueryTable:
    try:
        return await evidence.table(ref)
    except (AnalysisEvidenceError, HarnessError, ValidationError, UnicodeError, csv.Error) as error:
        raise AnalysisEvidenceError(
            "[invalid_reference] [query_evidence_unavailable] Use a successful query receipt and its locked CSV from this task."
        ) from error


async def verify_numbers(
    evidence: AnalysisEvidence, text: str, *,
    period_at: Callable[[int, str, int], ReportPeriod | None] = _line_period,
) -> list[str]:
    """Verify cell citations and require one candidate cell for each uncited value."""
    used: list[str] = []
    tables: list[QueryTable] | None = None
    lines = text.splitlines()
    visible_lines = [_COMMENT.sub(lambda m: " " * len(m[0]), line) for line in lines]
    labels_by_line = [_entity_labels(line) for line in visible_lines]
    label_values = {label for labels in labels_by_line for label, _, _ in labels}
    proved: set[str] = set()
    for index, (line, visible, labels) in enumerate(zip(lines, visible_lines, labels_by_line, strict=True)):
        if labels and label_values:
            tables = await evidence.valid_query_tables()
            proved = _prove_labels(label_values, tables)
            label_values = set()
        if labels:
            visible = _mask_proven_labels(visible, labels, proved)
        if spelled := _spelled_quantity(visible):
            raise AnalysisEvidenceError(
                f"line {index + 1}, column {spelled.start() + 1}: [invalid_reference] [spelled_out_quantity] "
                "Write the amount or share with Arabic digits and cite its query cell. "
                "Use a number_refs placeholder in render text."
            )
        for citation in _CITATION.finditer(line):
            location = f"line {index + 1}, column {citation.start() + 1}"
            try:
                ref = NumberReference.model_validate_json(citation["ref"])
            except ValidationError as error:
                path = error.errors(include_input=False)[0]["loc"]
                field = path[0] if path and path[0] in NumberReference.model_fields else "JSON"
                raise AnalysisEvidenceError(f"{location}: [invalid_reference] Invalid da-ref {field}.") from error
            try:
                table = await _reference_table(evidence, ref.query_ref)
                if not _matches_period(period_at(index, visible, citation.start()), ref.period):
                    raise AnalysisEvidenceError("[period_mismatch] Cite a row for the stated date or period.")
                displayed, measured = decimal(citation["value"]), decimal(table.number(ref))
                if displayed != measured:
                    kind = _number_kind(visible, citation.start("value"), citation.end("value"))
                    cause = _mismatch_kind(displayed, measured, kind)
                    tip = {
                        "percentage_scale": "Cite a query column in the stated percentage unit.",
                        "rounding_difference": "Cite the exact cell or a query column at the displayed precision.",
                    }.get(cause, "Cite a cell containing the exact reported value and period.")
                    raise AnalysisEvidenceError(
                        f"[{cause}] a displayed number does not match its referenced query cell. "
                        f"Recheck CSV {table.record.csv_ref}, data row {ref.row} (zero-based), "
                        f"column {table.columns.index(ref.column) + 1} (one-based). {tip}"
                    )
            except AnalysisEvidenceError as error:
                raise AnalysisEvidenceError(f"{location}: {error}") from error
            evidence.use_columns(ref.query_ref, [ref.column])
            used.append(ref.query_ref)
        remaining = _CITATION.sub(lambda m: " " * len(m[0]), line)
        if marker := _REFERENCE_MARKER.search(remaining):
            hint = _reference_placement_hint(remaining)
            raise AnalysisEvidenceError(f"line {index + 1}, column {marker.start() + 1}: {hint}")
        if labels:
            remaining = _mask_proven_labels(remaining, labels, proved)
        remaining = _NON_AMOUNT.sub(lambda m: " " * len(m[0]), remaining)
        remaining = _mask_calendar(remaining)
        for literal in _NUMBER.finditer(remaining):
            if tables is None:
                tables = await evidence.valid_query_tables()
            try:
                matching = _fallback_evidence(literal[0], period_at(index, visible, literal.start()), tables)
            except AnalysisEvidenceError as error:
                raise AnalysisEvidenceError(f"line {index + 1}, column {literal.start() + 1}: {error}") from error
            if isinstance(matching, str):
                kind = _number_kind(visible, literal.start(), literal.end())
                raise AnalysisEvidenceError(
                    f"line {index + 1}, column {literal.start() + 1}: [uncited_{kind}:{matching}] "
                    "a number needs exactly one matching same-period evidence cell. "
                    "Use da-ref in Markdown or number_refs in render text, with the query ID, column, zero-based row, and period."
                )
            ref, column = matching
            evidence.use_columns(ref, [column])
            used.append(ref)
    return list(dict.fromkeys(used))


async def fill_numbers(
    evidence: AnalysisEvidence, text: str, references: list[NumberReference], *,
    check: Callable[[AnalysisEvidence, str], Awaitable[list[str]]] = verify_numbers,
) -> tuple[str, list[str]]:
    by_label = {reference.label: reference for reference in references}
    labels = set(_PLACEHOLDER.findall(text))
    if len(by_label) != len(references) or labels != by_label.keys():
        raise AnalysisEvidenceError("[invalid_reference] [placeholder_binding] text placeholders and number_refs must match exactly")
    values = {label: (await _reference_table(evidence, ref.query_ref)).number(ref) for label, ref in by_label.items()}
    annotated = _PLACEHOLDER.sub(
        lambda match: values[match[1]] + "<!-- da-ref: " + by_label[match[1]].model_dump_json() + " -->", text,
    )
    used = await check(evidence, annotated)
    return _PLACEHOLDER.sub(lambda match: values[match[1]], text), used
