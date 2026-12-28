"""Verify the visible numbers in Markdown and the text passed to HTML renderers."""
from __future__ import annotations

import csv
import re
from collections.abc import Awaitable, Callable
from datetime import date
from decimal import Decimal, DecimalException, Inexact, ROUND_HALF_EVEN, ROUND_HALF_UP, localcontext
from itertools import islice, pairwise, takewhile

from pydantic import ValidationError

from ...contracts import ActionConflict, HarnessError, StaleLease, canonical_hash
from ...dialogue_presentation import analysis_text
from .analysis_claims import COUNT_NOUN, check_measure, is_task_condition, proposal_span
from .analysis_evidence import ARCHIVE_QUERY_ERRORS, AnalysisEvidence, AnalysisEvidenceError, NumberReference, QueryTable, decimal
from .analysis_preview import period_problem

_NUMBER_TEXT = r"[+−-]?(?:(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?|\.\d+)(?:[eE][+-]?\d+)?"
_NUMBER = re.compile(rf"(?<![\d.]){_NUMBER_TEXT}(?!\d|\.\d)")
_UNIT = (r"[%％]|percentage points?|percent|个百分点|万元|亿元|元|人民币|美元|件|台|个月|个|人|千克|公斤|克|公里|米|小时|分钟"
         rf"|days?|months?|hours?|minutes?|units?|people|{COUNT_NOUN}|天|次"
         r"|USD|CNY|EUR|kg|mg|g|km|cm|mm|m|h|min|s|°[CF]")
_DISPLAY_UNIT = re.compile(rf"[ \t]*(?:{_UNIT})(?![A-Za-z])")
_PERIOD_SUFFIX = re.compile(
    rf"(?:(?:{_UNIT}|thousand|million|billion|trillion) )?(?:in|by|on|for|during|as of)", re.I)
_COMPARISON = re.compile(r"(?:→|->|\b(?:from|to|versus|vs\.?))\s*[$€£¥￥]?$", re.I)
_AMOUNT = rf"(?<![A-Za-z\d_.])(?P<value>{_NUMBER_TEXT})(?P<unit>[ \t]*(?:{_UNIT}))?"
_CITATION = re.compile(_AMOUNT + r"[ \t]*<!--\s*da-ref:\s*(?P<ref>\{[^\r\n]*?\})\s*-->")
_LATE_MARKER = re.compile(
    _AMOUNT + r"(?P<closing>(?:\*{1,2}|_{1,2})?[.,;:!?，。：；、)）]|\*{1,2}|_{1,2})[ \t]*"
    r"(?P<marker><!--\s*da-ref:\s*(?P<ref>\{[^<>\r\n]*?\})\s*-->)")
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
    r"[ \t]*[:：]?[ \t]*(?P<value>[A-Za-z]{1,12}[-_]?\d+(?:[-_][A-Za-z0-9]+)*)(?![\w-]|\.[A-Za-z0-9])", re.I,
)
# Short codes can be the entire value in a result table. They remain ordinary
# numbers unless the complete, case-sensitive code occurs in a text cell.
_MIXED_CODE = re.compile(
    r"(?<![A-Za-z0-9_.+\-−$€£¥￥])(?:(?P<prefix>[A-Z]{1,8})\d{2,18}(?:\.[A-Z]{2,8})?"
    r"|\d{2,18}\.[A-Z]{2,8})(?![A-Za-z0-9_-]|\.[A-Za-z0-9])"
)
_CODE_UNIT = re.compile(_UNIT, re.I)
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
    if not preceding:
        # A date in a later, independently lettered sentence cannot supply
        # the period for this one. Keep shared lead-in dates and a date
        # following the value within the same item.
        items = list(re.finditer(r"(?<!\w)\(([a-zA-Z])\)\s+", text))
        for current, following in zip(items, items[1:]):
            if (current.end() <= start < following.start() < matches[0].start()
                    and ord(following[1].lower()) == ord(current[1].lower()) + 1
                    and text[start:following.start()].rstrip().endswith((".", "!", "?", "。", "！", "？"))):
                return None
        return _period(matches[0])
    previous = preceding[-1]
    # In "A in March → B in April" the previous date belongs to A. Require an
    # explicit date attached to B, never choose one by looking at the cited row.
    amount = _NUMBER.match(text, start)
    if amount and len(preceding) < len(matches):
        following = matches[len(preceding)]
        link = " ".join(text[amount.end():following.start()].split())
        # A group of measurements can share a trailing parenthesized date.
        # Require a closed preceding date and a new clause, independent of
        # which source row the author selected. Keep ambiguous prose strict.
        before = text[previous.end():start]
        boundary = re.match(r"^\s*\)\s*[:,;]\s*", before)
        if (boundary and link.endswith("(") and _period(following)[0]
                and re.match(r"\s*\)", text[following.end():])
                and not re.search(r"[,;:|!?()]|\.\s", before[boundary.end():] + link[:-1])
                and re.search(r"\b(?:at|on|as of|for|in)\s+(?:[a-z-]+\s+){0,5}$", link[:-1], re.I)):
            return _period(following)
        if following.start() >= amount.end() and _PERIOD_SUFFIX.fullmatch(link):
            between = text[previous.end():start]
            paired = _COMPARISON.search(between) and _NUMBER.search(_mask_calendar(text[:start]))
            if paired or re.search(r"[;；。!?！？]|\.\s", between):
                if _period(previous)[0] and not _period(following)[0]:
                    raise AnalysisEvidenceError(
                        "[period_mismatch] Include the year at both endpoints of a dated comparison.")
                return _period(following)
            if not _matches_period(_period(previous), following[0]):
                raise AnalysisEvidenceError(
                    "[period_mismatch] Conflicting dates around an amount. State its own period unambiguously.")
            return _period(following)
    return _period(previous)


def _matches_period(period: ReportPeriod | None, candidate: str) -> bool:
    if period is None:
        return True
    year, month, day = period
    return any(month == cm and (not year or year == cy) and (day is None or day == cd)
               for cy, cm, cd in (_period(match) for match in _calendar_matches(candidate)))


def _fallback_evidence(value: str, period: ReportPeriod | None, tables: list[QueryTable]) -> tuple[QueryTable, NumberReference] | str:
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
    (ref, row, _), (column, measured) = next(iter(cells.items()))
    if measured != decimal(value):
        return "no_matching_value"
    table = next(t for t in tables if t.ref == ref)
    cell = NumberReference(label="uncited", query_ref=ref, column=column, row=row,
                           period=table.rows[row][table.columns.index("period")])
    table.number(cell)
    return table, cell


def _equation_term(line: str, start: int, ref: NumberReference, table: QueryTable | None) -> str | None:
    """Separate labels in a fully cited, exact same-row equation such as 'shops × days = visits'."""
    if table is None or "=" not in line or not re.search(r"[×+*]", line[:start]):
        return None
    cites = list(_CITATION.finditer(line))
    for left, right, total in zip(cites, cites[1:], cites[2:]):
        if start not in (right.start(), total.start()):
            continue
        op = re.fullmatch(r"([^\W\d]+(?:[ -][^\W\d]+){0,5})?\s*([×+*])",
                          line[left.end():right.start()].strip())
        label = re.fullmatch(r"([^\W\d]+(?:[ -][^\W\d]+){0,5})?\s*=", line[right.end():total.start()].strip())
        if not op or not label:
            continue
        cells = (left, right, total)
        try:
            refs = [NumberReference.model_validate_json(c["ref"]) for c in cells]
        except ValidationError:
            return None
        if (any((r.query_ref, r.row, r.period) != (ref.query_ref, ref.row, ref.period) for r in refs)
                or len({r.column for r in refs}) != 3):
            return None
        values = [decimal(table.number(r)) for r in refs]
        if any(decimal(m["value"]) != n for m, n in zip(cells, values)):
            return None  # The normal per-cell check reports the discrepancy.
        try:
            with localcontext() as ctx:
                ctx.traps[Inexact] = True
                ctx.prec = max(ctx.prec, sum(len(n.as_tuple().digits) for n in values) + 1)
                a, b, expected = values
                if (a + b if op[2] == "+" else a * b) != expected:
                    raise AnalysisEvidenceError("[invalid_reference] [metric_mismatch] The cited equation does not balance.")
        except DecimalException as exc:
            raise AnalysisEvidenceError("[invalid_reference] [metric_mismatch] Cannot verify exact arithmetic.") from exc
        # All three quantities keep their normal period, unit and column checks.
        # A label after an operand belongs to it, not to the next operand.
        check_measure(op[1] or "", "", "", refs[0], table)
        if start == right.start():
            return label[1] or ""
        return re.split(r"[,;|。；，\n]|\.\s", line[total.end():], maxsplit=1)[0].strip()
    return None


def _postfix_pair(line: str, left: re.Match, right: re.Match, table: QueryTable) -> tuple[str, str] | None:
    """Resolve explicit postfix names independently of the amounts."""
    link = (left["unit"] or "") + line[left.end():right.start()]
    pair = re.fullmatch(r"\s*([A-Za-z][\w-]*(?: [\w-]+){0,5})\s*(?:\(|\b(?:and|from|across|among|for|in|of)\s+)",
                        link, re.I)
    if not pair:
        return None
    names = table.record.series_numeric_columns

    def key(name):
        return re.sub(r"[_ -]+", " ", name.casefold()).strip()

    # A row count can have a user-chosen alias. Only a plain COUNT(*) proves
    # the row grain. A distinct count, filtered count or similar value cannot.
    def labels(name):
        yield key(name)
        expr = table.projections.get(name, {})
        if expr.get("function_name") == "count_star" and not expr.get("filter") and not expr.get("distinct"):
            yield from ("rows", "records", "observations")

    before = [name for name in names if key(pair[1]) in labels(name)]
    suffix = key((right["unit"] or "") + line[right.end():right.end() + 128])
    after = [name for name in names if any(label and re.match(re.escape(label) + r"(?!\w)", suffix)
                                          for label in labels(name))]
    return (before[0], after[0]) if len(before) == len(after) == 1 else None


def _paired_measure(line: str, start: int, ref: NumberReference, table: QueryTable) -> str | None:
    """Check both positions so one repair can correct a transposed pair."""
    term = None
    for left, right in pairwise(_CITATION.finditer(line)):
        if left.start() > start:
            break
        if start not in (left.start(), right.start()) or not (names := _postfix_pair(line, left, right, table)):
            continue
        first = start == left.start()
        try:
            other = NumberReference.model_validate_json((right if first else left)["ref"])
        except ValidationError:
            continue  # The regular check reports the malformed reference.
        if (ref.column != names[0 if first else 1] or other.query_ref != ref.query_ref
                or other.row != ref.row or other.period != ref.period):
            raise AnalysisEvidenceError("[invalid_reference] [metric_mismatch] Match both labels to their own "
                                        "columns in one row. Check row counts separately from distinct entities.")
        if not first:
            term = names[1]  # The first cell keeps its original prefix and unit checks.
    return term


def check_cell_context(line: str, start: int, end: int, ref: NumberReference,
                       table: QueryTable | None = None, *, header: str = "") -> None:
    """Use the same period, metric and unit checks before saving and during final verification."""
    visible = _COMMENT.sub(lambda m: " " * len(m[0]), line)
    for text, position in ((visible, start), (header, 0)):
        if not _matches_period(_period_near(text, position), ref.period):
            raise AnalysisEvidenceError("[period_mismatch] Cite a row for the stated date or period.")
        years = list(re.finditer(r"(?<!\d)(\d{4})\s*年", _mask_calendar(text)))
        if years:
            year = next((match[1] for match in reversed(years) if match.end() <= position), years[0][1])
            if not re.search(r"(?<!\d)" + year + r"(?!\d)", ref.period):
                raise AnalysisEvidenceError("[period_mismatch] Cite a row for the stated year.")
    if re.search(r"(?<!\d)\d{4}-\d{1,2}(?:-\d{1,2})?(?!\d)", _mask_calendar(ref.period)):
        raise AnalysisEvidenceError("[period_mismatch] Use a valid date or a real non-calendar scope.")
    term = _equation_term(line, start, ref, table)
    if term is None and table and not header:
        term = _paired_measure(line, start, ref, table)
    check_measure(visible[:start] if term is None else term, visible[end:], header, ref, table)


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


def _code_has_unit(code: re.Match[str]) -> bool:
    return any(_CODE_UNIT.fullmatch(part) for part in (code["prefix"], code[0].partition(".")[2]) if part)


def _entity_labels(line: str) -> list[tuple[str, int, int]]:
    labels = [(match["value"], *match.span("value")) for match in _IDENTIFIER.finditer(line)
              if not _DISPLAY_UNIT.match(line, match.end()) and not _MIXED_CODE.fullmatch(match["value"])]
    for code in _MIXED_CODE.finditer(line):
        if _code_has_unit(code) or _DISPLAY_UNIT.match(line, code.end()):
            continue
        labels.append((code[0], *code.span()))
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
                # A period key attests its own row only. It cannot turn an
                # uncited number elsewhere into an ordinary text identifier.
                if row[index] in outstanding and not (
                    table.columns[index].casefold() == "period" and _MIXED_CODE.fullmatch(row[index])
                ):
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


def draft_counts(lines: list[str], goal: str = "") -> dict[str, int]:
    """Syntax counts only. A reference may still fail provenance or period checks."""
    def mask(match):
        return " " * len(match[0])

    marked = unmarked = 0
    for line in lines:
        remaining, count = _CITATION.subn(mask, line)
        marked += count
        try:
            if is_task_condition(line, goal):
                continue
            if span := proposal_span(line, _CITATION, _NUMBER):
                start, end = span
                remaining = remaining[:start] + " " * (end-start) + remaining[end:]
        except AnalysisEvidenceError:
            pass  # Invalid declarations remain candidates. Only verification can accept them.
        remaining = _mask_calendar(_NON_AMOUNT.sub(mask, _COMMENT.sub(mask, remaining)))
        unmarked += sum(1 for _ in _NUMBER.finditer(remaining))
    return {"inline_citations": marked, "unmarked_candidates": unmarked}


def draft_amounts(line: str) -> dict[int, re.Match[str]]:
    """One-based offsets in the saved line. Exclude dates, labels and existing citations."""
    def mask(m):
        return " " * len(m[0])

    visible = _COMMENT.sub(mask, _CITATION.sub(mask, line))
    for _, start, end in _entity_labels(visible):
        visible = visible[:start] + " " * (end - start) + visible[end:]
    remaining = _mask_calendar(_NON_AMOUNT.sub(mask, visible))
    return {m.start() + 1: m for m in islice(_NUMBER.finditer(remaining), 32)
            if not m.start() or not re.match(r"[A-Za-z\d_.]", line[m.start() - 1])}


def cite_draft_amounts(line: str, bindings: dict[int, str]) -> str:
    """Only attach a resolved preview reference. Never replace the author's amount or unit."""
    amounts = draft_amounts(line)
    visible = _COMMENT.sub(lambda m: " " * len(m[0]), line)
    for column, bound in sorted(bindings.items(), reverse=True):
        match = amounts.get(column)
        citation = _CITATION.fullmatch(bound)
        if not match or not citation:
            raise AnalysisEvidenceError("position")
        ref = NumberReference.model_validate_json(citation["ref"])
        if not _matches_period(_period_near(visible, match.start()), ref.period):
            raise AnalysisEvidenceError("period")
        displayed, measured = decimal(match[0]), decimal(citation["value"])
        if displayed != measured:
            kind = _number_kind(visible, match.start(), match.end())
            raise AnalysisEvidenceError(_mismatch_kind(displayed, measured, kind))
        check_cell_context(line, match.start(), match.end(), ref)
        unit = _DISPLAY_UNIT.match(line, match.end())
        end = unit.end() if unit else match.end()
        marker = bound[citation.end("value"):]
        if not _CITATION.match(line[:end] + marker, match.start()):
            raise AnalysisEvidenceError("position")
        line = line[:end] + marker + line[end:]
    return line


def _reference_placement_hint(line: str, default: str = _REFERENCE_PLACEMENT) -> str:
    if _CHOICE_REFERENCE.fullmatch(line):
        return _CHOICE_REFERENCE_HINT
    marker = _REFERENCE_MARKER.search(line)
    if not marker or marker[0].lower().endswith("history"):
        return default
    # Describe the submitted syntax only. Never copy a label, SQL data or
    # a model-provided JSON field into validator feedback.
    prefix = line[:marker.start()].rstrip()
    if re.search(r"(?:\*{1,2}|_{1,2}|[.,;:!?，。：；、)）])$", prefix):
        issue = "Move the marker before the closing characters."
    elif not re.search(rf"\d(?:[ \t]*(?:{_UNIT}))?$", prefix):
        issue = "For a text label, cite the query in result evidence."
    else:
        issue = "Check single-line comment delimiters and JSON."
    return default + " " + issue


def draft_marker_hints(lines: dict[int, str]) -> list[str]:
    """Bounded placement feedback for edits. Never include generated labels or data."""
    hints = []
    for number, line in lines.items():
        remaining = _CITATION.sub(lambda m: " " * len(m[0]), line)
        for marker in _REFERENCE_MARKER.finditer(remaining):
            if marker[0].lower().endswith("history"):
                continue
            # Keep the original positions but mask earlier markers so the hint
            # refers to this occurrence rather than the first one on the line.
            prefix = _REFERENCE_MARKER.sub(lambda m: " " * len(m[0]), remaining[:marker.start()])
            hint = _reference_placement_hint(prefix + remaining[marker.start():], default="").strip()
            if hint:
                hints.append(f"Line {number}, column {marker.start()+1}: {hint}")
            if len(hints) == 6:
                return hints
    return hints


def _line_period(_: int, text: str, start: int) -> ReportPeriod | None:
    return _period_near(text, start)


async def _reference_table(evidence: AnalysisEvidence, ref: str) -> QueryTable:
    try:
        return await evidence.table(ref)
    except (AnalysisEvidenceError, HarnessError, ValidationError, UnicodeError, csv.Error) as error:
        raise AnalysisEvidenceError(
            "[invalid_reference] [query_evidence_unavailable] Use a successful query receipt and its locked CSV from this task."
        ) from error


async def align_draft_markers(line: str, evidence: AnalysisEvidence) -> tuple[str, int]:
    """Move only the author's own comment over adjacent closing characters. Never infer a source."""
    parts, end, count = [], 0, 0
    visible = _COMMENT.sub(lambda m: " " * len(m[0]), line)
    periods = list(_calendar_matches(visible))
    if len(periods) != 1:
        return line, 0  # An undated or multi-period line needs an explicit author decision.
    period = _period(periods[0])
    amounts = _mask_calendar(visible)
    for match in _LATE_MARKER.finditer(line):
        if amounts[match.start():match.end("value")] != match["value"]:
            continue
        try:
            ref = NumberReference.model_validate_json(match["ref"])
            if not _matches_period(period, ref.period):
                continue
            table = await evidence.table(ref.query_ref)
            if decimal(match["value"]) != decimal(table.number(ref)):
                continue
        except (StaleLease, ActionConflict):
            raise
        except ARCHIVE_QUERY_ERRORS:
            continue  # Keep the original for normal draft feedback and final verification.
        parts.extend([line[end:match.start("closing")], match["marker"],
                      line[match.start("closing"):match.start("marker")]])
        end = match.end()
        count += 1
    return "".join([*parts, line[end:]]), count


def _check_row_identifier(layout, line: str, table: QueryTable, row: int) -> None:
    # SQL results have no declared key. Only reject a known label from another row.
    headers = [name.strip() for name in layout.headers]
    for name, (left, right) in zip(headers, layout.cells, strict=True):
        if (not re.search(r"(?:^|_)(?:id|sku|code|symbol|ticker|identifier|part_number|serial_number)$", name, re.I)
                or headers.count(name) != 1 or table.columns.count(name) != 1
                or name in table.record.series_numeric_columns):
            continue
        label = line[left:right].strip()
        if wrapped := re.fullmatch(r"(\*{1,3}|_{1,3}|`)(\S(?:.*\S)?)\1", label):
            label = wrapped[2]
        index = table.columns.index(name)
        if label and label != table.rows[row][index] and any(other[index] == label for other in table.rows):
            raise AnalysisEvidenceError(
                "[invalid_reference] [identifier_mismatch] Cite the identifier and measure from the same query row."
            )


_PROJECTED = re.compile(r"dara_table_([1-8])_[a-f0-9]{12}_[0-9]+_[0-9]+")
PROJECTED_MARKER = re.compile(r'<!-- da-ref: \{"label":"' + _PROJECTED.pattern + '"')
_UNSTABLE_LABEL = re.compile(r"(?<!\w)_|_(?!\w)|  |[\u115f\u1160\u3164\uffa0]")
_PROJECTION_ERROR = ("[invalid_reference] [table_projection] Keep the complete keyed table with its original "
                     "labels and rows. Use the offered table token or cite cells separately.")
_NON_MARKDOWN_BREAK = re.compile(r"[\v\f\x1c-\x1e\x85\u2028\u2029]")


def check_projection_breaks(text: str) -> None:
    # splitlines() treats these as line breaks, but GFM can continue the previous table across them.
    if _NON_MARKDOWN_BREAK.search(text):
        for paragraph in re.split(r"\n[ \t]*\n", text.replace("\r\n", "\n")):
            if _NON_MARKDOWN_BREAK.search(paragraph) and PROJECTED_MARKER.search(paragraph):
                raise AnalysisEvidenceError(_PROJECTION_ERROR)


def markdown_content(line: str) -> bool:
    return bool(line.strip(" \t\r"))


def projected_table(table: QueryTable, metrics: list[str], block: int) -> list[str]:
    """Render the same complete, keyed CSV projection for authoring and verification."""
    columns, rows = table.columns, table.rows
    numeric = table.record.series_numeric_columns
    keys = [name for name in columns if name != "period" and name not in numeric]
    if (len(keys) != 1 or columns.count("period") != 1 or len(columns) != len(set(columns))
            or len(rows) != table.record.row_count or table.record.row_count_capped
            or not metrics or len(rows) * len(metrics) > 128 or len(set(metrics)) != len(metrics)
            or any(name not in columns or name not in numeric or name == "period" for name in metrics)
            or any(not re.fullmatch(r"[^\W\d][\w ]{0,63}", name) or _UNSTABLE_LABEL.search(name)
                   or name != name.strip() for name in keys + metrics)):
        raise AnalysisEvidenceError(_PROJECTION_ERROR)
    positions = [columns.index(name) for name in metrics]
    period, entity = columns.index("period"), columns.index(keys[0])
    lines = ["| period | " + " | ".join(keys + metrics) + " |", "|---" * (2 + len(metrics)) + "|"]
    selection = canonical_hash([table.ref, metrics])[-12:]
    seen = set()
    bands = table.keyed_bands
    for n, row in enumerate(rows):
        when, who = row[period], row[entity]
        scope = when if bands else next((_period(m) for m in _calendar_matches(when) if m[0] == when), None)
        if (not scope or not scope[0] or (scope, who) in seen
                or (bands and (not any(c.isalpha() for c in who) or any(c.isnumeric() for c in who)))
                or period_problem(when) or period_problem(who) or who != who.strip()
                or not re.fullmatch(r"[\w .,&'’()+/-]+", who) or _UNSTABLE_LABEL.search(who)
                or not any(row[j] for j in positions)):
            raise AnalysisEvidenceError(_PROJECTION_ERROR)
        seen.add((scope, who))
        cells = [when, who]
        for j in positions:
            if row[j] == "":
                cells.append("—")
                continue
            ref = NumberReference(label=f"dara_table_{block}_{selection}_{n}_{j}", query_ref=table.ref,
                                  column=columns[j], row=n, period=when)
            value = table.number(ref)
            if len(value) > 40 or not re.fullmatch(_NUMBER_TEXT, value):
                raise AnalysisEvidenceError(_PROJECTION_ERROR)
            cells.append(value + "<!-- da-ref: " + ref.model_dump_json() + " -->")
        lines.append("| " + " | ".join(cells) + " |")
    return lines


async def verify_numbers(
    evidence: AnalysisEvidence, text: str, *,
    period_at: Callable[[int, str, int], ReportPeriod | None] = _line_period,
    draft_issues: list[str] | None = None,
) -> list[str]:
    """Always raise on failure. Draft review can also collect subsequent line errors."""
    from .analysis_periods import ReportPeriods

    check_projection_breaks(text)
    periods = ReportPeriods(text)
    checked_rows: dict[int, bool] = {}  # Line number to verified interval-band projection.
    published = None
    used: list[str] = []
    tables: list[QueryTable] | None = None
    lines = text.splitlines()
    visible_lines = [_COMMENT.sub(lambda m: " " * len(m[0]), line) for line in lines]
    labels_by_line = [_entity_labels(line) for line in visible_lines]
    label_values = {label for labels in labels_by_line for label, _, _ in labels}
    proved: set[str] = set()
    table_fields: set[str] = set()

    async def check_line(index: int, line: str, visible: str, labels: list[tuple[str, int, int]]) -> None:
        nonlocal tables, proved, label_values, published, table_fields
        adjacent = table_fields
        if line.strip():
            table_fields = set()
        try:
            if is_task_condition(line, getattr(getattr(evidence, "task", None), "goal", "")):
                return
            proposed = proposal_span(line, _CITATION, _NUMBER)
        except AnalysisEvidenceError as error:
            raise AnalysisEvidenceError(f"line {index + 1}, column 1: {error}") from error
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
        verified = []
        citations = list(_CITATION.finditer(line))
        for citation in citations:
            location = f"line {index + 1}, column {citation.start() + 1}"
            try:
                ref = NumberReference.model_validate_json(citation["ref"])
            except ValidationError as error:
                path = error.errors(include_input=False)[0]["loc"]
                field = path[0] if path and path[0] in NumberReference.model_fields else "JSON"
                raise AnalysisEvidenceError(f"{location}: [invalid_reference] Invalid da-ref {field}.") from error
            try:
                table = await _reference_table(evidence, ref.query_ref)
                if index not in checked_rows and (block := _PROJECTED.fullmatch(ref.label)):
                    # A label requests a stricter check. Only the task's locked CSV supplies the data.
                    start = index - ref.row - 2
                    headers = periods.metric_headers.get(start, [])
                    expected = projected_table(table, headers[1:], int(block[1]))
                    end = start + len(expected)
                    if published is None:
                        published = analysis_text(text)
                    # GFM also consumes short, wide and unpiped continuation rows. HTML blocks
                    # can hide a correct table. Never accept an identity lost to display redaction.
                    if (lines[start:end] != expected or (end < len(lines) and markdown_content(lines[end]))
                            or any("|" in line for line in takewhile(markdown_content, reversed(lines[:start])))
                            or any(re.match(r"^\s*<[!?/a-zA-Z]", line) for line in visible_lines[:start])
                            or _COMMENT.sub("", "\n".join(expected)) not in published):
                        raise AnalysisEvidenceError(_PROJECTION_ERROR)
                    checked_rows.update(dict.fromkeys(range(start + 2, end), table.keyed_bands))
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
                if index in periods.rows:
                    _check_row_identifier(periods.rows[index], visible_lines[index], table, ref.row)
                check_cell_context(line, *citation.span("value"), ref, table,
                                   header=periods.header(index, citation.start()))
            except AnalysisEvidenceError as error:
                raise AnalysisEvidenceError(f"{location}: {error}") from error
            evidence.use_columns(ref.query_ref, [ref.column])
            used.append(ref.query_ref)
            periods.record_offset(ref, table)
            verified.append(ref)
        remaining = _CITATION.sub(lambda m: " " * len(m[0]), line)
        # Digits inside a literal SQL identifier are metadata only if the exact
        # column is cited in its own cell. The row still undergoes full verification.
        headers = periods.metric_headers.get(index)
        if headers and "<!--" not in line and any(ch.isdigit() for ch in remaining):
            for col, name in enumerate(headers, 1):
                if not re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]*", name):
                    break
                token = None
                row_index = index + 2
                while row_index in periods.rows:
                    left, right = periods.rows[row_index].cells[col]
                    item = lines[row_index][left:right].strip()
                    if item != "—":
                        token = _CITATION.fullmatch(item)
                        break
                    row_index += 1
                if not token:
                    break
                try:
                    if NumberReference.model_validate_json(token["ref"]).column != name:
                        break
                except ValidationError:
                    break
            else:
                remaining = ""
        # Only the first nonblank line after a table may name its fields.
        # Require a verified cell under the exact header, not merely a SQL alias.
        if index in periods.rows:
            if index + 1 not in periods.rows:
                table_fields = {ref.column for ref, token in zip(verified, citations, strict=True)
                                if periods.header(index, token.start()).strip() == ref.column}
        elif verified or adjacent:
            bound = {token.start(): ref.column for ref, token in zip(verified, citations, strict=True)}
            # A quoted identifier names only the immediately following verified value.
            for label in re.finditer(r"(?<!\S)`([A-Za-z][A-Za-z0-9_]{1,63})`[ \t]+(?:is|was)[ \t]+", line):
                name = label[1]
                if name == bound.get(label.end()) and "_" in name and any(ch.isdigit() for ch in name):
                    remaining = remaining[:label.start(1)] + " " * len(name) + remaining[label.end(1):]
            names = set(bound.values())
            for label in re.finditer(
                    r"(?<![\w.])([a-zA-Z][a-zA-Z0-9_]{1,63})(?= (column|measure|metric|field)\b)", remaining):
                name = label[1]
                from_table = (name in adjacent and "|" not in line and label[2] in ("column", "field")
                              and (not label.start() or remaining[label.start()-1].isspace())
                              and remaining[label.end(2):label.end(2)+1] not in {"-", "−", "–", "‑"})
                if (name in names or from_table) and "_" in name and any(ch.isdigit() for ch in name):
                    remaining = remaining[:label.start()] + " " * len(name) + remaining[label.end():]
        remaining = periods.mask_event_labels(index, remaining, citations, verified)
        try:
            remaining = periods.mask_relative_axis(index, remaining, verified, paired=checked_rows.get(index, False))
        except AnalysisEvidenceError as error:
            raise AnalysisEvidenceError(f"line {index + 1}, column 1: {error}") from error
        if proposed:
            start, end = proposed
            remaining = remaining[:start] + " " * (end - start) + remaining[end:]
        if marker := _REFERENCE_MARKER.search(remaining):
            hint = _reference_placement_hint(remaining)
            raise AnalysisEvidenceError(f"line {index + 1}, column {marker.start() + 1}: {hint}")
        if labels:
            remaining = _mask_proven_labels(remaining, labels, proved)
            for label, start, end in labels:
                if remaining[start:end].strip() and _MIXED_CODE.fullmatch(label):
                    raise AnalysisEvidenceError(
                        f"line {index + 1}, column {start + 1}: [unverified_identifier] "
                        "Copy the full identifier from a text field, or use a period key in its own cited table row."
                    )
        remaining = _NON_AMOUNT.sub(lambda m: " " * len(m[0]), remaining)
        remaining = _mask_calendar(remaining)
        if vague := re.search(r"\b(?:early|mid|late)-\d{4}\b(?![-.]\d)", remaining, re.I):
            raise AnalysisEvidenceError(
                f"line {index + 1}, column {vague.start() + 1}: [period_mismatch] "
                "Cite dated values or omit the vague year."
            )
        literals = _NUMBER.finditer(remaining)
        for literal in literals:
            if tables is None:
                tables = await evidence.valid_query_tables()
            try:
                matching = _fallback_evidence(literal[0], period_at(index, visible, literal.start()), tables)
            except AnalysisEvidenceError as error:
                raise AnalysisEvidenceError(f"line {index + 1}, column {literal.start() + 1}: {error}") from error
            if isinstance(matching, str):
                kind = _number_kind(visible, literal.start(), literal.end())
                if matching == "ambiguous_cell":
                    # Only locate other unmarked literals. Their periods and
                    # values have not been verified, so never suggest a cell.
                    others = ", ".join(str(m.start() + 1) for m in islice(literals, 3))
                    extra = f" Also check uncited numbers at columns {others} on this line." if others else ""
                    raise AnalysisEvidenceError(
                        f"line {index + 1}, column {literal.start() + 1}: [uncited_{kind}:{matching}] "
                        "Multiple numeric cells are in scope. Cite exactly one source cell per claim "
                        "with da-ref or number_refs, even if the values differ." + extra
                    )
                if matching == "no_same_period_cell":
                    raise AnalysisEvidenceError(
                        f"line {index + 1}, column {literal.start() + 1}: [uncited_{kind}:{matching}] "
                        "No eligible same-period evidence cell. Check for one period column and a numeric "
                        "cell in a row for the stated period. Cite verified evidence or omit the unsupported amount."
                    )
                raise AnalysisEvidenceError(
                    f"line {index + 1}, column {literal.start() + 1}: [uncited_{kind}:{matching}] "
                    "a number needs exactly one matching same-period evidence cell. "
                    "Use da-ref in Markdown or number_refs in render text, with the query ID, column, zero-based row, and period."
                )
            table, cell = matching
            try:
                periods.check_band_source(index, cell)
                check_cell_context(line, *literal.span(), cell, table, header=periods.header(index, literal.start()))
            except AnalysisEvidenceError as error:
                raise AnalysisEvidenceError(f"line {index + 1}, column {literal.start() + 1}: {error}") from error
            evidence.use_columns(cell.query_ref, [cell.column])
            used.append(cell.query_ref)

    # A fragment beginning on the next row would lose its table header and
    # period axis. Keep the original document and visit each line only once.
    first = None
    for index, row in enumerate(zip(lines, visible_lines, labels_by_line, strict=True)):
        try:
            await check_line(index, *row)
        except AnalysisEvidenceError as error:
            if draft_issues is None or not str(error).startswith("line "):
                raise
            if first is None:
                first = error
            else:
                draft_issues.append(str(error))
                if len(draft_issues) >= 4:
                    break
    if first is not None:
        raise first
    periods.check_windows()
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
