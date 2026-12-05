"""Assemble an HTML brief from validated text, query tables and task charts."""
from __future__ import annotations

from ...contracts import AuthorizedCall, ToolResult, ToolSpec
from ...results.checkers.analysis_artifacts import ReportRequest, render_report
from .charts import _RenderConnector

REPORTS_RENDER = ToolSpec(
    name="reports.render",
    description=("Render an offline HTML brief. Supply narrative text, a chart_ref from this task, "
                 "or a table query_ref from this task. Use {{label}} and number_refs for quoted amounts."),
    input_schema=ReportRequest.model_json_schema(),
    read_only=True,
    side_effects=False,
    idempotent=True,
)


class ReportsRenderConnector(_RenderConnector):
    spec = REPORTS_RENDER

    async def execute(self, call: AuthorizedCall) -> ToolResult:
        return await self._execute(call,
                                   lambda evidence: render_report(evidence, ReportRequest.model_validate(call.args)),
                                   "report")
