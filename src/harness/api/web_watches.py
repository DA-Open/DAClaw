"""Authenticated management of personal scheduled checks on public web pages."""
from fastapi import APIRouter, Query, Request
from pydantic import Field, model_validator

from ..storage.web_watches import INTERVALS
from ..contracts import ErrorCode
from .dialogue import _Input
from .errors import ApiError


class CreateWebWatch(_Input):
    name: str = Field(min_length=1, max_length=120)
    url: str = Field(min_length=1, max_length=2048)
    interval_minutes: int = Field(strict=True)


class EditWebWatch(_Input):
    name: str | None = Field(default=None, min_length=1, max_length=120)
    interval_minutes: int | None = Field(default=None, strict=True)
    paused: bool | None = Field(default=None, strict=True)

    @model_validator(mode="after")
    def has_changes(self):
        if not self.model_fields_set or any(getattr(self, k) is None for k in self.model_fields_set):
            raise ValueError("请提供要修改的关注设置。")
        return self


def routes(system):
    router = APIRouter(prefix="/me/web-watches")
    watches = system.web_watches
    runner = system.scheduler.web_watches

    async def require_active(actor):
        reason = await runner.unavailable_reason(actor)
        if reason:
            raise ApiError(403, ErrorCode.FORBIDDEN, reason)

    @router.get("")
    async def list_rules(request: Request):
        actor = request.state.actor
        reason = await runner.unavailable_reason(actor)
        return {"items": await watches.list(actor), "allowed_intervals": INTERVALS,
                "can_schedule": reason is None, "unavailable_reason": reason}

    @router.get("/history")
    async def history(request: Request, watch_id: str | None = None, limit: int = Query(50, ge=1, le=100)):
        return {"items": await watches.history(request.state.actor, limit, watch_id=watch_id)}

    @router.post("")
    async def create(payload: CreateWebWatch, request: Request):
        await require_active(request.state.actor)
        return await watches.create(request.state.actor, payload.name, payload.url, payload.interval_minutes,
                                    system.scheduler.system_clock())

    @router.patch("/{rule_id}")
    async def edit(rule_id: str, payload: EditWebWatch, request: Request):
        if payload.paused is False:
            await require_active(request.state.actor)
        return await watches.edit(request.state.actor, rule_id, payload.model_dump(exclude_unset=True),
                                  system.scheduler.system_clock())

    @router.delete("/{rule_id}")
    async def remove(rule_id: str, request: Request):
        await watches.delete(request.state.actor, rule_id)
        return {"deleted": True}

    return router
