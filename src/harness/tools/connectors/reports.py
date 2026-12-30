"""Assemble an HTML brief from validated text, query tables and task charts."""
from __future__ import annotations

from pydantic import TypeAdapter

from ...contracts import AuthorizedCall, ErrorCode, Limits, ToolResult, ToolSpec
from ...capabilities.analysis import VERSIONED_ANALYSIS
from ...personal.memory_lookup import MainMemoryLookup
from ...results.checkers.analysis_artifacts import (
    MAX_REPAIR_DEPTH, RENDER_ERRORS, FixedDraft, ReportRequest, bind_markdown, csv_requirements, markdown_answer,
    render_error, render_report, resolve_analysis_write,
)
from ...results.checkers.analysis_evidence import AnalysisEvidence, AnalysisEvidenceError, NumberReference
from ...results.checkers.analysis_numbers import CitationProblem
from ...results.checkers.analysis_presentation import check_numbered_answer, citations
from ...results.checkers.analysis_tables import TableReference
from ...results.checkers.analysis_time import HistoricalNumbers, allowed_time_intents
from .charts import _RenderConnector, _render_schema
from .files import ARTIFACTS_WRITE, MAX_WRITE_BYTES, ArtifactsWriteConnector, _failed

_NUMBERS = TypeAdapter(list[NumberReference])
_TABLES = TypeAdapter(list[TableReference])

REPORTS_RENDER = ToolSpec(
    name="reports.render",
    description=("Render an offline HTML brief. Supply narrative text, a chart_ref from this task, "
                 "or a table query_ref from this task. Use {{label}} and number_refs for quoted amounts."),
    input_schema=_render_schema(ReportRequest),
    read_only=True,
    side_effects=False,
    idempotent=True,
)


class ReportsRenderConnector(_RenderConnector):
    spec = REPORTS_RENDER

    def __init__(self, artifacts, repos, main: MainMemoryLookup | None = None):
        super().__init__(artifacts, repos)
        self._main = main

    async def execute(self, call: AuthorizedCall) -> ToolResult:
        async def render(evidence):
            request = ReportRequest.model_validate(call.args)
            if self._main and self._main.enabled(evidence.task):
                history = await HistoricalNumbers.for_task(self._main, evidence, None)
                return await render_report(evidence, request, fill_text=history.fill)
            return await render_report(evidence, request)

        return await self._execute(call, render, "report")


class AnalysisWriteConnector(ArtifactsWriteConnector):
    """Resolve current query cells only for versioned Markdown answers."""

    spec = ARTIFACTS_WRITE.model_copy(deep=True, update={
        "description": "Lead with findings and implications. Group refs in Evidence. Rank before rounding. "
                       "Use significant_digits for tiny probabilities. ID in submit_result.artifacts.analysis.",
    })
    spec.input_schema["properties"]["name"]["description"] = 'Use "analysis" for answers and number_refs.'
    spec.input_schema["properties"]["media_type"]["description"] = "Answer: omit or use text/markdown."
    spec.input_schema["properties"]["number_refs"] = {
        "type": "array", "minItems": 1, "maxItems": 50, "items": _render_schema(NumberReference),
        "description": "Bind {{x}} once. Reuse across Answer lines.",
    }

    spec.input_schema["properties"]["tables"] = {
        "type": "array", "maxItems": 4, "items": _render_schema(TableReference),
        "description": "Answer line {{label}}. Query period. ≤8 columns, 1–20 rows. Zero-based rows=[0,24]. "
                       "Quote {{label.24.measure}}. Replace list on repair.",
    }

    spec.input_schema["properties"]["repair"] = {
        "type": "object", "additionalProperties": False, "required": ["base"],
        "description": "Retry with empty content. Exact edits in order, optional 1-based answer_line. Changed refs only.",
        "properties": {
            "base": {"type": "string", "pattern": "^act_[a-f0-9]{32}$"},
            "edits": {"type": "array", "maxItems": 12, "items": {
                "type": "object", "additionalProperties": False, "required": ["old", "new"],
                "properties": {"answer_line": {"type": "integer", "minimum": 1},
                               "old": {"type": "string", "minLength": 1, "maxLength": 4096},
                               "new": {"type": "string", "maxLength": 4096}},
            }},
            "drop": {"type": "array", "maxItems": 50, "items": {"type": "string", "maxLength": 80}},
        },
    }

    def __init__(self, artifacts, repos, main: MainMemoryLookup):
        super().__init__(artifacts)
        self._repos = repos
        self._main = main

    async def execute(self, call: AuthorizedCall) -> ToolResult:
        manual = not ({"number_refs", "tables", "repair"} & call.args.keys())
        text = call.args.get("content", "")
        name = call.args.get("name")
        filename = name in ("analysis.md", "analysis.markdown")
        if manual and not filename and (name != "analysis" or not isinstance(text, str) or "da-ref:" not in text):
            return await super().execute(call)
        task = await self._repos.tasks.get(call.scope_id, call.task_id)
        if task.capability_ref not in VERSIONED_ANALYSIS:
            if manual:
                return await super().execute(call)
            return _failed(ErrorCode.INVALID_REQUEST,
                           "[analysis_write_mode] number_refs or tables require data_analysis@4 or data_analysis@5.")
        if manual and filename:
            result = await super().execute(call)
            if result.receipt_ref:
                # Preserve the receipt line but never offer the filename ID as the analysis.
                return result.model_copy(update={"summary": result.summary + (
                    '\nDraft only. Write the answer with name="analysis" and omit media_type. '
                    'Submit that new ID as submit_result.artifacts.analysis.'
                )})
            return result
        problems = []
        if name != "analysis":
            problems.append('[analysis_write_name] Use name="analysis" (no extension).')
        if call.args.get("media_type", "text/markdown").partition(";")[0] != "text/markdown":
            problems.append('[analysis_write_media_type] Omit media_type or set it to "text/markdown".')
        if len(text.encode()) > MAX_WRITE_BYTES:
            problems.append(f"[analysis_write_size] Limit content to {MAX_WRITE_BYTES} UTF-8 bytes.")
        if problems:
            if manual:
                return await super().execute(call)
            return _failed(ErrorCode.INVALID_REQUEST, " ".join(problems) + (
                " Retry with number_refs. Return ID in submit_result.artifacts.analysis."
            ))
        evidence = AnalysisEvidence(task, self._artifacts, self._repos.artifacts,
                                    await self._repos.actions.list_for_task(task.id))
        try:
            resolved, depth = await resolve_analysis_write(evidence, call.args)
        except RENDER_ERRORS as error:
            return _failed(ErrorCode.INVALID_REQUEST, render_error(error))
        text = resolved["content"]
        if len(text.encode()) > MAX_WRITE_BYTES:
            return _failed(ErrorCode.INVALID_REQUEST, "[analysis_write_size] Reduce the draft size.")
        hint = ""
        if depth == MAX_REPAIR_DEPTH:
            hint = " Patch limit reached. Send a full draft without repair."
        elif not manual and task.limits.max_total_tokens >= Limits().max_total_tokens:
            hint = (f' For a local correction retry name="analysis", content="", repair.base={call.action_id}. '
                    'Edit unique original text or update number_refs or tables.')
        try:
            if manual:
                draft = FixedDraft.parse(text, task.goal)
                if not draft:
                    return await super().execute(call)
                text, refs = draft.template, draft.refs
            else:
                refs = _NUMBERS.validate_python(resolved.get("number_refs", []))
            tables = _TABLES.validate_python(resolved.get("tables", []))
            queries = await evidence.receipts("data.query")
            denied = "[analysis_write_query] Use an authorized query from this task. Copy its query_ref."
            for ref in dict.fromkeys(item.query_ref for item in (*refs, *tables)):
                if ref not in queries:
                    return _failed(ErrorCode.INVALID_REQUEST, denied)
                record = await self._repos.artifacts.get(task.scope_id, ref)
                if record.task_id != task.id or not await self._main.delivery.artifact_permitted(
                    record, require_read_sources=True,
                ):
                    return _failed(ErrorCode.INVALID_REQUEST, denied)
            if manual and not await draft.unambiguous(evidence):
                result = await super().execute(call)
                if result.receipt_ref:
                    return result.model_copy(update={"summary": result.summary + (
                        " Draft saved without rounding authorization. Recheck row, period and units. "
                        "For requested rounding write {{label}} with number_refs."
                    )})
                return result
            review_brief = "report" in task.acceptance.required_artifacts or any(
                a.tool == "data.workflow_plan" and a.status == "succeeded" for a in evidence.actions
            )
            if self._main.enabled(task):
                review_brief = review_brief and allowed_time_intents(task.goal) == {"recompute"}
                history = await HistoricalNumbers.for_task(self._main, evidence, None)

                async def check(_evidence, annotated):
                    nonlocal review_brief
                    archived, current = await history.check(annotated, allow_history=True, history_only=False)
                    review_brief = review_brief and not archived.sources
                    return current

                content = await bind_markdown(evidence, text, refs, check=check, tables=tables)
            else:
                content = await bind_markdown(evidence, text, refs, tables=tables)
            review_brief = review_brief and not any(csv_requirements(task.goal))
            scopes = evidence.comparison_scopes(queries) if review_brief else {}
            missing = await evidence.missing_numeric_goals() if review_brief else []
            comparisons = await evidence.uncited_comparisons() if review_brief else []
        except CitationProblem as error:
            return _failed(ErrorCode.INVALID_REQUEST, f"Rendered Answer {error} {error.write_hint}{hint}")
        except RENDER_ERRORS as error:
            return _failed(ErrorCode.INVALID_REQUEST, render_error(error) + hint)
        args = resolved | {"content": content}
        args.pop("number_refs", None)
        args.pop("tables", None)
        result = await super().execute(call.model_copy(update={"args": args}))
        if result.receipt_ref and review_brief:
            try:
                answer = markdown_answer(content)
                check_numbered_answer(task.goal, answer, shown=None)
            except AnalysisEvidenceError as error:
                result = result.model_copy(update={"summary": result.summary + (
                    f"\n{error} Revise Answer before submission. Use "
                    "{{label}} and number_refs for values."
                )})
            else:
                notes = []
                if missing:
                    notes.append(f"Review goals without a numeric citation: {missing}.")
                if comparisons:
                    notes.append("Check computed comparisons without direct citations: " + ", ".join(comparisons) + ".")
                groups = evidence.uncited_groups(citations(answer))
                if groups:
                    notes.append("Groups without direct citations in these results (zero-based examples): "
                                 + "; ".join(groups) + ". Check joins and CSV scope before using tables.rows "
                                 "for requested totals or subgroups.")
                gaps = []
                for ref, scope in scopes.items():
                    if not scope["missing_context"]:
                        continue
                    gap = ", ".join(scope["missing_context"])
                    if scope["missing_counts"]:
                        gap += " / " + ", ".join(scope["missing_counts"])
                    positions = sorted({s["index"] for s in scope["count_sources"] if not s["cited"]})
                    if positions and scope["method"] == "sql":
                        gap += f" / column indices {positions[:8]}"
                    gaps.append(f"{ref} ({gap})")
                if gaps:
                    notes.append("Check scope for " + ", ".join(gaps[:2]) +
                                 ". Cite matching counts or narrow the recommendation.")
                if notes:
                    result = result.model_copy(update={"summary": result.summary + "\n" + " ".join(notes) + (
                        " Check the visible answer, including charts, untagged results and limitations. "
                        "Revise only if incomplete."
                    )})
        if result.receipt_ref and (manual or scopes):
            data = dict(result.data or {})
            if manual:
                data["fixed_citations"] = True
            if scopes:
                data["comparison_scopes"] = scopes
            return result.model_copy(update={"data": data})
        return result
