"""Verify the visible numbers in Markdown and the text passed to HTML renderers."""
from __future__ import annotations

import csv
import re
from collections import Counter
from collections.abc import Awaitable, Callable
from datetime import date
from decimal import Decimal, DecimalException, ROUND_HALF_EVEN, ROUND_HALF_UP, localcontext

from pydantic import ValidationError

from ...analysis_cohorts import identifier_list
from ...contracts import HarnessError
from ...dialogue_presentation import secret_field
from .analysis_evidence import AnalysisEvidence, AnalysisEvidenceError, NumberReference, QueryTable, decimal

_NUMBER_TEXT = r"[+−-]?(?:(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?|\.\d+)(?:[eE][+-]?\d+)?"
_NUMBER = re.compile(rf"(?<![\d.]){_NUMBER_TEXT}(?!\d|\.\d)")
_UNIT = (r"[%％]|percentage points?|percent|个百分点|万元|亿元|元|人民币|美元|件|台|个|人|千克|公斤|克|公里|米|小时|分钟"
         r"|USD|CNY|EUR|kg|mg|g|km|cm|mm|m|h|min|s|°[CF]")
# A value can be stated in pp without reserving PP as a product-code prefix.
_VALUE_UNIT = rf"{_UNIT}|(?i:pp)|百分点"
_DISPLAY_UNIT = re.compile(rf"[ \t]*(?:{_VALUE_UNIT})(?![A-Za-z])")
_CITATION = re.compile(rf"(?<![A-Za-z\d_.])(?P<value>{_NUMBER_TEXT})(?P<unit>[ \t]*(?:{_VALUE_UNIT}))?[ \t]*"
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
    r"|[ \t]+(?P<en_year>(?:19|20)\d{2})(?!\d|\.\d)"
    rf"|[ \t]+(?P<short_day>{_DAY})(?=$|[.,;!?](?!\d)))?)",
    re.IGNORECASE,
)
_HAN_MONTHS = dict(zip(("一", "二", "三", "四", "五", "六", "七", "八", "九", "十", "十一", "十二"), range(1, 13)))
_EN_MONTHS = dict(zip(("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"), range(1, 13)))
_NUMBERED_HEADING = re.compile(r"^[ \t]*#{1,6}[ \t]+(\d{1,3})[.)、][ \t]+")
_FILE_EXT = r"\.(?:csv|tsv|xlsx?|sqlite3?|db|parquet|jsonl?)"
_FILENAME = re.compile(
    rf"(?<![`*])(`|\*\*)([^\W\d][\w .-]{{0,190}}{_FILE_EXT})\1(?![`*])"
    rf"|(?:\b(?:using|from|source:)[ \t]+|(?:来源[：:]|使用|来自)[ \t]*)"
    rf"([^\W\d][\w.-]{{0,190}}{_FILE_EXT})(?=$|[\s,;，。；、)]|\.(?:\s|$))",
    re.I,
)
_NON_AMOUNT = re.compile(
    r"(?m)^[ \t]*\d{1,9}[.)](?=[ \t])|(?<!\d)\d{4}\s*年|(?<!\w)art_[a-f0-9]{32}(?!\w)"
    r"|(?i:\bsection[ \t]+\d{1,3}(?:\.\d{1,3})+\b)|第[ \t]*\d{1,4}[ \t]*(?:章|节)",
)
_FIELD = (r"(?P<field>\b(?:sku|asset id|device id|serial number|part number|product code)\b"
          r"|(?:设备|资产|批次|型号|产品)(?:编号|代号|编码)?)")
_TEXT_LABEL = re.compile(_FIELD + r"[ \t]+(?P<value>[A-Za-z\u4e00-\u9fff]+)[ \t]*[:：][ \t]*(?:\*\*)?", re.I)
_IDENTIFIER = re.compile(
    _FIELD +
    r"[ \t]*[:：]?[ \t]*(?P<value>(?P<prefix>[A-Za-z]{1,12})[-_]?\d+(?:[-_][A-Za-z0-9]+)*"
    r"(?:\.(?P<suffix>[A-Za-z]{1,2}))?)(?![\w-]|\.\w)", re.I,
)
_TYPED_CLAUSE = re.compile(_IDENTIFIER.pattern + r"[ \t]*[:：]", re.I)
_ID_FIELDS = {"设备": "device_id", "资产": "asset_id", "批次": "batch_id", "型号": "model_id", "产品": "product_code"}
_NAMED_ENTITY = re.compile(
    r"(?:\b(?:company|organization|product|location|region|brand)\b|(?:机构|公司|产品|品牌|地区|门店)(?:名称)?)"
    r'[ \t]*[:：]?[ \t]*(?:"(?P<ascii>[^"\r\n]{1,96})"|“(?P<han>[^”\r\n]{1,96})”)', re.I,
)
# Keep three-letter currency codes and bare numbers outside the identifier grammar.
_ROW_CODE = re.compile(
    r"(?:^|(?<=\|))[ \t]*(?:(?P<field>(?i:sku|device id|asset id|product code))[ \t]+)?"
    r"(?P<value>(?:(?P<prefix>[A-Z]{1,2})[-_]?)?(?P<digits>[0-9]{1,10})(?:\.(?P<suffix>[A-Z]{1,2}))?)"
    r"[ \t]*(?=[:：|])"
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
    day = match["en_day"] or match["en_day_first"] or match["short_day"]
    return (match["en_day_year"] or match["en_year_first"] or match["en_year"] or "",
            _EN_MONTHS[english[:3].lower()], int(day) if day else None)


_MODAL_VERB = re.compile(r"[ \t]+(?:not[ \t]+)?(?:be|have|reflect|indicate|suggest|explain|differ|depend)\b")
_DATE_PREPOSITION = re.compile(r"\b(?:in|for|by|from|to|since|through|during|before|after|until)[ \t]+$", re.I)


def _calendar_matches(text: str):
    for match in _PERIOD.finditer(text):
        if match["short_day"] and not re.search(
                r"\b(?:on|through|since|until|by|as of|dated|before|after|from|to)[ \t]+$",
                text[:match.start()], re.I):
            # A label followed by a bare count (e.g. "August 6.") is not a proven date.
            match = _PERIOD.match(text, match.start(), match.start("short_day") - 1)
        # "The difference may reflect selection" does not date the cited coefficient to May.
        if (match[0] == "may" and _MODAL_VERB.match(text, match.end())
                and not _DATE_PREPOSITION.search(text, max(0, match.start() - 32), match.start())):
            continue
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
    if preceding:
        return _period(preceding[-1])
    # A date introduced by a later sentence cannot qualify an earlier value.
    # Keep backwards context, decimals, abbreviations and same-sentence suffixes.
    if re.search(r"[。！？]|(?<!\bvs)(?<!\be\.g)(?<!\bi\.e)[.!?]\s+(?=[A-Z\u3400-\u9fff])",
                 text[start:matches[0].start() + 1]):
        return None
    return _period(matches[0])


def _matches_period(period: ReportPeriod | None, candidate: str) -> bool:
    if period is None:
        return True
    year, month, day = period
    return any(month == cm and (not year or year == cy or (not cy and day is None)) and (day is None or day == cd)
               for cy, cm, cd in (_period(match) for match in _calendar_matches(candidate)))


def _fallback_evidence(value: str, period: ReportPeriod | None, tables: list[QueryTable]) -> tuple[QueryTable, int, str] | str:
    cells: dict[tuple[str, int, int], tuple[QueryTable, Decimal]] = {}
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
                cells[table.ref, row_index, col_index] = table, measured
                if len(cells) > 1:
                    return "ambiguous_cell"
    if not cells:
        return "no_same_period_cell"
    (_, row, index), (table, measured) = next(iter(cells.items()))
    if measured != decimal(value):
        return "no_matching_value"
    # Keep unkeyed candidates in the ambiguity check; removing one could admit another claim.
    column = table.columns[index]
    table.require_prediction_key(column)
    return table, row, column


def _number_kind(text: str, start: int, end: int) -> str:
    if _SHARE_SUFFIX.match(text, end):
        return "percentage"
    if _STATISTIC_PREFIX.search(text[max(0, start - 48):start]):
        return "derived_statistic"
    return "number"


_PLACES = re.compile(
    r"(?:保留|精确到|四舍五入到|四舍五入至)\s*(?:小数点后\s*(?P<after>\d+|[零一二两三四五六七八九十])\s*位"
    r"|(?P<before>\d+|[零一二两三四五六七八九十])\s*位小数)"
    r"|\b(?:to|with|keep|use|show)\s+(?P<en>\d+|zero|one|two|three|four|five|six|seven|eight|nine|ten)"
    r"\s+decimal places?\b", re.I,
)
_PLACE_NAMES = dict(zip("零一二三四五六七八九十", range(11))) | {"两": 2} | dict(
    zip("zero one two three four five six seven eight nine ten".split(), range(11))
)


def requested_places(goal: str) -> int | None:
    """Only a single fixed precision in the task can authorize display rounding."""
    matches = list(_PLACES.finditer(goal))
    if len(matches) != 1:
        return None
    match, = matches
    before, after = goal[:match.start()], goal[match.end():]
    if re.search(r"(?:不|不要|不用|不必|不需|不需要|无需|禁止|至少|至多|最多|不允许)\s*$"
                 r"|(?:仅|只对|只将|\bonly\b)[^，。；,;.\n]{0,40}$"
                 r"|\b(?:not|never|don't|up)(?:\s+\w+){0,2}\s*$", before, re.I):
        return None
    if re.match(r"\s*(?:以内|以上|以下|左右|or (?:more|less|fewer)|only for)", after, re.I):
        return None
    if re.search(r"小数|有效数字|截断|舍去|银行家|decimal places?|significant figures?|truncate|half.even",
                 before + after, re.I):
        return None
    token = next(value for value in match.groups() if value).lower()
    if token.isdecimal() and len(token) <= 2:
        return int(token) if int(token) <= 18 else None
    return _PLACE_NAMES.get(token)


def _fixed(value: str, places: int) -> str:
    number = decimal(value)
    # Limit expansion of exponential notation before allocating fixed-point text.
    if number.adjusted() > 308:
        raise AnalysisEvidenceError("[invalid_reference] Cell is too large for fixed-point display.")
    with localcontext(rounding=ROUND_HALF_UP):
        return format(number, f"z.{places}f")


# Adjoining text must not rescale a number when its citation is hidden.
_JOINED_PLACEHOLDER = re.compile(
    rf"(?:[\d.]|(?:百分之|[%％])[*_ \t]*){_PLACEHOLDER.pattern}"
    rf"|{_PLACEHOLDER.pattern}(?:\d|\.\d|[Ee][+-]?\d|[*_]*{_SHARE_SUFFIX.pattern})", re.I,
)


_UNIT_ALIASES = {
    "元": "cny", "人民币": "cny", "美元": "usd", "千克": "kg", "公斤": "kg",
    "克": "g", "公里": "km", "米": "m", "小时": "h", "分钟": "min",
    "百分比": "%", "％": "%", "percent": "%", "percentage": "%", "百分点": "pp",
    "percentage point": "pp", "percentage points": "pp", "个百分点": "pp", "ratio": "ratio", "fraction": "ratio",
}


def _unit_key(unit: str) -> str:
    key = unit.strip().casefold()
    return _UNIT_ALIASES.get(key, key)


def _known_unit(value: str) -> bool:
    return bool(_DISPLAY_UNIT.fullmatch(value)) or value.casefold() in _UNIT_ALIASES


def _measure_unit(table: QueryTable, row: int, column: str) -> str:
    # Only exact companion columns can override a shared unit. A metric's name is not a scale.
    companion = f"{column}_unit"
    if table.columns.count(companion) == 1 and companion not in table.record.series_numeric_columns:
        value = table.rows[row][table.columns.index(companion)].strip()
        if _known_unit(value):
            return value
    if column != "unit" and table.columns.count("unit") == 1:
        return table.rows[row][table.columns.index("unit")].strip()
    return ""


def _check_unit(table: QueryTable, row: int, column: str, stated: str | None, tail: str, units=(),
                *, displayed=None) -> None:
    declared = _measure_unit(table, row, column)
    if not stated and (suffix := _DISPLAY_UNIT.match(tail.lstrip("*_"))):
        stated = suffix[0]
    expected = _unit_key(declared) if _known_unit(declared) else ""
    shown = {_unit_key(value) for value in (stated, *units) if value}
    # An undeclared source sets no unit. Two unambiguous displays of the same cell must still agree.
    if not expected and len(shown) == 1 and displayed is not None:
        expected = displayed.setdefault((table.ref, row, column), next(iter(shown)))
    if expected and shown - {expected}:
        raise AnalysisEvidenceError(
            "[unit_mismatch] Use the measure's unit or compute and cite a converted column. "
            "For mixed units project the source units as <measure>_unit or split the query. "
            "Ratios, percent (%) and percentage points (pp) are distinct."
        )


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
        if (number[0] == "二" and text.startswith(("元结果", "元变量", "元标签", "元特征"), number.end())
                and not re.search(r"(?:金额|[付花费钱款价])\s*$", text[:number.start()])):
            continue
        if _HAN_MONEY_UNIT.match(text, number.end()) or _has_share_unit(text, number):
            return number
        # A major unit between numerals also identifies forms such as 一万二千 without 元.
        if "万" in number[0][1:-1] or "亿" in number[0][1:-1]:
            return number
    return None


def _has_spelled_out_quantity(text: str) -> bool:
    return _spelled_quantity(text) is not None


def _entity_labels(line: str, *, cited: bool) -> list[tuple[str, int, int]]:
    # A code next to a cited quantity must be checked against that row, not the whole task.
    labels = [] if cited else [(match["value"], *match.span("value")) for match in _IDENTIFIER.finditer(line)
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


def _code_unit(part: str) -> bool:
    return part.upper() in {"FY", "Q", "Y"} or bool(re.fullmatch(_UNIT, part, re.I))


def _id_field(name: str) -> str:
    if name[:2] in _ID_FIELDS and name[2:] in {"", "编号", "代号", "编码"}:
        return _ID_FIELDS[name[:2]]
    return name.lower().replace(" ", "_")


def _mask_row_codes(line: str, remaining: str, table: QueryTable, row: int, line_no: int, *, offset: int = 0) -> str:
    """Check explicit labels and standalone codes against the cited row before numeric fallback."""
    keys = []
    for i, name in enumerate(table.columns):
        field = _id_field(name)
        if (field.split("_")[-1] in {"symbol", "ticker", "code", "id", "sku", "identifier"}
                or field in {"serial_number", "part_number"}):
            if name not in table.record.series_numeric_columns and table.columns.count(name) == 1:
                keys.append((field, table.rows[row][i]))

    def supported(field, code):
        if not field:
            return any(value == code for _, value in keys)
        field = _id_field(field)
        exact = [value for key, value in keys if key == field]
        matches = exact or [value for key, value in keys if key.endswith("_" + field)]
        # Some projections expose just one generic identifier, with no typed alternative.
        if not matches and len(keys) == 1 and keys[0][0].split("_")[-1] == "identifier":
            return keys[0][1] == code
        return matches == [code]

    for match in _ROW_CODE.finditer(line):
        parts = [part for part in (match["prefix"], match["suffix"]) if part]
        field = match["field"]
        code = match["value"]
        if not parts and not (field and re.fullmatch(r"0[0-9]+", code)):
            continue
        if any(_code_unit(part) for part in parts):
            continue
        start, end = match.span("value")
        if not supported(field, code):
            raise CitationProblem(
                f"line {line_no}, column {offset + start + 1}: [uncited_number:ambiguous_cell] [identifier_mismatch] "
                "Check the identifier and number_refs against the same row.",
                f"Check '{match['digits']}' and keep the exact code including its suffix.",
            )
        remaining = remaining[:start] + " " * (end - start) + remaining[end:]
    for match in _IDENTIFIER.finditer(remaining):
        if (_DISPLAY_UNIT.match(remaining, match.end()) or _code_unit(match["prefix"])
                or (match["suffix"] and _code_unit(match["suffix"]))):
            continue
        if not supported(match["field"], match["value"]):
            raise AnalysisEvidenceError(
                f"line {line_no}, column {offset + match.start('value') + 1}: [invalid_reference] [identifier_mismatch] "
                "Use the complete identifier from the same row as the cited value, including its suffix."
            )
        start, end = match.span("value")
        remaining = remaining[:start] + " " * (end - start) + remaining[end:]
    return remaining


def _check_text_label(label: re.Match[str], table: QueryTable, row: int) -> bool:
    # A word can also be a heading. Only diagnose a known identifier of another row.
    fields = [_id_field(name) for name in table.columns]
    field = _id_field(label["field"])
    if fields.count(field) == 1:
        index = fields.index(field)
        if table.columns[index] not in table.record.series_numeric_columns:
            if table.rows[row][index] == label["value"]:
                return True
            if any(r[index] == label["value"] for r in table.rows):
                raise AnalysisEvidenceError("[identifier_mismatch] Use the identifier and value from the same query row.")
    return False


def _table_label(value, *, columns=(), headers=()):
    """Unwrap one complete emphasis or code span, never operators within a label."""
    label = value.strip()
    if label[:1] in ("*", "_", "`") and label not in columns:
        match = re.fullmatch(r"(\*{1,3}|_{1,3}|`{1,2})(\S(?:.*\S)?)\1", label)
        # Do not turn a unique literal heading into an ambiguous duplicate.
        if match and match[2] not in headers:
            return value.replace(label, match[2], 1)
    return value


def _measure_header(name, table, *, unwrap_parts=True):
    # Never reinterpret a literal query column (including parentheses) as a scale.
    opening = {")": "(", "）": "（", "]": "["}.get(name[-1:])
    if opening and opening in name and name not in table.columns:
        base, _, unit = name[:-1].rpartition(opening)
        if unwrap_parts:
            base = _table_label(base, columns=table.columns)
            unit = _table_label(unit)
            visible = f"{base}{opening}{unit}{name[-1]}"
            if visible in table.columns:
                return visible, ""
        if base.strip() in table.record.series_numeric_columns and _known_unit(unit.strip()):
            return base.strip(), unit.strip()
    return name, ""


def _row_units(layout, headers, measures, line, table, row, column):
    for key in (f"{column}_unit", "unit"):
        if headers.count(key) != 1:
            continue
        start, end = layout.cells[headers.index(key)]
        value = _table_label(line[start:end].strip())
        if not _known_unit(value):
            continue
        if key == "unit" and len(measures) > 1:
            # In a mixed table, only apply the common unit to measures using that source unit.
            if table.columns.count("unit") != 1:
                continue
            common = table.rows[row][table.columns.index("unit")]
            if _unit_key(common) != _unit_key(_measure_unit(table, row, column)):
                continue
        yield value


def _check_projection(layout, line, citation, table, row, column, *, cited=True):
    """Only literal query headers with standalone cells establish a column mapping."""
    literal = [header.strip() for header in layout.headers]
    headers = [_table_label(name, columns=table.columns, headers=literal) for name in literal]
    # A code span around the entire header makes any inner delimiters literal.
    fields = [_measure_header(h, table, unwrap_parts=h == raw) for h, raw in zip(headers, literal, strict=True)]
    measures = {name for name, _ in fields}.intersection(table.record.series_numeric_columns)
    units = []
    for name, (measure, header_unit), (left, right) in zip(headers, fields, layout.cells, strict=True):
        if left <= citation.start() and citation.end() <= right:
            prefix = line[left:citation.start()].strip()
            suffix = line[citation.end():right].strip()
            if prefix in ("*", "**", "***") and (suffix.startswith(prefix) or suffix.endswith(prefix)):
                width = len(prefix)
                suffix = (suffix[width:] if suffix.startswith(prefix) else suffix[:-width]).strip()
                prefix = ""
            if prefix or (suffix and not _known_unit(suffix)):
                continue
            if (cited and measure != column and measure in measures
                    and table.columns.count(measure) == headers.count(name) == 1):
                raise AnalysisEvidenceError(
                    "[column_mismatch] Match the Markdown header to the cited query column. "
                    "Check number_refs and move the reference together with its value."
                )
            if measure == column and headers.count(name) == 1:
                units = [header_unit, suffix]
                units.extend(_row_units(layout, headers, measures, line, table, row, column))
        elif cited and (name == table.prediction_key or _id_field(name) in {
                "sku", "device_id", "asset_id", "product_code", "serial_number", "part_number"}):
            code = _table_label(line[left:right].strip())
            if (table.columns.count(name) == headers.count(name) == 1
                    and name not in table.record.series_numeric_columns
                    and (name == table.prediction_key
                         or re.fullmatch(r"[A-Za-z\u4e00-\u9fff][A-Za-z\u4e00-\u9fff0-9_.-]*", code))
                    and table.rows[row][table.columns.index(name)] != code):
                raise AnalysisEvidenceError(
                    "[identifier_mismatch] Use the identifier and measures from the same query row."
                )
    return units


def _mask_comparison_codes(
    line: str, remaining: str, cells: list[tuple[int, QueryTable, int]], line_no: int,
    confirmed: dict[int, tuple[int, int]],
) -> str:
    # A leading identifier applies until another explicitly labelled clause.
    spans = confirmed.copy()
    for clause in re.finditer(r"[^;；,，]+", remaining):
        start = clause.start()
        match = _ROW_CODE.match(line[start:clause.end()])
        if match and (match["prefix"] or match["suffix"] or match["field"]):
            spans[start + match.start("value")] = (start, start + match.end() + 1)
    # Typed labels can start a new clause without punctuation. Preserve original offsets.
    for match in _TYPED_CLAUSE.finditer(line):
        if remaining[match.start():match.end()] == match[0]:
            spans[match.start("value")] = match.span()
    labels = sorted(spans.values())
    for i, (start, end) in enumerate(labels):
        stop = labels[i + 1][0] if i + 1 < len(labels) else len(line)
        label = line[start:end]
        text_label = _TEXT_LABEL.fullmatch(label)
        for position, table, row in cells:
            if end <= position < stop:
                if text_label:
                    if not _check_text_label(text_label, table, row):
                        raise AnalysisEvidenceError("[identifier_mismatch] Check every value after the identifier.")
                    continue
                checked = _mask_row_codes(label, label, table, row, line_no, offset=start)
                remaining = remaining[:start] + checked + remaining[end:]
    return remaining


_INLINE_CODE = re.compile(r"(?<![\w$£€¥￥.-])(?P<prefix>[A-Z]{2,12})[-_]?[0-9]{4,32}(?![\w-]|\.\w)")


def _mask_list_codes(remaining: str, table: QueryTable, row: int, line_no: int) -> str:
    """A member of a reported group must occur in the exact cited row's ID list."""
    if not _INLINE_CODE.search(remaining) or getattr(table.record, "row_count_capped", True):
        return remaining
    groups = [ids for i, name in enumerate(table.columns)
              if name not in table.record.series_numeric_columns and table.columns.count(name) == 1
              and not secret_field(name) and (ids := identifier_list(name, table.rows[row][i]))]
    if len(groups) != 1:
        return remaining
    for match in _INLINE_CODE.finditer(remaining):
        if (_code_unit(match["prefix"]) or _DISPLAY_UNIT.match(remaining, match.end())
                or match["prefix"] in {"GBP", "JPY", "RMB", "HKD", "AUD", "CAD", "CHF", "INR"}):
            continue
        if match[0] not in groups[0]:
            raise AnalysisEvidenceError(
                f"line {line_no}, column {match.start() + 1}: [identifier_mismatch] "
                "Verify the identifier against the membership list in the cited row.")
        remaining = remaining[:match.start()] + " " * len(match[0]) + remaining[match.end():]
    return remaining


def _mask_receipt_codes(line: str, remaining: str, tables: list[QueryTable], used: list[str]) -> str:
    """A named receipt may establish several literal IDs, but only together on the same row."""
    refs = set(re.findall(r"\b(?:art_[0-9a-f]{32})\b", line))
    if len(refs) != 1:
        return remaining
    table = next((t for t in tables if t.ref in refs), None)
    if table is None:
        return remaining
    matches = [m for m in re.finditer(r"\x60([A-Za-z]{2,16}[-_]?\d{4,32})\x60", remaining)
               if not _DISPLAY_UNIT.match(remaining, m.end()) and not _code_unit(m[1].rstrip("0123456789-_"))]
    columns = [i for i, name in enumerate(table.columns)
               if name not in table.record.series_numeric_columns and re.search(r"(?:^|_)(?:id|code)$", name, re.I)]
    codes = {m[1] for m in matches}
    if codes and columns and any(codes <= {row[i] for i in columns} for row in table.rows):
        for m in matches:
            remaining = remaining[:m.start()] + " " * len(m[0]) + remaining[m.end():]
        used.append(table.ref)
    return remaining


_FIELD_TOKEN = re.compile(r"(?<![A-Za-z0-9_$£€¥￥.])([A-Za-z][A-Za-z0-9_]{1,94}_[A-Za-z0-9_]{1,48})(?![A-Za-z0-9_])")


_VERSION_EVENT = re.compile(
    r"(?:(?P<code>\x60)|(?<![\w-])dataset-version:[ \t]*)(?P<event>evt_[a-f0-9]{32})(?(code)\x60)(?!\w)"
)
_OUTCOME_WINDOW = re.compile(
    r"(?P<anchor>快照|下单|发货|注册|签约|入组|购买|付款|支付|到期|申请|放款|交易|首次登录)"
    r"(?P<direction>[前后])的?[ \t]*(?P<count>[1-9][0-9]{0,3})[ \t]*(?P<unit>天|日|周|个月|小时)"
    r"(?:内|(?=的|是|[ \t]*窗口))"
)


async def _named_inputs(evidence, text: str) -> frozenset[str]:
    """A field mentioned by the user must also exist in the connected schema."""
    if not hasattr(evidence, "connected_fields"):
        return frozenset()
    names = {m[1] for m in _FIELD_TOKEN.finditer(evidence.task.goal)
             if any(c.isdigit() for c in m[1]) and not secret_field(m[1])
             and not _code_unit(m[1].split("_", 1)[0])}
    candidates = {m[1] for m in _FIELD_TOKEN.finditer(text) if m[1] in names} if names else set()
    return frozenset(candidates.intersection(await evidence.connected_fields())) if candidates else frozenset()


def _mask_displayed_fields(line: str, fields: frozenset[str]) -> str:
    # Only an exact code span containing an identifier, never a quoted amount.
    def mask(match):
        if match[1] in fields and "_" in match[1] and not _DISPLAY_UNIT.match(line, match.end()):
            return " " * len(match[0])
        return match[0]

    return re.sub(r"(?<![\w\x60$£€¥￥])\x60([a-zA-Z][a-zA-Z_0-9]{1,95})\x60(?![\w\x60])", mask, line)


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


class CitationProblem(AnalysisEvidenceError):
    """Keep bounded draft fragments in write feedback only, outside the public verdict."""

    def __init__(self, detail: str, write_hint: str):
        super().__init__(detail)
        self.write_hint = write_hint


async def verify_numbers(
    evidence: AnalysisEvidence, text: str, *,
    period_at: Callable[[int, str, int], ReportPeriod | None] = _line_period,
) -> list[str]:
    """Verify cell citations and require one candidate cell for each uncited value."""
    used: list[str] = []
    displayed_units: dict[tuple[str, int, str], str] = {}
    tables: list[QueryTable] | None = None
    layouts = {}
    if "|" in text:
        from .analysis_periods import ReportPeriods

        layouts = ReportPeriods(text).rows
    lines = text.splitlines()
    # Only exact connected basenames, quoted or explicitly introduced as a source.
    # A bare source must be a single token. Never mask adjacent claims or paths.
    names = await evidence.connected_filenames() if _FILENAME.search(text) else set()
    inputs = await _named_inputs(evidence, text)
    # Only a relative window definition repeated from the request. Durations
    # measured from data and counts following this phrase still need evidence.
    task = getattr(evidence, "task", None)
    goal = getattr(task, "goal", "")
    windows = {match.groups() for match in _OUTCOME_WINDOW.finditer(goal)}
    versions = {ref.removeprefix("dataset-version:") for ref in getattr(task, "input_refs", ())
                if isinstance(ref, str) and ref.startswith("dataset-version:")} if "evt_" in text else set()

    def mask_names(line):
        def mask(match):
            if (match[2] or match[3]) not in names:
                return match[0]
            if match[3]:
                return match[0][:-len(match[3])] + " " * len(match[3])
            return " " * len(match[0])

        return _FILENAME.sub(mask, line) if names else line

    visible_lines = [mask_names(_COMMENT.sub(lambda m: " " * len(m[0]), line)) for line in lines]
    # One correction can address several independent claims. Keep draft text
    # out of the persisted verdict and never infer a replacement value.
    problems = []

    def reject():
        detail, hint, _, _ = problems[0]
        if len(problems) > 1:
            # A repeated literal cannot identify which source the author intended.
            # Keep each coordinate and use a unique draft token only for navigation.
            tokens = Counter(item[3] for item in problems if item[3])
            points = [point + (f" '{token}'" if token and tokens[token] == 1 else "")
                      for _, _, point, token in problems[1:]]
            hint += " Also check line:column " + ", ".join(points)
            if any(n > 1 for n in tokens.values()):
                hint += ". Bind each occurrence separately if the sources differ."
        raise CitationProblem(detail, hint)

    def record(detail, hint, point, token=None):
        problems.append((detail, hint, point, token))
        if len(problems) == 5:
            reject()

    labels_by_line = [_entity_labels(visible, cited=bool(_CITATION.search(line)))
                      for line, visible in zip(lines, visible_lines, strict=True)]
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
        cells = []
        confirmed = {}
        text_labels = {m.end(): m for m in _TEXT_LABEL.finditer(line)} if "da-ref:" in line else {}
        for citation in _CITATION.finditer(line):
            location = f"line {index + 1}, column {citation.start() + 1}"
            try:
                ref = NumberReference.model_validate_json(citation["ref"])
            except ValidationError as error:
                path = error.errors(include_input=False)[0]["loc"]
                field = path[0] if path and path[0] in NumberReference.model_fields else "JSON"
                raise AnalysisEvidenceError(
                    f"{location}: [invalid_reference] Invalid da-ref {field}. "
                    "Use {{label}} and number_refs with query_ref, column, zero-based row and exact period."
                ) from error
            try:
                table = await _reference_table(evidence, ref.query_ref)
                displayed, measured = decimal(citation["value"]), decimal(table.number(ref))
                label = text_labels.get(citation.start())
                if label and _check_text_label(label, table, ref.row):
                    confirmed[label.start("value")] = label.span()
                units = (_check_projection(layouts[index], line, citation, table, ref.row, ref.column)
                         if index in layouts else ())
                period = period_at(index, visible, citation.start())
                if period and not _matches_period(period, ref.period):
                    year, month, day = period
                    date_label = (f"{year}-{month:02}" if year else f"month {month}") + (f"-{day:02}" if day else "")
                    choices = []
                    if table.columns.count("period") == 1:
                        col = table.columns.index("period")
                        for row_id, row in enumerate(table.rows[:200]):
                            if _matches_period(period, row[col]):
                                choices.append(row_id)
                                if len(choices) == 3:
                                    break
                    scope_hint = (f"Check candidate row indices {choices} for the same entity. Change the "
                                  "row and period together in number_refs. " if choices else
                                  "No matching period among the first 200 rows checked. Do not just relabel "
                                  "the existing cell. ")
                    record(
                        f"{location}: [period_mismatch] Cite a row for the stated date or period.",
                        f"Label {ref.label[:32]}. Date {date_label} conflicts with row {ref.row} (zero-based). "
                        f"Query {ref.query_ref}. {scope_hint}"
                        "Correct the report to the actual scope, or filter inputs and recompute for the stated "
                        "period before citing the new row.",
                        f"{index + 1}:{citation.start() + 1} ({ref.label[:32]}, date {date_label}, rows {choices})",
                    )
                    continue
                _check_unit(table, ref.row, ref.column, citation["unit"], line[citation.end():], units,
                            displayed=displayed_units)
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
            except CitationProblem:
                raise
            except AnalysisEvidenceError as error:
                raise AnalysisEvidenceError(f"{location}: {error}") from error
            cells.append((citation.start(), table, ref.row))
            evidence.use_columns(ref.query_ref, [ref.column])
            used.append(ref.query_ref)
        remaining = _CITATION.sub(lambda m: " " * len(m[0]), line)
        if marker := _REFERENCE_MARKER.search(remaining):
            hint = _reference_placement_hint(remaining)
            raise AnalysisEvidenceError(f"line {index + 1}, column {marker.start() + 1}: {hint}")
        if labels:
            remaining = _mask_proven_labels(remaining, labels, proved)
        if not cells and "art_" in line and "\x60" in line:
            if tables is None:
                tables = await evidence.valid_query_tables()
            remaining = _mask_receipt_codes(line, remaining, tables, used)
        if cells:
            _, table, row = cells[0]
            if all(t.ref == table.ref and r == row for _, t, r in cells):
                remaining = _mask_row_codes(line, remaining, table, row, index + 1)
                remaining = _mask_list_codes(remaining, table, row, index + 1)
            else:
                remaining = _mask_comparison_codes(line, remaining, cells, index + 1, confirmed)
        if heading := _NUMBERED_HEADING.match(remaining):
            remaining = " " * heading.end() + remaining[heading.end():]
        remaining = _NON_AMOUNT.sub(lambda m: " " * len(m[0]), mask_names(remaining))
        if inputs:
            remaining = _FIELD_TOKEN.sub(
                lambda m: " " * len(m[0]) if m[1] in inputs
                and not _DISPLAY_UNIT.match(remaining[m.end():].lstrip("\x60*"))
                else m[0], remaining)
        if "\x60" in remaining:
            remaining = _mask_displayed_fields(remaining, getattr(evidence, "displayed_fields", frozenset()))
        remaining = _mask_calendar(remaining)
        if windows:
            remaining = _OUTCOME_WINDOW.sub(
                lambda m: " " * len(m[0]) if m.groups() in windows else m[0], remaining)
        if versions:
            remaining = _VERSION_EVENT.sub(
                lambda m: " " * len(m[0]) if m["event"] in versions
                and not _DISPLAY_UNIT.match(remaining[m.end():]) else m[0], remaining)
        for literal in _NUMBER.finditer(remaining):
            if tables is None:
                tables = await evidence.valid_query_tables()
            try:
                matching = _fallback_evidence(literal[0], period_at(index, visible, literal.start()), tables)
            except AnalysisEvidenceError as error:
                raise AnalysisEvidenceError(f"line {index + 1}, column {literal.start() + 1}: {error}") from error
            if isinstance(matching, str):
                kind = _number_kind(visible, literal.start(), literal.end())
                tip = ("Use {{label}} and number_refs or an exact Markdown da-ref with query_ref, column, "
                       "zero-based row and exact period.")
                if (not remaining[:literal.start()].strip(" *#\t_（(")
                        and remaining[literal.end():].startswith(("、", "）", ")", "："))):
                    tip = ("For list items use '1. ' with a space. For amounts use {{label}} with number_refs "
                           "or an exact da-ref.")
                elif matching == "no_same_period_cell":
                    tip = ("File only? Omit incidental counts. For requested values filter and recompute by period. "
                           "Use {{label}} + number_refs or exact da-ref.")
                    if tables and all(t.is_prediction for t in tables):
                        tip += " science.keep: key and period."
                detail = (f"line {index + 1}, column {literal.start() + 1}: [uncited_{kind}:{matching}] "
                          "Need exactly one same-period evidence cell. " + tip)
                token = literal[0] if len(literal[0]) <= 10 else literal[0][:6] + "..."
                hint = tip
                if matching == "ambiguous_cell":
                    hint = ("For a year keep the full scope in number_refs.period. Cite a numeric year cell "
                            "if reporting the year separately." if re.fullmatch(r"(?:19|20)[0-9]{2}", token) else
                            "For short codes keep the whole identifier including its suffix. "
                            "Place it before ':' or in a table cell. "
                            "Cite only that row on the line.")
                    if (token == "0" or "." in token
                            or (not token.startswith("0") and not re.fullmatch(r"(?:19|20)[0-9]{2}", token))):
                        hint = ("Do not infer a cell from its value. Replace the amount with {{label}} and bind "
                                "number_refs to query_ref, zero-based row, column and period. For a displayed "
                                "table use {{table_label.0.column}} instead. For codes keep the full suffix.")
                record(detail, f"Check '{token}'. {hint}",
                       f"{index + 1}:{literal.start() + 1} ({matching})", token)
                continue
            table, row, column = matching
            try:
                units = (_check_projection(layouts[index], line, literal, table, row, column, cited=False)
                         if index in layouts else ())
                _check_unit(table, row, column, None, line[literal.end():], units, displayed=displayed_units)
            except AnalysisEvidenceError as error:
                raise AnalysisEvidenceError(f"line {index + 1}, column {literal.start() + 1}: {error}") from error
            evidence.use_columns(table.ref, [column])
            used.append(table.ref)
    if problems:
        reject()
    return list(dict.fromkeys(used))


def citation_text(ref: NumberReference, value: str, places: int | None = None) -> str:
    # Preserve integers such as counts and IDs. Never write a Markdown delimiter
    # or a comment terminator from a source column or period into the JSON.
    if not re.fullmatch(_NUMBER_TEXT, value):
        raise AnalysisEvidenceError("[non_numeric_cell] Use a plain finite numeric cell.")
    if places is not None and not re.fullmatch(r"[+−-]?\d+", value):
        value = _fixed(value, places)
    marker = (ref.model_dump_json().replace(">", r"\u003e").replace("<", r"\u003c")
              .replace("|", r"\u007c").replace("--", r"\u002d\u002d"))
    return value + "<!-- da-ref: " + marker + " -->"


def binding_problem(text: str, references: list[NumberReference], *, keep_citations: bool) -> CitationProblem | None:
    names = {reference.label for reference in references}
    placeholders = _PLACEHOLDER.findall(text)
    labels = set(placeholders)
    repeated = keep_citations and len(placeholders) != len(labels)
    if len(names) != len(references) or labels != names or repeated:
        counts = Counter(ref.label for ref in references)
        differences = {"missing": labels - names, "unused": names - labels,
                       "duplicate": {label for label, count in counts.items() if count > 1}}
        if repeated:
            differences["repeated in Answer"] = {name for name, n in Counter(placeholders).items() if n > 1}
        hint = "; ".join(f"{kind}: " + ", ".join(label[:32] for label in sorted(names)[:6])
                         for kind, names in differences.items() if names)
        return CitationProblem(
            "[invalid_reference] [placeholder_binding] Match each unique {{label}} to one number_refs "
            "entry. Replace the numeric value itself, keeping units outside the braces.", hint,
        )
    return None


def numeric_options(table: QueryTable) -> str:
    """Short aliases from the selected receipt only. No values or free-form source text."""
    names = []
    for name in table.record.series_numeric_columns:
        if (name != "period" and len(name) <= 32 and name.isidentifier()
                and not secret_field(name) and table.columns.count(name) == 1):
            names.append(name)
            if len(names) == 6:
                break
    return ", ".join(names)


async def fill_numbers(
    evidence: AnalysisEvidence, text: str, references: list[NumberReference], *,
    check: Callable[[AnalysisEvidence, str], Awaitable[list[str]]] = verify_numbers,
    keep_citations: bool = False,
) -> tuple[str, list[str]]:
    problem = binding_problem(text, references, keep_citations=keep_citations)
    if problem and not keep_citations:
        raise problem
    by_label = {reference.label: reference for reference in references}
    values = {}
    issues = []
    alternatives = {}
    for label, ref in by_label.items():
        table = await _reference_table(evidence, ref.query_ref)
        try:
            values[label] = table.number(ref)
        except AnalysisEvidenceError as error:
            if not keep_citations:
                raise
            issues.append((label, str(error)))
            if "[reference_column]" in str(error) and table.ref not in alternatives and len(alternatives) < 2:
                if names := numeric_options(table):
                    alternatives[table.ref] = f"{label} numeric columns: {names}"
            if len(issues) == 5:
                break
    if issues:
        # Give one correction round for several cells without echoing their contents.
        detail = issues[0][1]
        hint = ", ".join(label + " " + "".join(re.findall(r"\[\w+\]", reason)) for label, reason in issues)
        feedback = "Recheck labels (row, column, period): " + hint
        if alternatives:
            feedback += ". " + ". ".join(alternatives.values())
        if problem:
            raise CitationProblem(str(problem), f"{problem.write_hint}. {feedback}")
        raise CitationProblem(detail, feedback)
    if problem:
        raise problem

    def annotate(precision=None):
        return _PLACEHOLDER.sub(lambda m: citation_text(by_label[m[1]], values[m[1]], precision), text)

    places = requested_places(evidence.task.goal) if keep_citations else None
    if places is not None and _JOINED_PLACEHOLDER.search(text):
        raise AnalysisEvidenceError(
            "[placeholder_binding] Use standalone numbers. For percentages cite an exact query cell "
            "already in percentage units and at display precision with da-ref."
        )
    annotated = annotate()
    used = await check(evidence, annotated)
    if keep_citations:
        if places is not None:
            annotated = annotate(places)
        return annotated, used
    return _PLACEHOLDER.sub(lambda match: values[match[1]], text), used
