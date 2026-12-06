"""Assemble an HTML brief from validated text, query tables and task charts."""
from __future__ import annotations

from ...contracts import AuthorizedCall, ToolResult, ToolSpec
from ...personal.memory_lookup import MainMemoryLookup
from ...results.checkers.analysis_artifacts import ReportRequest, render_report
from ...results.checkers.analysis_time import HistoricalNumbers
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
