"""Rebuild chart and report bytes from scoped receipts for rendering and verification."""
from __future__ import annotations

import csv
import hashlib
import json
import re
from collections import Counter
from dataclasses import dataclass
from typing import Annotated, Literal

from agent.data_agent import document, viz
from agent.data_agent.artifacts import ResultTable
from pydantic import BaseModel, Field, ValidationError

from ...contracts import ActionStatus, CheckResult, HarnessError, ToolCall, ToolResult, VerificationStatus
from ...capabilities.analysis import VERSIONED_ANALYSIS
from .analysis_evidence import (
    CSV_FULL_ERROR, CSV_SELECTION_ERROR, AnalysisEvidence, AnalysisEvidenceError, CsvOutputSchema,
    NumberReference, QueryTable, decimal, requires_full_csv,
)
from .analysis_presentation import chart_projection, check_brief, check_points, citations, comparison
from .analysis_stack import stack_intent_id, stack_review_guidance
from .analysis_numbers import (
    check_projection_breaks, _CITATION, _NON_AMOUNT, _NUMBER, _NUMBERED_HEADING, _PLACEHOLDER, _fixed, _mask_calendar,
    _matches_period,
    CitationProblem, binding_problem, fill_numbers, numeric_options, requested_places, verify_numbers,
)
from .analysis_periods import ReportPeriods
from .analysis_tables import TableReference, cite_display_cells, render_table
from .density_chart import DensityStyle, density_png

ChartType = Literal["bar", "bar_horizontal", "line", "area", "pie", "scatter", "interval", "heatmap",
                    "stacked_bar", "bar_line", "stacked_bar_line", "hexbin"]

# Keep old charts replayable when an opt-in template adds layout metadata.
# The ECharts asset is versioned by its contents.
_CHART_TEMPLATE_REVISION = "3"
_LABELLED_CHART_REVISION = "4"
GRAIN_REVIEW_CHECK = "join_grain_review"
GRAIN_NOTICE_CHECK = "join_grain_unverified_notice"
GRAIN_NOTICE_TEXT = "汇总口径未核实。未能确认关联表是否导致重复累加，请核对连接键和每条记录的统计范围。"
GRAIN_OUTPUT_CHECK = "join_grain_outputs"
GRAIN_REVIEW_TEXT = "口径待核：报告引用的查询发现连接可能重复计入汇总值，请核对连接键和统计粒度。"


_AxisName = Annotated[str, Field(min_length=1, max_length=56, pattern=r"^[^\d<>{}\r\n]+$")]


class ChartAxes(BaseModel, extra="forbid"):
    x: _AxisName
    left: _AxisName
    right: _AxisName | None = None
    legend: _AxisName | None = None
    rotation: Literal[0, 45, 90] = 0


class ChartRequest(BaseModel, extra="forbid"):
    query_ref: str = Field(min_length=1)
    title: str = Field(min_length=1, max_length=500)
    subtitle: str = Field(default="", max_length=500)
    chart_type: ChartType | None = Field(default=None, description="Omit to auto-select.")
    dimension: str | None = Field(default=None, max_length=160)
    label_rows: list[Annotated[int, Field(strict=True, ge=0)]] | None = Field(
        default=None, min_length=1, max_length=8,
        description="Scatter only: label these zero-based query rows from dimension. Keep all points.")
    measures: list[str] | None = Field(default=None, min_length=1, max_length=20)
    colors: list[Annotated[str, Field(pattern=r"^#[0-9a-fA-F]{6}$")]] | None = Field(
        default=None, min_length=1, max_length=20)
    collapse_sql: bool = False
    source_mode: Literal["inline", "reference"] = "inline"
    density: DensityStyle | None = None
    axes: ChartAxes | None = None
    number_refs: list[NumberReference] = Field(default_factory=list, max_length=30)


class NarrativeSection(BaseModel, extra="forbid"):
    type: Literal["narrative"]
    text: str = Field(min_length=1, max_length=12_000)
    number_refs: list[NumberReference] = Field(default_factory=list, max_length=50)


class ChartSection(BaseModel, extra="forbid"):
    type: Literal["chart"]
    chart_ref: str = Field(min_length=1)


class TableSection(BaseModel, extra="forbid"):
    type: Literal["table"]
    query_ref: str = Field(min_length=1)
    columns: list[str] | None = Field(default=None, min_length=1, max_length=40)
    baseline: str | None = Field(default=None, max_length=8)
    headings: dict[str, Annotated[str, Field(min_length=1, max_length=120)]] | None = Field(default=None, max_length=40)


class ReportRequest(BaseModel, extra="forbid"):
    title: str = Field(min_length=1, max_length=500)
    number_refs: list[NumberReference] = Field(default_factory=list, max_length=30)
    sections: list[NarrativeSection | ChartSection | TableSection] = Field(min_length=1, max_length=30)
    layout: Literal["overview"] | None = None
    language: Literal["zh", "en"] | None = None


@dataclass(frozen=True)
class RenderedOutput:
    content: bytes
    source_refs: list[str]
    renderer_version: str | None = None
    # None in the row position denotes an entire displayed column.
    shown: frozenset[tuple[str, str, int | None]] = frozenset()


def _number(value: str):
    if not value:
        return None
    exact = decimal(value)
    as_float = float(exact)
    if decimal(str(as_float)) != exact:
        raise AnalysisEvidenceError("query measure cannot be represented without rounding in a chart")
    return as_float


def _result_table(query: QueryTable, *, chart: bool, projection: list[str] | None = None) -> ResultTable:
    names = projection if projection is not None else query.columns
    if len(set(names)) != len(names) or any(query.columns.count(name) != 1 for name in names):
        raise AnalysisEvidenceError("the requested render columns are not unique columns in this query")
    idx = [query.columns.index(name) for name in names] if projection is not None else range(len(names))
    numeric = set(query.record.series_numeric_columns)
    measure, label = ("MEASURE", "CATEGORY") if chart else ("DOUBLE", "VARCHAR")
    columns = [{"name": name, "type": measure if name in numeric else label} for name in names]
    rows = [[_number(row[i]) if chart and name in numeric else row[i] for name, i in zip(names, idx)]
            for row in query.rows]
    return ResultTable(query.ref, "sql_result", columns, rows, query.record.row_count, query_ref=query.ref,
                       stats={"source_columns": ",".join(map(str, idx))})


def _complete_table(query: QueryTable) -> None:
    if query.record.row_count_capped:
        raise AnalysisEvidenceError("query rows were capped; regroup or narrow data.query before rendering")


async def _chart_inputs(evidence: AnalysisEvidence, request: ChartRequest) -> tuple[dict, list[str], str]:
    query = await evidence.table(request.query_ref)
    _complete_table(query)
    if not query.rows or not query.record.series_numeric_columns or len(set(query.columns)) != len(query.columns):
        raise AnalysisEvidenceError("query a nonempty chart result with unique columns and numeric measures")
    if request.label_rows is not None:
        # Mask unselected labels in a display copy, never filter the points or mutate the cached receipt.
        chosen = set(request.label_rows)
        name = request.dimension
        if (request.chart_type != "scatter" or not name or name not in query.columns
                or name == "unit" or name.endswith("_unit") or name in query.record.series_numeric_columns
                or len(chosen) != len(request.label_rows) or max(chosen) >= len(query.rows)):
            raise AnalysisEvidenceError("label_rows needs distinct in-range scatter rows and a text dimension.")
        index = query.columns.index(name)
        counts = Counter(row[index] for row in query.rows)
        if any(not query.rows[i][index].strip() or counts[query.rows[i][index]] != 1 for i in chosen):
            raise AnalysisEvidenceError("label_rows must identify unique nonempty dimension values.")
        rows = [row if i in chosen else [*row[:index], "", *row[index + 1:]]
                for i, row in enumerate(query.rows)]
        query = QueryTable(query.ref, query.record, rows)
    chart_type, axes, measures, unit = chart_projection(
        query, request.chart_type, request.dimension, request.measures)
    table = _result_table(query, chart=True, projection=axes + measures)
    check_points(table, chart_type, measures)
    if chart_type == "scatter" and axes:
        table.stats["point_labels"] = axes[0]
        if request.label_rows is not None:
            table.stats["spread_labels"] = True
    if request.colors is not None:
        if chart_type not in ("stacked_bar", "bar_line", "stacked_bar_line") or len(request.colors) != len(measures):
            raise AnalysisEvidenceError("Use one hex color per ordered measure on stacked or combined bars.")
        table.stats["series_colors"] = request.colors
    if request.axes is not None:
        labels = request.axes.model_dump()
        if (chart_type not in ("stacked_bar", "bar_line", "stacked_bar_line")
                or chart_type.endswith("_line") != bool(labels["right"])):
            raise AnalysisEvidenceError("Use axes only on combined bars. Include right only for dual axes.")
        for name in (labels[key] for key in ("x", "left", "right", "legend")):
            if name is not None and (not name.strip() or not name.isprintable()):
                raise AnalysisEvidenceError("Use short printable axis labels.")
        table.stats["axes"] = labels
    evidence.use_columns(query.ref, measures)
    title, subtitle, number_sources = await _chart_text(evidence, request)
    if any(ref.query_ref == query.ref and ref.column not in measures for ref in request.number_refs):
        raise AnalysisEvidenceError("Chart labels must cite the displayed measures.")
    if chart_type == "hexbin":
        from asyncio import to_thread
        table.stats["density_png"] = await to_thread(density_png, table, request.density or DensityStyle(), title)
    elif request.density is not None:
        raise AnalysisEvidenceError("density is only valid with chart_type=hexbin.")
    context = " · ".join([*axes, *measures, *([unit] if unit else [])])
    subtitle = " — ".join(filter(None, (subtitle, context)))
    # A presentation can omit raw SQL. The immutable query binding, access checks and
    # numeric verification are identical in both modes.
    inputs = {"title": title, "result": table, "chart_type": chart_type,
              "provenance": query.record.sql if request.source_mode == "inline" else None}
    return inputs, list(dict.fromkeys([query.ref, *number_sources])), subtitle


async def _chart_text(evidence: AnalysisEvidence, request: ChartRequest):
    # Allow references to be used in either title or subtitle, never in JSON or SQL.
    title_labels = [reference for reference in request.number_refs if "{{" + reference.label + "}}" in request.title]
    subtitle_labels = [reference for reference in request.number_refs
                       if "{{" + reference.label + "}}" in request.subtitle]
    if len(set(ref.label for ref in title_labels + subtitle_labels)) != len(request.number_refs):
        raise AnalysisEvidenceError("chart number_refs must be unique and used by the title or subtitle")
    title, title_refs = await fill_numbers(evidence, request.title, title_labels)
    subtitle, subtitle_refs = await fill_numbers(evidence, request.subtitle, subtitle_labels)
    return title, subtitle, title_refs + subtitle_refs


def _script_safe_html(rendered: str) -> bytes:
    head, marker, body = rendered.partition("\n<body>")
    if not marker:
        raise AnalysisEvidenceError("the HTML renderer did not emit a document body")
    prelude, script, body = body.partition("<script>")
    if not script:
        return rendered.encode()
    decoder = json.JSONDecoder()
    prefix = "ch.setOption("
    pieces = []
    while prefix in body:
        before, match, tail = body.partition(prefix)
        _, end = decoder.raw_decode(tail)
        option = tail[:end].replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")
        pieces.append(before + match + option)
        body = tail[end:]
    return (head + marker + prelude + script + "".join(pieces) + body).encode()


def _chart_renderer_version(request: ChartRequest | None = None) -> str:
    script = viz._echarts_script_tag(inline=True)
    revision = _LABELLED_CHART_REVISION if request and request.axes else _CHART_TEMPLATE_REVISION
    if request and (request.chart_type == "interval" or (request.chart_type == "scatter" and request.dimension)):
        revision = "6" if request.label_rows is not None else "5"
    return f"{revision}:{hashlib.sha256(script.encode()).hexdigest()}"


def _check_chart_renderer_version(receipt: ToolResult, request: ChartRequest) -> str | None:
    recorded = (receipt.data or {}).get("renderer_version")
    if recorded is not None and recorded != _chart_renderer_version(request):
        raise AnalysisEvidenceError("chart renderer version differs from the receipt; restart the analysis")
    return recorded


async def render_chart(evidence: AnalysisEvidence, request: ChartRequest) -> RenderedOutput:
    args, refs, subtitle = await _chart_inputs(evidence, request)
    chart = viz.render_chart_html(**args, subtitle=subtitle, inline_echarts=True, source_open=not request.collapse_sql)
    return RenderedOutput(_script_safe_html(chart), refs, renderer_version=_chart_renderer_version(request))


async def render_report(evidence: AnalysisEvidence, request: ReportRequest, *,
                        fill_text=fill_numbers, history_only: bool = False) -> RenderedOutput:
    title, refs = await _number_location("title", fill_text(evidence, request.title, request.number_refs))
    shown = {(ref.query_ref, ref.column, ref.row) for ref in [*request.number_refs, *citations(request.title)]}
    sections = []
    table_cells = 0
    for index, section in enumerate(request.sections):
        if isinstance(section, NarrativeSection):
            text, sources = await _number_location(f"sections[{index}].text", fill_text(evidence, section.text, section.number_refs))
            refs.extend(sources)
            shown.update((ref.query_ref, ref.column, ref.row)
                         for ref in [*section.number_refs, *citations(section.text)])
            sections.append({"type": section.type, "text": text})
        elif history_only:
            raise AnalysisEvidenceError("a historical brief cannot contain current tables or charts")
        elif isinstance(section, TableSection):
            query = await evidence.table(section.query_ref)
            _complete_table(query)
            refs.append(query.ref)
            table = _result_table(query, chart=False, projection=section.columns)
            if section.headings and not set(section.headings).issubset(table.column_names):
                raise AnalysisEvidenceError("report headings must refer to displayed query columns")
            evidence.use_columns(query.ref, table.column_names)
            if "period" in table.column_names:
                shown.update((query.ref, name, None) for name in table.column_names)
            headline = ""
            if section.baseline is not None:
                if section.headings:
                    raise AnalysisEvidenceError("Keep the original period, unit and measure headings for comparisons.")
                headline = comparison(table, section.baseline, request.language == "zh")
            headings = section.headings or {}
            if section.baseline is not None and request.language == "zh":
                headings = {"period": "月份", "unit": "单位"}
            labels = [headings.get(name, name).strip().casefold() for name in table.column_names]
            if not all(labels) or len(set(labels)) != len(labels):
                raise AnalysisEvidenceError("Use distinct nonempty table headings.")
            # Bound total HTML expansion across repeated projections, never silently omit rows.
            table_cells += len(table.rows) * len(table.columns)
            if table_cells > 20_000:
                raise AnalysisEvidenceError("Report tables exceed 20000 cells. Narrow the projection or export CSV.")
            sections.append({"type": section.type, "result": table, "headings": headings, "title": headline,
                             "baseline": section.baseline, "provenance": query.record.sql})
        else:
            returned = (await evidence.receipts("charts.render")).get(section.chart_ref)
            if returned is None:
                raise AnalysisEvidenceError("chart_ref was not returned by charts.render on this task")
            action, receipt = returned
            chart_request = ChartRequest.model_validate(await evidence.tool_args(action))
            _check_chart_renderer_version(receipt, chart_request)
            args, sources, subtitle = await _chart_inputs(evidence, chart_request)
            await evidence.output("chart", section.chart_ref, "text/html", sources)
            refs.append(section.chart_ref)
            refs.extend(sources)
            chart = args["result"]
            if "period" in chart.column_names:
                shown.update((chart.query_ref, name, None) for name in chart.column_names)
            sections.append({"type": section.type, **args, "caption": subtitle, "chart_ref": section.chart_ref})
    html = document.build_report_html(title, sections, inline_echarts=True,
                                      overview=request.layout == "overview", language=request.language or "en")
    return RenderedOutput(_script_safe_html(html), list(dict.fromkeys(refs)), shown=frozenset(shown))


# The tool and verifier both use the same parsing errors, but a failed check
# states only the violated contract, never a replacement amount.
RENDER_ERRORS = (AnalysisEvidenceError, ValidationError, HarnessError, UnicodeError, csv.Error, json.JSONDecodeError)


def render_error(error: Exception) -> str:
    if isinstance(error, AnalysisEvidenceError):
        return str(error)
    return "rendered output or its source evidence is invalid or unavailable"


async def _number_location(location, operation):
    try:
        return await operation
    except RENDER_ERRORS as error:
        raise AnalysisEvidenceError(f"{location}: {render_error(error)}") from error


def _failed(spec, error: Exception) -> CheckResult:
    return CheckResult(id=spec.id, status=VerificationStatus.FAILED, detail=render_error(error))


def _reader(ctx) -> AnalysisEvidence:
    if ctx.artifact_records is None:
        raise AnalysisEvidenceError("analysis verification requires task artifact metadata")
    return AnalysisEvidence(ctx.task, ctx.artifacts, ctx.artifact_records, ctx.actions)


def _record_grain_outputs(ctx, outputs):
    if ctx.grain_review_outputs is None:
        ctx.grain_review_outputs = outputs
    else:
        ctx.grain_review_outputs.update(outputs)


def delivery_evidence(ctx) -> CheckResult:
    """Separate numeric correctness from selection of the supporting receipts."""
    refs = sorted(ctx.delivery_queries)
    missing = sorted(ctx.delivery_queries.difference(ctx.candidate.evidence_refs, ctx.supporting_queries))
    if missing:
        hint = "Include all queries supporting the selected outputs."
        if ctx.csv_output:
            hint = "Select only the final CSV query and align the Markdown with it."
        elif ctx.candidate.time_intent in (None, "recompute") and not ctx.candidate.memory_refs:
            hint = 'Current reports can bind cited queries with evidence: ["@outputs"].'
        return CheckResult(id="delivery_evidence", status=VerificationStatus.FAILED, detail=(
            f"[unsubmitted_query] {hint} Missing from submit_result.evidence: {', '.join(missing[:4])}"
        ))
    detail = "submitted evidence contains the queries used by the final outputs"
    if ctx.complete_report and ctx.output_evidence:
        detail += "; auto-bound from verified outputs: " + ", ".join(ctx.output_evidence)
    return CheckResult(id="delivery_evidence", status=VerificationStatus.PASSED, evidence_refs=refs, detail=detail)


async def chart_provenance(spec, ctx) -> CheckResult:
    refs = []
    grain_refs, grain_outputs = set(), set()
    try:
        evidence = _reader(ctx)
        returned = await evidence.receipts("charts.render")
        submitted = ctx.candidate.artifact_refs.get("chart")
        if submitted and submitted not in returned:
            raise AnalysisEvidenceError("chart must be returned by charts.render on this task")
        # Keep the single primary slot. Only explicit figures in the delivered
        # answer opt additional charts into publication and evidence checks.
        if submitted:
            refs = [submitted]
            if ctx.task.capability_ref in VERSIONED_ANALYSIS:
                text, _ = await ctx.read_text("analysis")
                if text:
                    refs = list(dict.fromkeys([*_answer_figures(text), submitted]))
                if any(ref not in returned for ref in refs):
                    raise AnalysisEvidenceError("Use only markdown_embed from charts.render on this task.")
        for ref, (action, receipt) in returned.items():
            request = ChartRequest.model_validate(await evidence.tool_args(action))
            recorded = _check_chart_renderer_version(receipt, request)
            expected = await render_chart(evidence, request)
            actual = await evidence.output("chart", ref, "text/html", expected.source_refs)
            if actual.content != expected.content:
                if recorded is None:
                    raise AnalysisEvidenceError(
                        "chart HTML differs from the current rendering and its original renderer version was not recorded"
                    )
                raise AnalysisEvidenceError("chart HTML does not match the series rendered from its query CSV")
            selected = ref in refs
            if selected:
                queries = await evidence.receipts("data.query")
                sources = [source for source in expected.source_refs if source in queries]
                ctx.delivery_queries.update(sources)
                ctx.track_sources("chart", sources)
            review_refs = evidence.take_grain_review_refs(unchecked=ctx.grain_unchecked_refs if selected else None)
            if review_refs:
                grain_outputs.add(ref)
                if selected:
                    grain_refs.update(review_refs)
    except RENDER_ERRORS as error:
        return _failed(spec, error)
    ctx.grain_review_refs.update(grain_refs)
    if returned:
        _record_grain_outputs(ctx, grain_outputs)
    return CheckResult(id=spec.id, status=VerificationStatus.PASSED, evidence_refs=refs,
                       detail="chart output matches its query CSV" if refs else "no chart output")


# Recognize explicit export instructions, not arbitrary mentions of a tool
# parameter (e.g. in a question about disabling it).
_FULL_CSV_REQUEST = re.compile(
    r"^[ \t]*(?:(?:use|set|使用|设置)\s+|(?:export|deliver|save|导出|交付|保存)\s+[^\n!?。！？]{0,140}?"
    r"\bdata\.query\s+with\s+)?full_csv\s*=\s*true\b", re.I | re.M,
)
_HEADING = re.compile(r"^[ \t]{0,3}#{1,6}[ \t]+(.+?)[ \t]*#*[ \t]*$")
_FENCE = re.compile(r"^ {0,3}(\x60{3,}|~{3,})")


def answer_lines(text: str) -> tuple[int, list[str]]:
    """Return the first body line (zero-based) and exactly the rows the verifier sees."""
    active = has_body = False
    start = 0
    fence = ""
    answer: list[str] = []
    for index, line in enumerate(text.splitlines()):
        delimiter = re.match(r"^ {0,3}(\x60{3,}|~{3,})", line)
        if delimiter:
            if not fence:
                fence = delimiter[1]
            elif delimiter[1].startswith(fence) and not line[delimiter.end():].strip():
                fence = ""
        heading = None if fence else _HEADING.fullmatch(line)
        if not active:
            active = bool(heading and heading[1].strip().casefold() == "answer")
            if active:
                start = index + 1
            continue
        # The published Answer retains headings and their contents until Evidence.
        # Stopping at a subheading would leave visible claims unchecked.
        if heading and re.fullmatch(r"#{2,3}[ \t]+(?:Evidence|证据|依据|计算依据)[ \t]*[:：]?[ \t]*", line, re.I):
            break
        if not heading and not delimiter and line.strip():
            has_body = True
        answer.append(line)
    if not has_body:
        raise AnalysisEvidenceError("analysis Answer: [invalid_reference] [answer_section] Add a nonempty Markdown Answer section.")
    return start, answer


def _answer(text: str) -> str:
    check_projection_breaks(text)
    return "\n".join(answer_lines(text)[1])


def csv_requirements(goal: str):
    csv_schema = CsvOutputSchema.from_goal(goal)
    stack_intent = stack_intent_id(goal) if not (csv_schema and csv_schema.stack) else None
    full_csv = _FULL_CSV_REQUEST.search(goal)
    return csv_schema, stack_intent, full_csv


def _unfenced_lines(text: str):
    fence = ""
    offset = 0
    for line in text.splitlines(keepends=True):
        if delimiter := _FENCE.match(line):
            marker = delimiter[1]
            if not fence:
                fence = marker
            elif marker[0] == fence[0] and len(marker) >= len(fence) and not line[delimiter.end():].strip():
                fence = ""
        elif not fence:
            yield offset, line
        offset += len(line)


def _section(text: str, name: str) -> tuple[int, int]:
    """Retain subheadings in the answer shown before Evidence, including their claims."""
    start = end = None
    for offset, line in _unfenced_lines(text):
        if heading := _HEADING.fullmatch(line.rstrip("\r\n")):
            title = heading[1].strip().casefold()
            if title == name:
                if start is not None:
                    raise AnalysisEvidenceError(f"[answer_section] Use only one Markdown {name.title()} heading.")
                start = offset + len(line)
            elif start is not None and end is None and name == "answer" and title == "evidence":
                end = offset
    return (start, end or len(text)) if start is not None else (0, 0)


def _answer_figures(text: str):
    answer = re.sub(r"<!--.*?-->", "", markdown_answer(text), flags=re.S)
    for _, line in _unfenced_lines(answer):
        if image := re.fullmatch(r" {0,3}!\[[^\]\r\n]*\]\(artifact:(?://)?(art_[a-f0-9]{32})\)", line.rstrip()):
            yield image[1]


def single_answer_figure(text: str) -> str | None:
    if "![" not in text:
        return None
    try:
        figures = set(_answer_figures(text))
    except AnalysisEvidenceError:
        return None  # report_numbers will surface the original structural error
    return next(iter(figures)) if len(figures) == 1 else None


def _answer_bounds(text: str) -> tuple[int, int]:
    start, end = _section(text, "answer")
    if not text[start:end].strip():
        raise AnalysisEvidenceError("analysis Answer: [invalid_reference] [answer_section] Add a nonempty Markdown Answer section.")
    return start, end


def markdown_answer(text: str) -> str:
    start, end = _answer_bounds(text)
    return text[start:end]


@dataclass(frozen=True)
class FixedDraft:
    """A proposed translation, never authority to change a displayed value."""
    template: str
    refs: list[NumberReference]
    claims: list[str]
    places: int

    @classmethod
    def parse(cls, text: str, goal: str) -> FixedDraft | None:
        places = requested_places(goal)
        if (places is None or "da-ref:" not in text
                or re.search(r"[%％]|百分(?:比|之|点)|\bpercent(?:age)?s?\b", goal, re.I)):
            return None
        start, end = _section(text, "answer")
        answer = text[start:end]
        if _PLACEHOLDER.search(answer):
            return None
        refs, claims, parts = [], [], []
        offset = 0
        for match in _CITATION.finditer(answer):
            value = match["value"]
            before, after = answer[offset:match.start()], answer[match.end():]
            # No inferred scaling, attached units, joined digits or mixed precision.
            if (len(refs) >= 50 or match["unit"] or not re.fullmatch(r"-?\d+(?:\.\d+)?", value)
                    or not match[0].startswith(value + "<!--")
                    or len(value.partition(".")[2]) != places
                    or not re.search(r"(?:^|[\s|:=：,，(（])[*_]*$", before)
                    or not re.match(r"[*_]*[ \t]*(?:$|[\r\n|,，;；。)）]|\.(?!\d))", after)):
                return None
            try:
                pairs = json.loads(match["ref"], object_pairs_hook=list)
                if len(pairs) != len(NumberReference.model_fields):
                    return None
                ref = NumberReference.model_validate(dict(pairs))
            except (ValueError, RecursionError):
                return None
            refs.append(ref)
            claims.append(value)
            parts.extend([before, "{{" + ref.label + "}}"])
            offset = match.end()
        if not refs or len({ref.label for ref in refs}) != len(refs):
            return None
        parts.append(answer[offset:])
        rest = _CITATION.sub(" ", answer)
        if ("<!--" in rest or re.search(r"[%％$¥￥€]|百分(?:之|比|点)|\bpercent(?:age)?s?\b", rest, re.I)
                or _NUMBER.search(_mask_calendar(_NON_AMOUNT.sub(" ", rest)))):
            return None
        return cls(text[:start] + "".join(parts) + text[end:], refs, claims, places)

    async def unambiguous(self, evidence: AnalysisEvidence) -> bool:
        # Check after authorization. A rounded collision cannot identify a handwritten row.
        counts = {}
        answer = markdown_answer(self.template)
        periods = ReportPeriods(answer)
        lines = {m[1]: (i, line, m.start()) for i, line in enumerate(answer.splitlines())
                 for m in _PLACEHOLDER.finditer(line)}
        for ref, claim in zip(self.refs, self.claims, strict=True):
            i, line, position = lines[ref.label]
            visible = _PLACEHOLDER.sub(lambda m: " " * len(m[0]), line)
            if not _matches_period(periods.at(i, visible, position), ref.period):
                return False
            table = await evidence.table(ref.query_ref)
            raw = table.number(ref)
            if re.fullmatch(r"[+−-]?\d+", raw) or _fixed(raw, self.places) != claim:
                return False
            if "unit" in table.columns:
                return False
            if table.is_prediction:
                # A correct value and citation must not be attached to another visible ID.
                if not table.prediction_key:
                    return False
                index = table.columns.index(table.prediction_key)
                tokens = set(re.findall(r"[\w-]+", visible))
                if [i for i, row in enumerate(table.rows) if row[index] in tokens] != [ref.row]:
                    return False
            key = ref.query_ref, ref.column
            if key not in counts:
                index = table.columns.index(ref.column)
                counts[key] = Counter(_fixed(row[index], self.places) for row in table.rows if row[index])
            if counts[key][claim] != 1:
                return False
        return True


def _reuse_answer_cells(answer: str, refs: list[NumberReference]):
    """Give each visible occurrence its own citation, with the original source coordinates."""
    counts = Counter(_PLACEHOLDER.findall(answer))
    repeated = {label for label, count in counts.items() if count > 1}
    if not repeated:
        return answer, refs
    by_label = {ref.label: ref for ref in refs}
    if not repeated <= by_label.keys() or len(by_label) != len(refs):
        return answer, refs  # binding_problem reports missing and duplicate declarations.
    visible = "".join(line for _, line in _unfenced_lines(answer))
    shown = re.sub(r"<!--.*?(?:-->|\Z)", "", visible, flags=re.S)
    shown = re.sub(r"\]\([^)\n]*\)|<[^>\n]*>|\x60[^\x60\n]*\x60", "", shown)
    # A denominator can recur in a later sentence. Keep ambiguous adjoining uses
    # out of the renderer. Run the ordinary period and unit checks on every copy.
    duplicates = [(index, label) for index, line in enumerate(answer.splitlines(), 1)
                  for sentence in re.split(r"[。！？]|[.!?][ \t]+", line)
                  for label, count in Counter(_PLACEHOLDER.findall(sentence)).items() if count > 1]
    if (Counter(_PLACEHOLDER.findall(shown)) != counts
            or re.search(r"\}\}(?:\d|\.\d|[eE][+-]?\d|\{\{)|\d\.?\{\{", answer) or duplicates):
        hint = "Remove hidden copies and adjoining digits."
        if duplicates:
            locations = ", ".join(f"{i} ({name[:32]})" for i, name in duplicates[:5])
            hint = (f"Repeated on Answer line(s) {locations}. For different groups bind separate labels "
                    "to each group's actual source row, even if their values match. "
                    "Split sentences only for repeated claims about the same cell.")
        raise CitationProblem("[invalid_reference] [placeholder_binding] Repeat an amount only in separate "
                              "visible sentences or lines.", hint)
    if len(refs) + sum(counts[name] - 1 for name in repeated) > 50:
        raise CitationProblem("[invalid_reference] [placeholder_binding] Too many displayed numbers.",
                              "Use at most 50 prose amounts including repeats, or show a query table.")
    expanded = list(refs)
    seen = set()

    def replace(match):
        name = match[1]
        if name not in seen:
            seen.add(name)
            return match[0]
        label = f"dara_tbl_repeat_{len(expanded)}"
        expanded.append(by_label[name].model_copy(update={"label": label}))
        return "{{" + label + "}}"

    return _PLACEHOLDER.sub(replace, answer), expanded


async def _render_markdown(evidence, text, refs, check, tables=()):
    start, end = _answer_bounds(text)
    answer = text[start:end]
    prefix = text[:start]
    question_used = []
    if _PLACEHOLDER.search(prefix):
        # Check a quoted decision criterion separately. Its dates must not
        # supply a default period for claims in the answer or move table slots.
        offset, _ = _section(prefix, "question")
        question = prefix[offset:]
        visible = "".join(line for _, line in _unfenced_lines(question))
        visible = re.sub(r"<!--.*?(?:-->|\Z)|\x60[^\x60\n]*\x60|\]\([^)\n]*\)|<[^>\n]*>", "", visible, flags=re.S)
        labels = _PLACEHOLDER.findall(visible)
        if not offset or labels != _PLACEHOLDER.findall(prefix):
            raise AnalysisEvidenceError("[placeholder_binding] Cite only visible Question text.")
        selected = set(labels)
        question, question_used = await fill_numbers(
            evidence, question, [r for r in refs if r.label in selected], check=check, keep_citations=True)
        refs = [r for r in refs if r.label not in selected]
        prefix = prefix[:offset] + question
    # Only explicit numeric slots extend the checked narrative into Evidence.
    # Keep method notes out of the public answer and reserve table lines in Answer only.
    notes = text[end:]
    if "{{" in notes:
        visible = "".join(line for _, line in _unfenced_lines(notes))
        if re.sub(r"<!--.*?(?:-->|\Z)", "", visible, flags=re.S).count("{{") != notes.count("{{"):
            raise AnalysisEvidenceError("[placeholder_binding] Use visible method notes for numeric references.")
    else:
        notes = ""
    if tables:
        if len(tables) > 4:
            raise AnalysisEvidenceError("[table_size] Use up to four tables per Answer.")
        # Reserve whole visible lines. Only renderer-produced cells may fill them.
        lines = answer.replace("\r\n", "\n").split("\n")
        visible = {line.rstrip("\r\n"): offset for offset, line in _unfenced_lines(answer) if line.startswith("{{")}
        slots = {}
        for item in tables:
            spec = TableReference.model_validate(item)
            marker = "{{" + spec.label + "}}"
            offset = visible.get(marker)
            if (offset is None or answer.count(marker) != 1 or marker not in lines
                    or answer.rfind("<!--", 0, offset) > answer.rfind("-->", 0, offset)
                    or spec.label.startswith("dara_tbl_")):
                hint = (f"Table {spec.label}. Keep its marker alone on a line in Answer. "
                        "When changing tables in a repair, send the complete table list.")
                table = await evidence.table(spec.query_ref)
                try:
                    render_table(table, spec, len(slots), requested_places(evidence.task.goal))
                except AnalysisEvidenceError as error:
                    hint += f" Also check this projection: {error}"
                    if "[table_columns]" in str(error) and (names := numeric_options(table)):
                        hint += f" Numeric columns: {names}."
                raise CitationProblem("[table_label] Put each unique {{label}} alone on an Answer line.", hint)
            number = lines.index(marker)
            lines[number] = ""
            slots[number] = spec
        answer = "\n".join(lines)
        blocks, cells = {}, {}
        places = requested_places(evidence.task.goal)
        for index, (number, spec) in enumerate(slots.items()):
            table = await evidence.table(spec.query_ref)
            try:
                block, columns = render_table(table, spec, index, places, references=cells)
            except AnalysisEvidenceError as error:
                hint = f"Table {spec.label}."
                if "[table_columns]" in str(error) and (names := numeric_options(table)):
                    hint += f" Numeric columns: {names}."
                if issue := binding_problem(answer + notes, refs, keep_citations=True):
                    hint += f" {issue} {issue.write_hint}"
                if any(_NUMBERED_HEADING.match(line) for _, line in _unfenced_lines(answer)):
                    hint += " Use short unnumbered headings to keep list positions distinct from measures."
                raise CitationProblem(str(error), hint) from error
            blocks[number] = (block, table.ref, columns)
    answer, refs = _reuse_answer_cells(answer, refs)
    if notes:
        answer += notes
        end = len(text)
    if tables:
        answer, refs = cite_display_cells(answer, refs, cells)
    # The header must be visible in this very report, not just in another
    # preview. Never carry its allowance into the summary or another write.
    previous = getattr(evidence, "displayed_fields", frozenset())
    try:
        if tables:
            evidence.displayed_fields = frozenset(c for _, _, columns in blocks.values() for c in columns)
        answer, used = await fill_numbers(evidence, answer, refs, check=check, keep_citations=True)
    finally:
        evidence.displayed_fields = previous
    if tables:
        lines = answer.split("\n")
        for number, (block, ref, columns) in blocks.items():
            evidence.use_columns(ref, columns)
            used.append(ref)
            lines[number] = "\n" + block + "\n"
        answer = "\n".join(lines)
    return prefix + answer + text[end:], used + question_used


async def _draft_issues(evidence, answer, refs, tables):
    """Only after a failed write. Diagnose independent prose lines, never publish partial output."""
    table_labels = {TableReference.model_validate(item).label for item in tables}
    issues = []
    checked = 0
    # Keep original line numbers across closed examples and comments. Ignore
    # the whole affected line rather than checking a fragment without context.
    visible = {offset for offset, _ in _unfenced_lines(answer)}
    offset = 0
    comment = False
    for index, raw in enumerate(answer.splitlines(keepends=True), 1):
        start, offset = offset, offset + len(raw)
        if start not in visible:
            continue
        line = raw.rstrip("\r\n")
        if comment or "<!--" in line:
            for token in re.findall(r"<!--|-->", line):
                comment = token == "<!--"
            continue
        if "|" in line or "`" in line:
            continue
        # A table slot is verified with its projection during the full write.
        # Do not let its row index mask an unrelated bare amount on the same line.
        line = re.sub(r"\{\{[a-zA-Z_]\w*\.\d+\.\w+\}\}", " ", line)
        names = set(_PLACEHOLDER.findall(line))
        if names & table_labels or (not names and not _NUMBER.search(line)):
            continue
        checked += 1
        try:
            await fill_numbers(evidence, line, [r for r in refs if r.label in names])
        except AnalysisEvidenceError as error:
            if codes := re.findall(r"\[[a-z_:]+\]", str(error)):
                issues.append(f"{index} {codes[-1]}")
        if len(issues) >= 5 or checked >= 16:
            break
    return ", ".join(issues)


async def bind_markdown(evidence: AnalysisEvidence, text: str, refs: list[NumberReference], *,
                        check=verify_numbers, tables=()):
    try:
        content, _ = await _render_markdown(evidence, text, refs, check, tables)
    except AnalysisEvidenceError as error:
        if check is verify_numbers and (isinstance(error, CitationProblem)
                                        or "[unit_mismatch]" in str(error) or "[identifier_mismatch]" in str(error)):
            answer = markdown_answer(text)
            if len(answer.strip().splitlines()) > 1 and (issues := await _draft_issues(evidence, answer, refs, tables)):
                hint = error.write_hint if isinstance(error, CitationProblem) else ""
                if "ambiguous_cell" in issues and "number_refs" not in hint:
                    hint += (" Bind each ambiguous amount with {{label}} and number_refs for its query, "
                             "row, column and period. Do not select a source by equal value.")
                raise CitationProblem(str(error), f"Check Answer lines: {issues}. {hint}") from error
        raise
    return content


async def _current_text(evidence: AnalysisEvidence, text: str, *, answer: bool = False) -> list[str]:
    return await verify_numbers(evidence, text)


def _draft_locations(errors: list[str], issue: str) -> str:
    """Report only positions and error codes from the same pass, never values."""
    extra = []
    first = re.match(r"line \d+, column \d+: (?:\[[a-z_:]+\] *)+", issue)
    if not first:
        return ""
    for error in errors:
        match = re.match(r"(line \d+, column \d+):", error)
        if not match:
            continue
        code = re.search(r"\[(?!invalid_reference\])([a-z_:]+)\]", error)
        location = match[1] + (f" [{code[1]}]" if code else "")
        if len(first[0] + " Also check " + " and ".join([*extra, location]) + ".") > 300:
            break
        extra.append(location)
    return " Also check " + " and ".join(extra) + "." if extra else ""


async def draft_number_issue(evidence: AnalysisEvidence, ref: str) -> str | None:
    """Check only the saved Answer against this task's queries. Never issue a verdict."""
    try:
        metadata = await evidence.records.get(evidence.task.scope_id, ref)
        if metadata.task_id != evidence.task.id or metadata.name != "analysis":
            return None
        artifact = await evidence.artifacts.read(ref, evidence.actor)
        text = artifact.content.decode("utf-8")
    except RENDER_ERRORS:
        return "Unable to check the saved analysis against the current query receipts."
    return await draft_text_issue(evidence, text)


async def draft_text_issue(evidence: AnalysisEvidence, text: str) -> str | None:
    """Check the exact Answer that would be saved, including expanded cell citations."""
    schema = None
    errors: list[str] = []
    try:
        schema = CsvOutputSchema.from_goal(evidence.task.goal)
        await verify_numbers(evidence, _answer(text), draft_issues=errors)
    except AnalysisEvidenceError as error:
        issue = render_error(error)
        extra = _draft_locations(errors, issue)
        if "[reference_period_column]" in issue and (schema or requires_full_csv(evidence.task.goal)):
            return (issue.partition("[reference_period_column]")[0] + "[reference_period_column] "
                    "This source cannot bind a prose amount. Keep the requested CSV columns unchanged. "
                    "Leave tabular values in the export." + extra)
        if schema and "period" not in schema.columns and "[uncited_" in issue:
            return (issue.split("]", 1)[0] + "] Keep the required CSV columns unchanged. Leave table values "
                    "in the final result query. Avoid repeating unverified amounts in the narrative." + extra)
        if len(issue) + len(extra) > 300 and "[uncited_" in issue:
            issue = issue.split("]", 1)[0] + "]"
        return issue[:300 - len(extra)] + extra
    except RENDER_ERRORS:
        # A failed read is not a diagnosis about the writer's numbers.
        return "Unable to check the saved analysis against the current query receipts."
    return None


@dataclass(frozen=True)
class CsvResultContract:
    """Public structural checks shared by candidate discovery and final verification."""

    schema: CsvOutputSchema | None
    require_full: bool
    stack_intent: str | None

    @classmethod
    def from_goal(cls, goal: str) -> CsvResultContract | None:
        schema = CsvOutputSchema.from_goal(goal)
        stack = stack_intent_id(goal) if not (schema and schema.stack) else None
        full = requires_full_csv(goal)
        return cls(schema, full, stack) if schema or full or stack else None

    def verify(self, table: QueryTable, index: int = 0) -> None:
        if self.schema:
            self.schema.verify(table)
        if self.require_full and (not table.record.full_csv or table.record.row_count_capped):
            raise AnalysisEvidenceError(CSV_FULL_ERROR)
        if self.stack_intent:
            review = table.record.stack_review or {}
            matched = review.get("intent") == self.stack_intent
            if not matched or review.get("status") != "matched" or table.record.row_count_capped:
                reason = (review.get("reason") if matched else None) or "parser_has_no_matching_review"
                raise AnalysisEvidenceError(
                    f"evidence[{index}]: CSV append is unverified ({reason}). {stack_review_guidance(reason)}"
                )


MAX_REPAIR_DEPTH = 8


def _apply_edit(text: str, edit: dict) -> str:
    """Match the draft, never a rendered citation. Edits apply in the supplied order."""
    old = edit["old"]
    start, end = 0, len(text)
    if "answer_line" in edit:
        line = edit["answer_line"]
        start, end = _answer_bounds(text)
        lines = text[start:end].splitlines(keepends=True)
        if type(line) is not int or not 1 <= line <= len(lines):
            raise AnalysisEvidenceError("[repair] Use a one-based Answer line, including blank lines.")
        start += sum(map(len, lines[:line - 1]))
        end = start + len(lines[line - 1].rstrip("\r\n"))
    pos = text.find(old, start, end)
    if not old or pos < 0 or text.find(old, pos + 1, end) >= 0:
        raise AnalysisEvidenceError("[repair] Match exactly one original substring including context.")
    return text[:pos] + edit["new"] + text[pos + len(old):]


async def resolve_analysis_write(evidence: AnalysisEvidence, args: dict) -> tuple[dict, int]:
    """Rebuild a bounded chain of failed drafts. None of their cells are trusted."""
    edits = []
    while "repair" in args:
        patch = args["repair"]
        if len(edits) >= MAX_REPAIR_DEPTH:
            raise AnalysisEvidenceError("[repair] Patch limit reached. Send a full draft without repair.")
        if args.get("content"):
            raise AnalysisEvidenceError("[repair] Use empty content for a patch or send a new full draft.")
        action = next((a for a in evidence.actions if a.id == patch["base"]
                       and a.task_id == evidence.task.id and a.tool == "artifacts.write"
                       and a.status == ActionStatus.FAILED), None)
        if not action:
            raise AnalysisEvidenceError("[repair] Expected a failed analysis write from this task.")
        edits.append((patch, args.get("number_refs", []), args.get("tables")))
        args = await evidence.tool_args(action)
        if (args.get("name") != "analysis" or args.get("media_type", "text/markdown").partition(";")[0] != "text/markdown"
                or ToolCall(tool=action.tool, args=args).request_hash() != action.request_hash):
            raise AnalysisEvidenceError("[repair] Invalid draft or argument hash.")
    if not edits:
        return args, 0
    text = args["content"]
    refs = args.get("number_refs", [])
    tables = args.get("tables", [])
    for patch, changes, replacement in reversed(edits):
        if replacement is not None:
            tables = replacement
        if not (patch.get("edits") or changes or patch.get("drop") or replacement is not None):
            raise AnalysisEvidenceError("[repair] Supply edits or changed number_refs or tables.")
        for edit in patch.get("edits", []):
            text = _apply_edit(text, edit)
        updated = {ref["label"] for ref in changes}
        dropped = set(patch.get("drop", []))
        if len(updated) != len(changes) or updated & dropped:
            raise AnalysisEvidenceError("[repair] Use distinct labels for updates and removals.")
        refs = [ref for ref in refs if ref["label"] not in updated | dropped] + changes
        if len(refs) > 50:
            raise AnalysisEvidenceError("[repair] Limit the repaired draft to 50 references.")
    if not refs and not tables:
        raise AnalysisEvidenceError("[repair] Use number_refs or tables, or send a new full draft.")
    resolved = {"name": "analysis", "content": text, "number_refs": refs}
    if tables:
        resolved["tables"] = tables
    return resolved, len(edits)


async def _check_answer(evidence, metadata, text, check_text, *, history_only=False):
    start, end = _answer_bounds(text)
    answer, notes = text[start:end], text[end:]
    if _PLACEHOLDER.search(text):
        raise AnalysisEvidenceError("[placeholder_binding] Supply number_refs on artifacts.write.")

    places = requested_places(evidence.task.goal)

    async def check(reader, exact):
        try:
            return await check_text(reader, exact, answer=True)
        except AnalysisEvidenceError as error:
            if places is None or "[rounding_difference]" not in str(error):
                raise
            location = str(error).partition("[rounding_difference]")[0]
            raise AnalysisEvidenceError(
                location + "[rounding_difference] Rewrite Answer with {{label}} and artifacts.write number_refs. "
                "Use the original query_ref, column, zero-based row and period. The tool applies requested decimals."
            ) from error

    # A da-ref alone cannot authorize rounding. Replay the particular successful
    # write, not the latest draft or a reference copied from the submitted text.
    action = next((item for item in evidence.actions
                   if item.task_id == evidence.task.id and item.tool == "artifacts.write"
                   and item.status == ActionStatus.SUCCEEDED and item.receipt_ref == metadata.id
                   and metadata.source_refs == [f"action:{item.id}"]), None)
    if not action and ('"label":"dara_tbl_' in text or "da-ref:" in notes or "da-ref:" in text[:start]):
        raise AnalysisEvidenceError("[invalid_reference] Generated citation has no verified write action.")
    if action:
        args = await evidence.tool_args(action)
        if ToolCall(tool=action.tool, args=args).request_hash() != action.request_hash:
            raise AnalysisEvidenceError("[invalid_reference] Markdown write arguments do not match the receipt.")
        args, _ = await resolve_analysis_write(evidence, args)
        template = args["content"]
        refs = [NumberReference.model_validate(ref) for ref in args.get("number_refs", [])]
        tables = args.get("tables", ())
        if tables and history_only:
            raise AnalysisEvidenceError("A historical answer cannot include current query tables.")
        if not tables and places is None and not refs:
            return await check(evidence, answer)
        if not tables and not refs and action.result_ref and "da-ref:" in template:
            stored = await evidence.artifacts.read(action.result_ref, evidence.actor)
            result = ToolResult.model_validate_json(stored.content)
            if (result.data or {}).get("fixed_citations") is True:
                draft = FixedDraft.parse(template, evidence.task.goal)
                if (result.status != "succeeded" or result.receipt_ref != metadata.id
                        or result.artifact_refs != [metadata.id] or not draft
                        or not await draft.unambiguous(evidence)):
                    raise AnalysisEvidenceError("[invalid_reference] Cannot replay the fixed citations.")
                template, refs = draft.template, draft.refs
        if refs or tables:
            expected, used = await _render_markdown(evidence, template, refs, check, tables)
            if text != expected:
                raise AnalysisEvidenceError("[invalid_reference] Markdown differs from its verified query cells.")
            return used
    return await check(evidence, answer)


async def report_numbers(spec, ctx, *, check_text=_current_text,
                         fill_text=fill_numbers, history_only: bool = False, evidence=None) -> CheckResult:
    refs = []
    try:
        evidence = evidence if evidence is not None else _reader(ctx)
        analysis_ref = ctx.candidate.artifact_refs.get("analysis")
        if not analysis_ref:
            raise AnalysisEvidenceError("the task must submit an analysis artifact")
        metadata = await evidence.records.get(ctx.task.scope_id, analysis_ref)
        if (metadata.task_id != ctx.task.id or metadata.name != "analysis"
                or metadata.media_type.partition(";")[0] != "text/markdown"):
            raise AnalysisEvidenceError(
                "[invalid_artifact] artifacts.analysis: use a Markdown artifact of this task named analysis."
            )
        csv_schema, stack_intent, full_csv = csv_requirements(ctx.task.goal)
        csv_output = bool(csv_schema or stack_intent or full_csv)
        manifests = [line.removeprefix("CSV output files: ") for line in ctx.task.goal.splitlines()
                     if line.startswith("CSV output files: ")]
        if ctx.output_evidence is not None and (manifests or csv_output):
            raise AnalysisEvidenceError("CSV output requires explicit final query IDs in file order.")
        if manifests:
            if csv_output or len(manifests) != 1:
                raise AnalysisEvidenceError("conflicting single and multiple CSV requests")
            try:
                files = json.loads(manifests[0])
            except ValueError:
                raise AnalysisEvidenceError("invalid CSV file list") from None
            if (not isinstance(files, list) or not 2 <= len(files) <= 4
                    or any(not isinstance(name, str) or not re.fullmatch(r"[\w-][\w.-]{0,115}\.csv", name)
                           for name in files)
                    or len({name.casefold() for name in files}) != len(files)
                    or len(ctx.candidate.evidence_refs) != len(files)
                    or len(set(ctx.candidate.evidence_refs)) != len(files)):
                raise AnalysisEvidenceError("submit one distinct full_csv query per listed CSV in file order")
        if csv_output and len(set(ctx.candidate.evidence_refs)) != 1:
            raise AnalysisEvidenceError("CSV output requires exactly one final result query as evidence")
        for index, ref in enumerate(ctx.candidate.evidence_refs):
            table = await _number_location(f"evidence[{index}]", evidence.table(ref))
            if full_csv or manifests:
                returned = (await evidence.receipts("data.query")).get(ref)
                if not returned or (returned[1].data or {}).get("full_csv") is not True or table.record.row_count_capped:
                    raise AnalysisEvidenceError(
                        f"evidence[{index}]: [full_csv_required] Select the complete result from data.query with full_csv=true."
                    )
            if csv_schema:
                csv_schema.verify(table)
            if stack_intent:
                review = table.record.stack_review or {}
                if review.get("intent") != stack_intent or review.get("status") != "matched" or table.record.row_count_capped:
                    reason = review.get("reason") if review.get("intent") == stack_intent else None
                    reason = reason or "parser_has_no_matching_review"
                    raise AnalysisEvidenceError(
                        f"evidence[{index}]: CSV append is unverified ({reason}). {stack_review_guidance(reason)}"
                    )
        text, _ = await ctx.read_text("analysis")
        if text is None:
            raise AnalysisEvidenceError(
                "analysis Answer: [invalid_reference] [analysis_artifact_unavailable] "
                "Submit the readable Markdown artifact from this task."
            )
        # A Markdown answer is the deliverable, even if a chart or brief was also requested.
        refs.extend(await _number_location(
            "analysis Answer", _check_answer(evidence, metadata, text, check_text, history_only=history_only)
        ))
        if (ctx.task.capability_ref in VERSIONED_ANALYSIS and not ctx.candidate.artifact_refs.get("chart")
                and "![" in text and any(_answer_figures(text))):
            raise AnalysisEvidenceError("[missing_attachment] Submit a primary artifacts.chart for embedded figures.")
        refs.extend(await _number_location("summary", check_text(evidence, ctx.candidate.summary)))
        queries = await evidence.receipts("data.query")
        dependencies = [ref for ref in refs if ref in queries]
        ctx.track_sources("number", dependencies)
        # Plain choices and CSV answers may have no numeric claim at all.
        # Bind explicit query IDs in Evidence, not SQL strings in the question
        # or historical IDs from other tasks.
        start, end = _section(text, "evidence")
        notes = [ref for ref in re.findall(r"\bart_[a-f0-9]{32}\b", text[start:end]) if ref in queries]
        ctx.track_sources("evidence", notes)
        dependencies.extend(notes)
        # A single export is selected explicitly. A separate diagnostic
        # receipt cited in Evidence is support, never an alternate export.
        supporting = set()
        if full_csv and ctx.complete_report:
            named = set(re.findall(r"\bquery(?:_ref)?[ \t:=\x60]+(art_[a-f0-9]{32})\b", text[start:end], re.I))
            if named.difference(queries):
                raise AnalysisEvidenceError("CSV support must cite a successful query from this task.")
            for ref in set(notes).difference(ctx.candidate.evidence_refs):
                if (queries[ref][1].data or {}).get("full_csv") is not True:
                    await evidence.table(ref)
                    supporting.add(ref)
        grain_refs = evidence.take_grain_review_refs(unchecked=ctx.grain_unchecked_refs)
        grain_outputs = set()
        returned = await evidence.receipts("reports.render")
        submitted = ctx.candidate.artifact_refs.get("report")
        embedded = False
        shown = frozenset()
        if submitted and submitted not in returned:
            raise AnalysisEvidenceError(
                "[invalid_artifact] artifacts.report: report must be returned by reports.render on this task."
            )
        for ref, (action, _) in returned.items():
            request = ReportRequest.model_validate(await evidence.tool_args(action))
            expected = await _number_location(f"report {ref}", render_report(
                evidence, request, fill_text=fill_text, history_only=history_only))
            actual = await evidence.output("report", ref, "text/html", expected.source_refs)
            if actual.content != expected.content:
                raise AnalysisEvidenceError("report HTML does not match its verified narrative and query tables")
            review_refs = evidence.take_grain_review_refs(unchecked=ctx.grain_unchecked_refs if ref == submitted else None)
            if review_refs:
                grain_outputs.add(ref)
                if ref == submitted:
                    grain_refs.update(review_refs)
            if ref == submitted:
                shown = expected.shown
                embedded = any(isinstance(section, ChartSection) for section in request.sections)
                # Report sources include chart IDs, historical tasks and the
                # transitive current queries of every table, chart and narrative.
                sources = [source for source in expected.source_refs if source in queries]
                ctx.track_sources("report", sources)
                dependencies.extend(sources)
        if not csv_output and ctx.candidate.time_intent in (None, "recompute"):
            check_brief(ctx.task.goal, markdown_answer(text), report=submitted,
                        chart=ctx.candidate.artifact_refs.get("chart"), embedded=embedded, shown=shown)
        ctx.csv_output = csv_output
        ctx.supporting_queries.update(supporting)
        ctx.delivery_queries.update(dependencies)
        if ctx.output_evidence is not None or (ctx.complete_report and not (manifests or csv_output)):
            # Keep receipt order. The explicit @outputs path starts with an
            # empty candidate. For a partial list retain and check every ID.
            missing = ctx.delivery_queries.difference(ctx.candidate.evidence_refs)
            additions = [ref for ref in queries if ref in missing]
            for ref in additions:
                await evidence.table(ref)
            ctx.output_evidence = additions
        if csv_output:
            ctx.delivery_queries.update(ctx.candidate.evidence_refs)
        if submitted:
            refs.append(submitted)
    except RENDER_ERRORS as error:
        return _failed(spec, error)
    ctx.grain_review_refs.update(grain_refs)
    if returned:
        _record_grain_outputs(ctx, grain_outputs)
    return CheckResult(id=spec.id, status=VerificationStatus.PASSED, evidence_refs=list(dict.fromkeys(refs)),
                       detail="checked Markdown and rendered report numbers against versioned query evidence")
