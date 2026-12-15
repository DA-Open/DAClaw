"""Verify the visible numbers in Markdown and the text passed to HTML renderers."""
from __future__ import annotations

import re
from collections.abc import Awaitable, Callable
from decimal import Decimal, InvalidOperation, ROUND_HALF_EVEN, ROUND_HALF_UP

from pydantic import ValidationError

from .analysis_evidence import AnalysisEvidence, AnalysisEvidenceError, NumberReference, QueryTable, decimal

_NUMBER_TEXT = r"[+−-]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?(?:[eE][+-]?\d+)?"
_NUMBER = re.compile(rf"(?<![\d.]){_NUMBER_TEXT}(?!\d|\.\d)")
_CITATION = re.compile(rf"(?<![\d.])(?P<value>{_NUMBER_TEXT})(?:[ \t]*[%％])?[ \t]*"
                       rf"<!--\s*da-ref:\s*(?P<ref>\{{[^\r\n]*?\}})\s*-->")
_COMMENT = re.compile(r"<!--.*?-->")
_PLACEHOLDER = re.compile(r"\{\{([a-zA-Z_][a-zA-Z_0-9]*)\}\}")
_PERIOD = re.compile(
    r"(?<!\d)(?P<iso_year>\d{4})-(?P<iso_month>0[1-9]|1[0-2])(?:-(?:0[1-9]|[12]\d|3[01]))?(?!\d)"
    r"|(?<!\d)(?:(?P<year>\d{4})\s*年\s*)?(?P<month>0?[1-9]|1[0-2])\s*月"
    r"|(?P<han>十[一二]?|[一二三四五六七八九])月"
    r"|\b(?P<en>Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|Jun(?:e)?|Jul(?:y)?"
    r"|Aug(?:ust)?|Sep(?:t(?:ember)?)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)\b"
    r"(?:[ \t]+(?P<en_year>(?:19|20)\d{2})(?![\d.]))?",
    re.IGNORECASE,
)
_HAN_MONTHS = dict(zip(("一", "二", "三", "四", "五", "六", "七", "八", "九", "十", "十一", "十二"), range(1, 13)))
_EN_MONTHS = dict(zip(("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"), range(1, 13)))
_NON_AMOUNT = re.compile(r"(?m)^[ \t]*\d+[.)](?=\s)|(?<!\d)\d{4}\s*年|(?<!\w)art_[a-f0-9]{32}(?!\w)")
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


def _period(match: re.Match) -> tuple[str, int]:
    if match["iso_year"]:
        return match["iso_year"], int(match["iso_month"])
    if match["month"]:
        return match["year"] or "", int(match["month"])
    if match["han"]:
        return "", _HAN_MONTHS[match["han"]]
    return match["en_year"] or "", _EN_MONTHS[match["en"][:3].lower()]


def _period_near(text: str, start: int) -> tuple[str, int] | None:
    matches = list(_PERIOD.finditer(text))
    if not matches:
        return None
    preceding = [match for match in matches if match.end() <= start]
    return _period(preceding[-1] if preceding else matches[0])


def _matches_period(period: tuple[str, int] | None, candidate: str) -> bool:
    if period is None:
        return True
    year, month = period
    return any(month == cm and (not year or not cy or year == cy)
               for cy, cm in (_period(match) for match in _PERIOD.finditer(candidate)))


def _fallback_evidence(value: str, period: tuple[str, int] | None, tables: list[QueryTable]) -> tuple[str, str] | str:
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
        if kind == "percentage" and displayed == cell.scaleb(2):
            return "percentage_scale"
        if displayed.as_tuple().exponent > cell.as_tuple().exponent and any(
            cell.quantize(displayed, rounding=mode) == displayed for mode in (ROUND_HALF_EVEN, ROUND_HALF_UP)
        ):
            return "rounding_difference"
    except InvalidOperation:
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


def _has_spelled_out_quantity(text: str) -> bool:
    if _HAN_FRACTION.search(text):
        return True
    for number in _HAN_NUMBER.finditer(text):
        if number[0] == "一" and text.startswith("成不变", number.end()):
            continue
        if _HAN_MONEY_UNIT.match(text, number.end()) or _has_share_unit(text, number):
            return True
        # A major unit between numerals also identifies forms such as 一万二千 without 元.
        if "万" in number[0][1:-1] or "亿" in number[0][1:-1]:
            return True
    return False


def _line_period(_: int, text: str, start: int) -> tuple[str, int] | None:
    return _period_near(text, start)


async def verify_numbers(
    evidence: AnalysisEvidence, text: str, *,
    period_at: Callable[[int, str, int], tuple[str, int] | None] = _line_period,
) -> list[str]:
    """Verify cell citations and require one candidate cell for each uncited value."""
    used: list[str] = []
    tables: list[QueryTable] | None = None
    for index, line in enumerate(text.splitlines()):
        visible = _COMMENT.sub(lambda m: " " * len(m[0]), line)
        if _has_spelled_out_quantity(visible):
            raise AnalysisEvidenceError(
                f"line {index + 1}: write amounts and shares with Arabic digits and cite the query cell; "
                "use a number_refs placeholder in render text"
            )
        for citation in _CITATION.finditer(line):
            location = f"line {index + 1}, column {citation.start() + 1}"
            try:
                ref = NumberReference.model_validate_json(citation["ref"])
                table = await evidence.table(ref.query_ref)
                if not _matches_period(period_at(index, visible, citation.start()), ref.period):
                    raise AnalysisEvidenceError("[period_mismatch] the stated date or period does not match the number reference")
                displayed, measured = decimal(citation["value"]), decimal(table.number(ref))
                if displayed != measured:
                    kind = _number_kind(visible, citation.start("value"), citation.end("value"))
                    cause = _mismatch_kind(displayed, measured, kind)
                    raise AnalysisEvidenceError(
                        f"[{cause}] a displayed number does not match its referenced query cell. "
                        f"Recheck CSV {table.record.csv_ref}, data row {ref.row} (zero-based), "
                        f"column {ref.column[:64]!r}; cite a cell containing the exact reported value and period."
                    )
            except ValidationError as error:
                field = ".".join(map(str, error.errors()[0]["loc"]))
                raise AnalysisEvidenceError(f"{location}: [invalid_reference] invalid da-ref {field or 'JSON'}") from error
            except AnalysisEvidenceError as error:
                raise AnalysisEvidenceError(f"{location}: {error}") from error
            evidence.use_columns(ref.query_ref, [ref.column])
            used.append(ref.query_ref)
        remaining = _CITATION.sub(lambda m: " " * len(m[0]), line)
        if "<!--" in remaining and "da-ref:" in remaining:
            raise AnalysisEvidenceError(f"line {index + 1}: place each valid da-ref comment immediately after its displayed number")
        remaining = _NON_AMOUNT.sub(lambda m: " " * len(m[0]), remaining)
        remaining = _PERIOD.sub(lambda m: " " * len(m[0]), remaining)
        for literal in _NUMBER.finditer(remaining):
            if tables is None:
                tables = await evidence.valid_query_tables()
            matching = _fallback_evidence(literal[0], period_at(index, visible, literal.start()), tables)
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
        raise AnalysisEvidenceError("text placeholders and number_refs must match exactly")
    values = {label: (await evidence.table(ref.query_ref)).number(ref) for label, ref in by_label.items()}
    annotated = _PLACEHOLDER.sub(
        lambda match: values[match[1]] + "<!-- da-ref: " + by_label[match[1]].model_dump_json() + " -->", text,
    )
    used = await check(evidence, annotated)
    return _PLACEHOLDER.sub(lambda match: values[match[1]], text), used
