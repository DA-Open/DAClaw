"""Render a chart from a successful data.query in the current task."""
from __future__ import annotations

import re
from asyncio import to_thread
from typing import Protocol

from ...contracts import ArtifactInput, AuthorizedCall, ErrorCode, ToolResult, ToolSpec, ToolStatus
from ...dialogue_presentation import safe_generated_html
from ...interfaces import ArtifactStore
from ...capabilities.analysis import VERSIONED_ANALYSIS
from ...results.checkers.analysis_artifacts import ChartRequest, RENDER_ERRORS, render_chart, render_error
from ...results.checkers.analysis_evidence import AnalysisEvidence
from ...storage.repositories import ActionRepository, ArtifactRepository, TaskRepository
from .files import _Base, _failed


def _render_schema(model) -> dict:
    """Trim Pydantic model/field labels, never literal defaults or mappings."""
    schema = model.model_json_schema()
    for block in (schema, *schema.get("$defs", {}).values()):
        for node in (block, *block.get("properties", {}).values()):
            node.pop("title", None)
    return schema


_LABEL_GUIDE = (" Scatter: dimension can label up to 8 points (NULL elsewhere or set label_rows). "
                "Interval: dimension plus measures [estimate,lower,upper], up to 12 rows.")


CHARTS_RENDER = ToolSpec(
    name="charts.render",
    description=("Render an offline HTML chart from one successful query_ref of this task. "
                 "Chart series are read from the query CSV. For stacked_bar, bar_line, stacked_bar_line specify "
                 "ordered measures (last is the right-axis line for *_line), optional matching hex colors. "
                 "For hexbin use two numeric measures [x,y] and density for bins, transforms and statistical rules. "
                 "source_mode=reference keeps the query binding without printing raw SQL. "
                 "Use {{label}} and number_refs for numeric titles." + _LABEL_GUIDE),
    input_schema=_render_schema(ChartRequest),
    read_only=True,
    side_effects=False,
    idempotent=True,
)


def chart_spec_for_goal(spec: ToolSpec, goal: str) -> ToolSpec:
    """Project the schema once per task. Never grow the prefix between turns."""
    if spec != CHARTS_RENDER:
        return spec
    if re.search(r"hexbin|density|六边形|六角|密度", goal, re.I):
        return spec
    schema = _render_schema(ChartRequest)
    fields = schema["properties"]
    del fields["density"], schema["$defs"]["DensityStyle"]
    kinds = fields["chart_type"]["anyOf"][0]["enum"]
    kinds.remove("hexbin")
    description = ("Render an offline HTML chart from one successful query_ref of this task. "
                   "Chart series are read from the query CSV. Use {{label}} and number_refs for numeric titles."
                   + _LABEL_GUIDE)
    combined = re.search(r"stacked|dual.axis|bar.line|堆叠|双轴|柱线", goal, re.I)
    if combined:
        description += (" Use axes for names and units: x, left, right (dual only), legend (bar group), "
                        "rotation (category labels). Preserve reference order.")
    else:
        del fields["axes"], schema["$defs"]["ChartAxes"]
    if combined or re.search(r"source_mode|colou?rs?|配色|颜色", goal, re.I):
        description += (" On dual axes put the right-axis line last. Omit colors except for stacked_bar, "
                        "bar_line or stacked_bar_line, where one hex color per series is optional.")
    else:
        del fields["colors"], fields["source_mode"]
        kinds[:] = [k for k in kinds if k not in ("stacked_bar", "bar_line", "stacked_bar_line")]
    return spec.model_copy(update={"description": description, "input_schema": schema})


class _RenderEvidenceRepos(Protocol):
    tasks: TaskRepository
    artifacts: ArtifactRepository
    actions: ActionRepository


class _RenderConnector(_Base):
    def __init__(self, artifacts: ArtifactStore, repos: _RenderEvidenceRepos):
        self._artifacts = artifacts
        self._repos = repos

    async def _execute(self, call: AuthorizedCall, render, kind: str) -> ToolResult:
        try:
            task = await self._repos.tasks.get(call.scope_id, call.task_id)
            evidence = AnalysisEvidence(task, self._artifacts, self._repos.artifacts,
                                        await self._repos.actions.list_for_task(task.id))
            result = await render(evidence)
            # Do not offer a chart embed that the dialogue viewer will withhold.
            # The viewer still enforces source, ownership and output checks.
            if (kind == "chart" and task.capability_ref in VERSIONED_ANALYSIS
                    and not await to_thread(safe_generated_html, result.content.decode())):
                return _failed(ErrorCode.INVALID_REQUEST,
                               "[chart_preview] Preview blocked. Omit sensitive fields. Use short, clear "
                               "labels for aggregate measures and rerun the query before charting.")
            ref = await self._artifacts.put(ArtifactInput(
                scope_id=call.scope_id, task_id=call.task_id, name=f"{kind}/{call.action_id}.html",
                media_type="text/html", content=result.content, source_refs=result.source_refs,
            ))
        except RENDER_ERRORS as error:
            return _failed(ErrorCode.INVALID_REQUEST, render_error(error))
        key = f"{kind}_ref"
        data = {key: ref.id}
        summary = f"{key}: {ref.id}"
        if kind == "chart" and task.capability_ref in VERSIONED_ANALYSIS:
            # Same markdown_embed contract as the DAClaw chart hook. Bind the
            # task receipt here; only a verified export can assign a PNG name.
            data["markdown_embed"] = f"![Chart](artifact:{ref.id})"
            summary += ("\nmarkdown_embed: " + data["markdown_embed"]
                        + "\nIn a report, place it on its own line by the finding. Give a short caption "
                          "explaining the contrast and its denominator. Avoid repeating the table.")
            if call.args.get("chart_type") == "scatter" and not call.args.get("dimension"):
                summary += (" For a shortlist, label the recommended points from a text dimension with "
                            "label_rows on this same query when available. Keep the full comparison.")
        if result.renderer_version is not None:
            data["renderer_version"] = result.renderer_version
        return ToolResult(status=ToolStatus.SUCCEEDED, summary=summary,
                          data=data, artifact_refs=[ref.id], receipt_ref=ref.id)


class ChartsRenderConnector(_RenderConnector):
    spec = CHARTS_RENDER

    async def execute(self, call: AuthorizedCall) -> ToolResult:
        return await self._execute(call, lambda evidence: render_chart(evidence, ChartRequest.model_validate(call.args)),
                                   "chart")
