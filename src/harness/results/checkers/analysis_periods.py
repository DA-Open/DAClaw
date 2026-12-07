"""Locate the visible period of a value in a V5 report."""
from __future__ import annotations

import re
from dataclasses import dataclass

from .analysis_evidence import AnalysisEvidenceError
from .analysis_numbers import _PERIOD, _period, _period_near

_COMMENT_BLOCK = re.compile(r"<!--.*?(?:-->|\Z)", re.DOTALL)
_PIPE = re.compile(r"\\.|(\|)")
_DELIMITER = re.compile(r":?-+:?")
_FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})")
_BLOCK_START = re.compile(r"^ {0,3}(?:>|#{1,6}(?:[ \t]|$)|[-+*][ \t]|\d{1,9}[.)][ \t]|</?[A-Za-z])")
_RAW_BLOCK = re.compile(r"^ {0,3}<(pre|script|style|textarea)(?=[\s>]|$)", re.I)
_MONTH = tuple[str, int]


def _cells(line: str) -> list[tuple[int, int]]:
    start = len(line) - len(line.lstrip(" \t"))
    if start > 3 or "\t" in line[:start]:
        return []
    bars = [match.start() for match in _PIPE.finditer(line) if match[1]]
    if not bars:
        return []
    end = len(line.rstrip(" \t"))
    if bars[0] == start:
        start = bars.pop(0) + 1
    if bars and bars[-1] == end - 1:
        end = bars.pop()
    return list(zip([start, *(bar + 1 for bar in bars)], [*bars, end])) if start < end else []


def _merge_periods(periods: list[_MONTH], conflict: str) -> _MONTH | None:
    months = {month for _, month in periods}
    years = {year for year, _ in periods if year}
    if len(months) > 1 or len(years) > 1:
        raise AnalysisEvidenceError(conflict)
    if months:
        return next(iter(years), ""), next(iter(months))
    return None


@dataclass(frozen=True)
class _TableRow:
    cells: list[tuple[int, int]]
    headers: list[str]


class ReportPeriods:
    """Only a rectangular pipe table can provide inherited header context."""

    def __init__(self, text: str):
        visible = _COMMENT_BLOCK.sub(lambda match: re.sub(r"[^\r\n]", " ", match[0]), text)
        lines = visible.splitlines()
        cells = [_cells(line) for line in lines]
        self.rows: dict[int, _TableRow] = {}
        headings: list[str] = []
        delimiter_index = -1
        fence = ""
        raw_close = ""
        for index, line in enumerate(lines):
            if raw_close:
                if raw_close in line.lower():
                    raw_close = ""
                continue
            marker = _FENCE.match(line)
            if fence:
                if marker and marker[1][0] == fence[0] and len(marker[1]) >= len(fence) and not line[marker.end():].strip():
                    fence = ""
                continue
            if marker:
                fence, headings = marker[1], []
                continue
            raw_tag = _RAW_BLOCK.match(line)
            if raw_tag:
                closer = f"</{raw_tag[1].lower()}>"
                raw_close = "" if closer in line.lower() else closer
                headings = []
                continue
            if index == delimiter_index:
                continue
            row = cells[index]
            if not row or _BLOCK_START.match(line):
                headings = []
                continue
            next_index = index + 1
            if next_index < len(lines) and len(row) == len(cells[next_index]) and all(
                _DELIMITER.fullmatch(lines[next_index][start:end].strip())
                for start, end in cells[next_index]
            ):
                headings = [line[start:end] for start, end in row]
                delimiter_index = next_index
            elif len(headings) == len(row):
                self.rows[index] = _TableRow(row, headings)
            else:
                headings = []

    def at(self, index: int, visible: str, position: int) -> _MONTH | None:
        row = self.rows.get(index)
        if row is None:
            return _period_near(visible, position)
        column = next((n for n, (start, end) in enumerate(row.cells) if start <= position < end), None)
        header = row.headers[column] if column is not None else ""
        row_period = _merge_periods([_period(match) for match in _PERIOD.finditer(visible)],
                                    "a numeric table row has an ambiguous period")
        header_period = _merge_periods([_period(match) for match in _PERIOD.finditer(header)],
                                       "the numeric column header has an ambiguous period")
        return _merge_periods([period for period in (row_period, header_period) if period],
                              "the table row period conflicts with its column header period")
