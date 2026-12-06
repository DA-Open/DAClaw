"""Render a chart from a successful data.query in the current task."""
from __future__ import annotations

from typing import Protocol

from ...contracts import ArtifactInput, AuthorizedCall, ErrorCode, ToolResult, ToolSpec, ToolStatus
from ...interfaces import ArtifactStore
from ...results.checkers.analysis_artifacts import ChartRequest, RENDER_ERRORS, render_chart, render_error
from ...results.checkers.analysis_evidence import AnalysisEvidence
from ...storage.repositories import ActionRepository, ArtifactRepository, TaskRepository
from .files import _Base, _failed

CHARTS_RENDER = ToolSpec(
    name="charts.render",
    description=("Render an offline HTML chart from one successful query_ref of this task. "
                 "Chart series are read from the query CSV. Use {{label}} and number_refs for numeric titles."),
    input_schema=ChartRequest.model_json_schema(),
    read_only=True,
    side_effects=False,
    idempotent=True,
)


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
            ref = await self._artifacts.put(ArtifactInput(
                scope_id=call.scope_id, task_id=call.task_id, name=f"{kind}/{call.action_id}.html",
                media_type="text/html", content=result.content, source_refs=result.source_refs,
            ))
        except RENDER_ERRORS as error:
            return _failed(ErrorCode.INVALID_REQUEST, render_error(error))
        key = f"{kind}_ref"
        data = {key: ref.id}
        if result.renderer_version is not None:
            data["renderer_version"] = result.renderer_version
        return ToolResult(status=ToolStatus.SUCCEEDED, summary=f"{key}: {ref.id}",
                          data=data, artifact_refs=[ref.id], receipt_ref=ref.id)


class ChartsRenderConnector(_RenderConnector):
    spec = CHARTS_RENDER

    async def execute(self, call: AuthorizedCall) -> ToolResult:
        return await self._execute(call, lambda evidence: render_chart(evidence, ChartRequest.model_validate(call.args)),
                                   "chart")
