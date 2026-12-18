"""Owner-only controls for project-report version warnings."""
from fastapi import APIRouter, Request, Response
from pydantic import BaseModel, ConfigDict, Field, StrictBool, model_validator

from ..report_input_updates import ReportInputUpdates


class UpdateNotice(BaseModel):
    model_config = ConfigDict(extra="forbid")

    paused: StrictBool | None = None
    seen_fingerprint: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")

    @model_validator(mode="after")
    def one_control(self):
        if (self.paused is None) == (self.seen_fingerprint is None):
            raise ValueError("请选择一个提示操作。")
        return self


def routes(system):
    router = APIRouter(prefix="/conversations/{cid}/messages/{mid}/report-updates")
    service = ReportInputUpdates(system.dialogue, system.repos.events)

    @router.get("")
    async def review(cid: str, mid: str, request: Request, response: Response):
        response.headers["Cache-Control"] = "no-store"
        return await service.read(request.state.actor, cid, mid)

    @router.patch("")
    async def setting(cid: str, mid: str, data: UpdateNotice, request: Request, response: Response):
        response.headers["Cache-Control"] = "no-store"
        return await service.update(request.state.actor, cid, mid, **data.model_dump())

    return router
