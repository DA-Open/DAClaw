"""Rebuild chart and report bytes from scoped receipts for rendering and verification."""
from __future__ import annotations

import csv
import hashlib
import json
import re
from dataclasses import dataclass
from typing import Annotated, Literal

from agent.data_agent import document, viz
from agent.data_agent.artifacts import ResultTable
from pydantic import BaseModel, Field, ValidationError

from ...contracts import CheckResult, HarnessError, ToolResult, VerificationStatus
from .analysis_evidence import (
    CSV_FULL_ERROR, CSV_SELECTION_ERROR, AnalysisEvidence, AnalysisEvidenceError, CsvOutputSchema,
    NumberReference, QueryTable, decimal, requires_full_csv,
)
from .analysis_stack import stack_intent_id, stack_review_guidance
from .analysis_numbers import check_projection_breaks, fill_numbers, verify_numbers

ChartType = Literal["bar", "bar_horizontal", "line", "area", "pie", "scatter", "heatmap"]

# Bump when the deterministic chart template or formatting changes.
# The ECharts asset is versioned by its contents.
_CHART_TEMPLATE_REVISION = "1"
GRAIN_REVIEW_CHECK = "join_grain_review"
GRAIN_OUTPUT_CHECK = "join_grain_outputs"
GRAIN_REVIEW_TEXT = "口径待核：报告引用的查询发现连接可能重复计入汇总值，请核对连接键和统计粒度。"


class ChartRequest(BaseModel, extra="forbid"):
    query_ref: str = Field(min_length=1)
    title: str = Field(min_length=1, max_length=500)
    subtitle: str = Field(default="", max_length=500)
    chart_type: ChartType | None = None
    dimension: str | None = Field(default=None, max_length=160)
    collapse_sql: bool = False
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
    columns = [{"name": name, "type": "DOUBLE" if name in numeric else "DATE" if name == "period" else "VARCHAR"}
               for name in names]
    rows = [[_number(row[i]) if chart and name in numeric else row[i] for name, i in zip(names, idx)]
            for row in query.rows]
    return ResultTable(query.ref, "sql_result", columns, rows, query.record.row_count, query_ref=query.ref)


def _complete_table(query: QueryTable) -> None:
    if query.record.row_count_capped:
        raise AnalysisEvidenceError("query rows were capped; regroup or narrow data.query before rendering")


async def _chart_inputs(evidence: AnalysisEvidence, request: ChartRequest) -> tuple[dict, list[str], str]:
    query = await evidence.table(request.query_ref)
    _complete_table(query)
    if not query.rows or not query.record.series_numeric_columns or len(set(query.columns)) != len(query.columns):
        raise AnalysisEvidenceError("query a nonempty chart result with unique columns and numeric measures")
    projection = None
    if request.dimension:
        if request.dimension in query.record.series_numeric_columns:
            raise AnalysisEvidenceError("a chart dimension must identify the output rows, not a numeric series")
        projection = [request.dimension, *query.record.series_numeric_columns]
    table = _result_table(query, chart=True, projection=projection)
    chart_type = request.chart_type or viz.select_chart_type(table)
    # Render numeric-looking text as a category or reject the shape. It cannot
    # silently become a measure when the executor identified it as SQL text.
    roles = viz._roles(table)
    measures = [name for name, role in roles.items() if role == "measure"]
    if not measures or not set(measures).issubset(query.record.series_numeric_columns):
        raise AnalysisEvidenceError("chart series must come from numeric SQL columns")
    if chart_type == "scatter" and len(measures) < 2:
        raise AnalysisEvidenceError("scatter charts require two numeric output columns")
    if chart_type == "heatmap":
        categories = [name for name, role in roles.items() if role == "category"]
        if len(categories) < 2:
            raise AnalysisEvidenceError("heatmaps require two category output columns")
        index = table.column_names.index(measures[0])
        if any(row[index] is None for row in table.rows):
            raise AnalysisEvidenceError("heatmap measure has missing cells; choose a chart that preserves missing values")
    series = viz.build_chart_option(table, chart_type=chart_type).get("series", [])
    if not any(any(point is not None for point in item.get("data", [])) for item in series):
        raise AnalysisEvidenceError("the query produced no chartable points; choose another type or projection")
    evidence.use_columns(query.ref, measures)
    title, subtitle, number_sources = await _chart_text(evidence, request)
    inputs = {"title": title, "result": table, "chart_type": chart_type, "provenance": query.record.sql}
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


def _chart_renderer_version() -> str:
    script = viz._echarts_script_tag(inline=True)
    return f"{_CHART_TEMPLATE_REVISION}:{hashlib.sha256(script.encode()).hexdigest()}"


def _check_chart_renderer_version(receipt: ToolResult) -> str | None:
    recorded = (receipt.data or {}).get("renderer_version")
    if recorded is not None and recorded != _chart_renderer_version():
        raise AnalysisEvidenceError("chart renderer version differs from the receipt; restart the analysis")
    return recorded


async def render_chart(evidence: AnalysisEvidence, request: ChartRequest) -> RenderedOutput:
    args, refs, subtitle = await _chart_inputs(evidence, request)
    chart = viz.render_chart_html(**args, subtitle=subtitle, inline_echarts=True, source_open=not request.collapse_sql)
    return RenderedOutput(_script_safe_html(chart), refs, renderer_version=_chart_renderer_version())


async def render_report(evidence: AnalysisEvidence, request: ReportRequest, *,
                        fill_text=fill_numbers, history_only: bool = False) -> RenderedOutput:
    title, refs = await _number_location("title", fill_text(evidence, request.title, request.number_refs))
    sections = []
    for index, section in enumerate(request.sections):
        if isinstance(section, NarrativeSection):
            text, sources = await _number_location(f"sections[{index}].text", fill_text(evidence, section.text, section.number_refs))
            refs.extend(sources)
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
            sections.append({"type": section.type, "result": table, "headings": section.headings or {},
                             "provenance": query.record.sql})
        else:
            returned = (await evidence.receipts("charts.render")).get(section.chart_ref)
            if returned is None:
                raise AnalysisEvidenceError("chart_ref was not returned by charts.render on this task")
            action, receipt = returned
            _check_chart_renderer_version(receipt)
            args, sources, subtitle = await _chart_inputs(evidence, ChartRequest.model_validate(
                await evidence.tool_args(action)))
            await evidence.output("chart", section.chart_ref, "text/html", sources)
            refs.append(section.chart_ref)
            refs.extend(sources)
            sections.append({"type": section.type, **args, "caption": subtitle})
    return RenderedOutput(_script_safe_html(document.build_report_html(title, sections, inline_echarts=True,
        overview=request.layout == "overview", language=request.language or "en")), list(dict.fromkeys(refs)))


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


async def chart_provenance(spec, ctx) -> CheckResult:
    refs = []
    grain_refs, grain_outputs = set(), set()
    try:
        evidence = _reader(ctx)
        returned = await evidence.receipts("charts.render")
        submitted = ctx.candidate.artifact_refs.get("chart")
        if submitted and submitted not in returned:
            raise AnalysisEvidenceError("chart must be returned by charts.render on this task")
        for ref, (action, receipt) in returned.items():
            recorded = _check_chart_renderer_version(receipt)
            request = ChartRequest.model_validate(await evidence.tool_args(action))
            expected = await render_chart(evidence, request)
            actual = await evidence.output("chart", ref, "text/html", expected.source_refs)
            if actual.content != expected.content:
                if recorded is None:
                    raise AnalysisEvidenceError(
                        "chart HTML differs from the current rendering and its original renderer version was not recorded"
                    )
                raise AnalysisEvidenceError("chart HTML does not match the series rendered from its query CSV")
            refs.append(ref)
            review_refs = evidence.take_grain_review_refs()
            if review_refs:
                grain_outputs.add(ref)
                if ref == submitted:
                    grain_refs.update(review_refs)
    except RENDER_ERRORS as error:
        return _failed(spec, error)
    ctx.grain_review_refs.update(grain_refs)
    if refs:
        _record_grain_outputs(ctx, grain_outputs)
    return CheckResult(id=spec.id, status=VerificationStatus.PASSED, evidence_refs=refs,
                       detail="chart output matches its query CSV" if refs else "no chart output")


_HEADING = re.compile(r"^[ \t]{0,3}#{1,6}[ \t]+(.+?)[ \t]*#*[ \t]*$")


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


async def report_numbers(spec, ctx, *, check_text=_current_text,
                         fill_text=fill_numbers, history_only: bool = False, evidence=None) -> CheckResult:
    refs = []
    try:
        evidence = evidence if evidence is not None else _reader(ctx)
        analysis_ref = ctx.candidate.artifact_refs.get("analysis")
        if not analysis_ref:
            raise AnalysisEvidenceError("the task must submit an analysis artifact")
        metadata = await evidence.records.get(ctx.task.scope_id, analysis_ref)
        if metadata.task_id != ctx.task.id:
            raise AnalysisEvidenceError("analysis must be a Markdown artifact of this task")
        contract = CsvResultContract.from_goal(ctx.task.goal)
        if contract and len(set(ctx.candidate.evidence_refs)) != 1:
            raise AnalysisEvidenceError(CSV_SELECTION_ERROR)
        for index, ref in enumerate(ctx.candidate.evidence_refs):
            table = await _number_location(f"evidence[{index}]", evidence.table(ref))
            if contract:
                contract.verify(table, index)
        text, _ = await ctx.read_text("analysis")
        if text is None:
            raise AnalysisEvidenceError(
                "analysis Answer: [invalid_reference] [analysis_artifact_unavailable] "
                "Submit the readable Markdown artifact from this task."
            )
        # A Markdown answer is the deliverable, even if a chart or brief was also requested.
        refs.extend(await _number_location("analysis Answer", check_text(evidence, _answer(text), answer=True)))
        refs.extend(await _number_location("summary", check_text(evidence, ctx.candidate.summary)))
        grain_refs = evidence.take_grain_review_refs()
        grain_outputs = set()
        returned = await evidence.receipts("reports.render")
        submitted = ctx.candidate.artifact_refs.get("report")
        if submitted and submitted not in returned:
            raise AnalysisEvidenceError("report must be returned by reports.render on this task")
        for ref, (action, _) in returned.items():
            request = ReportRequest.model_validate(await evidence.tool_args(action))
            expected = await _number_location(f"report {ref}", render_report(
                evidence, request, fill_text=fill_text, history_only=history_only))
            actual = await evidence.output("report", ref, "text/html", expected.source_refs)
            if actual.content != expected.content:
                raise AnalysisEvidenceError("report HTML does not match its verified narrative and query tables")
            review_refs = evidence.take_grain_review_refs()
            if review_refs:
                grain_outputs.add(ref)
                if ref == submitted:
                    grain_refs.update(review_refs)
        if submitted:
            refs.append(submitted)
    except RENDER_ERRORS as error:
        return _failed(spec, error)
    ctx.grain_review_refs.update(grain_refs)
    if returned:
        _record_grain_outputs(ctx, grain_outputs)
    return CheckResult(id=spec.id, status=VerificationStatus.PASSED, evidence_refs=list(dict.fromkeys(refs)),
                       detail="checked Markdown and rendered report numbers against versioned query evidence")
