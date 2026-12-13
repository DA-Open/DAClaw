"""Browser-only discovery on the trusted local project bridge."""

import asyncio
from typing import Annotated

from fastapi import Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from harness.contracts import InvalidTransition, NotFound
from harness.device_workspace import MAX_PATH_BYTES, WorkspaceReadError
from harness.device_workspace_discovery import discover, inspect_selected


Month = Annotated[str, Field(pattern=r"^20[0-9]{2}-(0[1-9]|1[0-2])$")]
RelativePath = Annotated[str, Field(min_length=1, max_length=MAX_PATH_BYTES)]


class DiscoveryIn(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    question: str = Field(min_length=2, max_length=1000)
    months: list[Month] = Field(default_factory=list, max_length=12)
    exclude: list[RelativePath] = Field(default_factory=list, max_length=16)


def install_folder_discovery(app, tree, authorize, available, relative_path):
    running = asyncio.Lock()
    no_store = {"Cache-Control": "no-store"}

    async def related(project_id, operation, **options):
        if running.locked():
            raise InvalidTransition("本机已有资料读取，请稍后重试。")
        async with running:
            grant, epoch, local = await tree._start(project_id)
            try:
                result = await asyncio.to_thread(operation, local.path, expected_root=local.identity, **options)
            except (OSError, WorkspaceReadError):
                raise NotFound("此文件或目录已变化，无法从当前项目读取。") from None
            await tree._finish(project_id, grant, epoch, local)
        return JSONResponse(result, headers=no_store)

    @app.post("/projects/{project_id}/local-folder/discovery")
    async def search(project_id: str, request: Request, data: DiscoveryIn):
        authorize(request)
        excluded = [relative_path(item) for item in data.exclude]
        return await related(project_id, discover, question=data.question, months=data.months, exclude=excluded)

    @app.get("/projects/{project_id}/local-folder/discovery/inspect")
    async def inspect(project_id: str, request: Request, path: str = Query(min_length=1, max_length=MAX_PATH_BYTES)):
        authorize(request)
        return await related(project_id, inspect_selected, path=relative_path(path))

    app.state.local_folder_discovery_available = available
