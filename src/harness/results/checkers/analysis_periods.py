"""Locate the visible period of a value in a V5 report."""
from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass

from .analysis_claims import _unit
from .analysis_evidence import AnalysisEvidenceError, NumberReference, QueryTable
from .analysis_numbers import (
    ReportPeriod, _calendar_matches, _code_has_unit, _DISPLAY_UNIT, _MIXED_CODE, _period, _period_near,
)

_COMMENT_BLOCK = re.compile(r"<!--.*?(?:-->|\Z)", re.DOTALL)
_PIPE = re.compile(r"\\.|(\|)")
_DELIMITER = re.compile(r":?-+:?")
_FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})")
_BLOCK_START = re.compile(r"^ {0,3}(?:>|#{1,6}(?:[ \t]|$)|[-+*][ \t]|\d{1,9}[.)][ \t]|</?[A-Za-z])")
_RAW_BLOCK = re.compile(r"^ {0,3}<(pre|script|style|textarea)(?=[\s>]|$)", re.I)
_OFFSET_NUMBER = r"[+−-]?(?:0|[1-9]\d{0,3})"
_OFFSET = rf"[HTDWMQY]{_OFFSET_NUMBER}"
_EVENT_OFFSET = rf"(?:[HTDWMQY]|(?i:day|week|month|quarter|year) ){_OFFSET_NUMBER}"
_DESCRIBED_OFFSET = re.compile(
    r"(T[+−-][1-9]\d{0,3}) (day|week|month|quarter|year)s? (before|after) ([a-zA-Z]+(?:[ -][a-zA-Z]+){0,9})"
)
_INDEX = re.compile(r"((?:rel(?:ative)?|offset|step) )?(0|[+−-]?[1-9]\d{0,3})", re.I)
_POSITION = rf"[ \t]+(?:at|in|on)[ \t]+({_EVENT_OFFSET})(?![\w+−%％-]|\.\d)"
_AT_OFFSET = re.compile(rf"(?:[ \t]+(?i:pp))?{_POSITION}")
_SHARE_OFFSET = re.compile(rf"[ \t]+of[ \t]+[a-zA-Z]+{_POSITION}")
_WINDOW = re.compile(rf"(?<=\()({_EVENT_OFFSET}) (?:to|–) ({_EVENT_OFFSET})(?=\)|,[ \t]+[^()\r\n]*\))")
_SPAN_UNIT = r"(?:days?|weeks?|months?|quarters?|years?)"
_BOUND = r"[+\-−]?\d{1,4}"
_EVENT_NAME = r"[a-z]+(?:[ -][a-z]+){0,9}"
_RELATIVE_BUCKET = re.compile(
    rf"(?:(?P<name>[a-z][a-z -]{{0,39}}):? )?{_SPAN_UNIT} (?P<start>{_BOUND})(?: (?:to|–) (?P<end>{_BOUND}))?"
    rf"(?: (?P<side>before|after) (?P<event>{_EVENT_NAME})| \((?P<phase>{_EVENT_NAME})\))?", re.I,
)
_NAMED_WINDOW = re.compile(
    r"(?:[a-z][a-z -]{0,39}: )?"
    rf"(?:(?:first|last) [1-9]\d{{0,3}} (?:(?P<qualifier>[a-z]+(?:-[a-z]+)*) )?{_SPAN_UNIT}"
    rf"|[1-9]\d{{0,3}} {_SPAN_UNIT} (?:before|after) [a-z][a-z -]*)", re.I,
)


def _relative_bucket(axis: str) -> bool:
    """Recognize one ordered time interval, never an amount or a second numeric claim."""
    match = _RELATIVE_BUCKET.fullmatch(axis)
    if not match:
        return False
    first = int(match["start"].replace("−", "-"))
    last = int((match["end"] or match["start"]).replace("−", "-"))
    if first > last:
        raise AnalysisEvidenceError("[period_mismatch] Use an ordered relative period.")
    if match["phase"] and not match["end"]:
        return False
    if match["side"]:
        before = match["side"].casefold() == "before"
        if not (last < 0 if before else first > 0 and match["start"].startswith("+")):
            raise AnalysisEvidenceError("[period_mismatch] Match the event direction to the cited period.")
    # A phase is a label, not a second direction or a unit of measurement.
    description = match["phase"] or match["event"]
    if description and (_unit(description) or re.search(r"\b(?:before|after)\b", description, re.I)):
        return False
    return not match["name"] or bool(match["end"] and not _unit(match["name"]))


def _offset(label: str) -> tuple[str, int]:
    axis, space, value = label.partition(" ")
    if not space:
        axis, value = label[0], label[1:]
    return axis.casefold(), int(value.replace("−", "-"))


def _event_key(label: str) -> tuple[str, int] | None:
    if match := _DESCRIBED_OFFSET.fullmatch(label):
        return _offset(match[1])
    return _offset(label) if re.fullmatch(_EVENT_OFFSET, label) else None


def _event_axis(labels: list[str]) -> Counter[tuple[str, int]]:
    counts: Counter[tuple[str, int]] = Counter()
    # A shortened T label has to identify one row, time unit and event.
    series = set()
    for item in labels:
        key = _event_key(item)
        if key is not None:
            counts[key] += 1
        if re.match(r"T[+−-]\d+ ", item):
            match = _DESCRIBED_OFFSET.fullmatch(item)
            if not match or key is None or (key[1] < 0) != (match[3] == "before"):
                series.add(None)
            else:
                series.add((match[2], match[4].casefold()))
    if None in series or len(series) > 1:
        return Counter({key: count for key, count in counts.items() if key[0] != "t"})
    return counts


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


def _merge_periods(periods: list[ReportPeriod], conflict: str) -> ReportPeriod | None:
    months = {month for _, month, _ in periods}
    years = {year for year, _, _ in periods if year}
    days = {day for _, _, day in periods if day is not None}
    if len(months) > 1 or len(years) > 1 or len(days) > 1:
        raise AnalysisEvidenceError(f"[period_mismatch] {conflict}. State one unambiguous date or period.")
    if months:
        return next(iter(years), ""), next(iter(months)), next(iter(days), None)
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
        self.metric_headers: dict[int, list[str]] = {}
        self._axes: dict[str, Counter[tuple[str, int]]] = {}
        self._ordinal: dict[str, bool] = {}
        self._bands: set[str] = set()
        self._lines = lines
        self._band_rows: dict[int, tuple[str, int]] = {}
        self._cited_offsets: dict[tuple[str, str], set[tuple[str, int]]] = {}
        self._windows: list[tuple[int, re.Match[str]]] = []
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
                if index == delimiter_index + 1 and headings[0].strip().casefold() == "period":
                    self.metric_headers[index-2] = [h.strip() for h in headings[1:]]
            else:
                headings = []

    def header(self, index: int, position: int) -> str:
        row = self.rows.get(index)
        if row is None:
            return ""
        return next((row.headers[n] for n, (start, end) in enumerate(row.cells)
                     if start <= position < end), "")

    def record_offset(self, ref: NumberReference, table: QueryTable) -> None:
        if re.fullmatch(r"<\d+|\d+(?:[-–]\d+|\+)", ref.period) and table.grouped_bands:
            self._bands.add(ref.query_ref)
        # A bare integer is a scope only on a consecutive, zero- or
        # one-based axis. A singleton or a column of amounts proves no index.
        if (axis := _INDEX.fullmatch(ref.period)) and ref.query_ref not in self._ordinal:
            pos = table.columns.index("period")
            keys = [row[pos] for row in table.rows]
            values = [int(item[2].replace("−", "-")) for key in keys
                      if (item := _INDEX.fullmatch(key)) and item[1] == axis[1]]
            self._ordinal[ref.query_ref] = (
                len(values) == len(keys) > 1 and (0 in values or min(values) == 1)
                and abs(values[-1] - values[0]) == len(values) - 1
                and all(abs(a - b) == 1 for a, b in zip(values, values[1:]))
            )
        key = _event_key(ref.period)
        if key is None:
            return
        # A positive offset may omit the sign, but only on an unambiguous axis.
        if ref.query_ref not in self._axes:
            pos = table.columns.index("period")
            self._axes[ref.query_ref] = _event_axis([row[pos] for row in table.rows])
        if self._axes[ref.query_ref][key] == 1:
            self._cited_offsets.setdefault((ref.query_ref, ref.column), set()).add(key)

    def mask_event_labels(self, index: int, text: str, citations: list[re.Match[str]],
                          verified: list[NumberReference]) -> str:
        """A trailing event label also binds earlier values in the same unqualified clause."""
        earlier = []
        prior_end = 0
        for citation, ref in zip(citations, verified, strict=True):
            gap = text[prior_end:citation.start()]
            if re.search(r"[;|。；!?！？]|\.(?:\s|$)|\b(?:versus|vs|compared (?:with|to))\b", gap, re.I):
                earlier.clear()
            prior_end = citation.end()
            end = citation.end()
            unit = _DISPLAY_UNIT.match(text, end)
            after_unit = unit.end() if unit else end
            label = _AT_OFFSET.match(text, after_unit)
            if not label:
                # Read the percentage and its denominator before masking other citations as whitespace.
                displayed = (citation["unit"] or "") + citation.string[end:after_unit]
                if displayed.strip() in {"%", "％", "percent"}:
                    label = _SHARE_OFFSET.match(citation.string, after_unit)
            if not label:
                earlier.append(ref)
                continue
            key = _offset(label[1])
            group = [*earlier, ref] if " " in label[1] else [ref]
            earlier.clear()
            if (any(_event_key(item.period) != key
                    or (label[1] != item.period and self._axes[item.query_ref][key] != 1) for item in group)
                    or _DISPLAY_UNIT.match(text, label.end()) or re.match(r"\s*pp\b", text[label.end():], re.I)):
                raise AnalysisEvidenceError(
                    f"line {index + 1}, column {label.start(1) + 1}: [period_mismatch] Match the cited row offset.")
            text = text[:label.start(1)] + " " * len(label[1]) + text[label.end(1):]
        # A parenthesized interval can precede the cells which attest its endpoints.
        for span in _WINDOW.finditer(text):
            self._windows.append((index, span))
            text = text[:span.start()] + " " * len(span[0]) + text[span.end():]
        return text

    def check_windows(self) -> None:
        for index, span in self._windows:
            left, right = _offset(span[1]), _offset(span[2])
            if (left[0] != right[0] or left[1] > right[1]
                    or not any({left, right} <= axis for axis in self._cited_offsets.values())):
                raise AnalysisEvidenceError(
                    f"line {index + 1}, column {span.start() + 1}: [period_mismatch] "
                    "Cite both endpoints from one series.")

    def _record_band(self, index: int, indent: int, ref: NumberReference) -> None:
        # A wrapped Markdown list item, including a lazy continuation,
        # still describes the group named in its first line.
        blank = False
        for i in range(index, len(self._lines)):
            line = self._lines[i]
            if not line.strip():
                blank = True
                continue
            # A nested list, table or paragraph is still part of the item.
            if i != index and not line.expandtabs(4).startswith(" " * indent):
                new_block = _BLOCK_START.match(line) and not line.lstrip().startswith("<")
                if blank or new_block or _FENCE.match(line) or i in self.rows:
                    break
            blank = False
            self._band_rows[i] = (ref.query_ref, ref.row)

    def check_band_source(self, index: int, ref: NumberReference) -> None:
        if index in self._band_rows and self._band_rows[index] != (ref.query_ref, ref.row):
            raise AnalysisEvidenceError("[period_mismatch] Keep the list item in the cited band.")

    def mask_relative_axis(self, index: int, text: str, verified: list, *, paired: bool = False) -> str:
        """Mask a structured axis only when attested by the row's verified measures."""
        row = self.rows.get(index)
        if not verified:
            return text
        if index in self._band_rows:
            for ref in verified:
                self.check_band_source(index, ref)
        if not row:
            # A list item may use a grouped key as its heading. Verify the
            # whole key and the source row, never a quantity in the sentence.
            heading = re.match(r"^ {0,3}[-*+] ((?i:under )\d+|<\d+|\d+(?:[-–]\d+|\+))(?= [—–] |: )", text)
            if heading and verified[0].query_ref in self._bands:
                key = re.sub("^under ", "<", heading[1], flags=re.I)
                if (len({(ref.query_ref, ref.row) for ref in verified}) != 1
                        or any(ref.period != key for ref in verified)):
                    raise AnalysisEvidenceError("[period_mismatch] Use the band from the cited row.")
                self._record_band(index, heading.start(1), verified[0])
                return text[:heading.start(1)] + " " * len(heading[1]) + text[heading.end(1):]
            return text
        header = row.headers[0].strip().casefold()
        start, end = row.cells[0]
        if header == "period":
            # Time buckets can contain numbers. Only the complete, literal
            # label shared by the verified cells in this row is a scope.
            axis = text[start:end].strip()
            code = re.fullmatch(r"([A-Z]{2,12})[-_]?\d{2,24}", axis)
            mixed = _MIXED_CODE.fullmatch(axis)
            window = _NAMED_WINDOW.fullmatch(axis)
            if named := re.fullmatch(r"([a-zA-Z][a-zA-Z -]{0,39}) \(([^():]+)\)", axis):
                if not _unit(named[1]):
                    window = _NAMED_WINDOW.fullmatch(named[2])
            relative = _relative_bucket(axis)
            if (re.fullmatch(_OFFSET, axis) or (code and not _unit(code[1], exact=True))
                    or (not code and mixed and not _code_has_unit(mixed))
                    or paired or verified[0].query_ref in self._bands
                    or (_INDEX.fullmatch(axis) and self._ordinal.get(verified[0].query_ref))
                    or relative
                    or (window and not _unit(window["qualifier"] or ""))):
                # Only a structured table key, attested by all cells in the same source row.
                if (len({(ref.query_ref, ref.row) for ref in verified}) != 1
                        or any(ref.period != axis for ref in verified)):
                    raise AnalysisEvidenceError("[period_mismatch] Use the exact key from one cited row.")
                return text[:start] + " " * (end-start) + text[end:]
            if re.fullmatch(r"(?:(?:All|Input) rows of [a-z_][a-z_0-9]*"
                            rf"|\d{{1,4}}[ _]{_SPAN_UNIT}[ _]"
                            r"(?:before|after)[ _][a-z][a-z _]*)", axis, re.I):
                if any(ref.period != axis for ref in verified):
                    raise AnalysisEvidenceError("[period_mismatch] Use the exact scope from the cited row.")
                return text[:start] + " " * (end-start) + text[end:]
            return text
        unit = re.fullmatch(r"(?:relative (day|week|month|quarter|year)s?|"
                            r"(day|week|month|quarter|year)s? relative to ([\w -]+))", header)
        label = re.fullmatch(r"\s*([+−-]?\d{1,4})(?:\s+\(onset\))?\s*", text[start:end], re.I)
        if not unit or not label:
            return text
        value = int(label[1].replace("−", "-"))
        if value and "(" in label[0]:
            return text
        scope = re.compile((unit[1] or unit[2]) + r"\s+([+−-]?\d{1,4})\s+relative to ([\w -]+)", re.I)
        if len({(ref.query_ref, ref.row, ref.period) for ref in verified}) != 1:
            raise AnalysisEvidenceError("[period_mismatch] Use one source row per relative period.")
        match = scope.fullmatch(verified[0].period.strip())
        if (not match or int(match[1].replace("−", "-")) != value
                or (unit[3] and unit[3] != match[2].casefold())):
            raise AnalysisEvidenceError("[period_mismatch] Match the row offset to the cited relative period.")
        return text[:start] + " " * (end-start) + text[end:]

    def at(self, index: int, visible: str, position: int) -> ReportPeriod | None:
        row = self.rows.get(index)
        if row is None:
            return _period_near(visible, position)
        header = self.header(index, position)
        row_period = _merge_periods([_period(match) for match in _calendar_matches(visible)],
                                    "a numeric table row has an ambiguous period")
        header_period = _merge_periods([_period(match) for match in _calendar_matches(header)],
                                       "the numeric column header has an ambiguous period")
        return _merge_periods([period for period in (row_period, header_period) if period],
                              "the table row period conflicts with its column header period")
