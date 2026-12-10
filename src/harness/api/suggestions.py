"""Trusted suggestion endpoints: list, accept, dismiss (C7)."""
from typing import Any

from fastapi import APIRouter, Request
from pydantic import BaseModel, ConfigDict, Field

from ..contracts import ErrorCode
from .errors import ApiError


class AcceptSuggestion(BaseModel):
    model_config = ConfigDict(extra="forbid")
    watch: dict[str, Any] | None = Field(
        None, description="Select query_index, column and min_relative_change. Required for multiple metrics.")
    schedule: str | None = Field(
        None, description=(
            "Five-field UTC cron expression for analysis_watch@1. It sets when the scheduler "
            "compares the watched files' digests and, only if a file changed, re-runs the baseline "
            "queries. It does not run SQL on a timer by itself, so a frequent expression does not "
            "recompute a value whose files did not change."))
    only_this_week: bool = Field(
        False, description=(
            "Accept with expires_at set to the coming Sunday 23:59:59 UTC. Accepted on a Sunday, "
            "the subscription ends that same evening; show the returned expires_at rather than "
            "a fixed 'one week' label."))


async def _view(suggestion, service) -> dict[str, Any]:
    now = service.clock()
    expiry = service.this_week_expiry(now)
    return {"id": suggestion.id, "status": suggestion.status,
            "this_week_expires_at": expiry.isoformat() if expiry > now else None,
            "text": suggestion.body.get("text"), "evidence": suggestion.body.get("evidence", []),
            **await service.watch_options(suggestion),
            "created_at": suggestion.created_at.isoformat(),
            "decided_at": suggestion.decided_at.isoformat() if suggestion.decided_at else None}


def routes(system):
    router = APIRouter()

    @router.get("/suggestions")
    async def listing(request: Request, status: str | None = None):
        actor = request.state.actor
        rows = await system.repos.suggestions.list(
            actor.scope_id, statuses=[status] if status else None)
        pauses = await system.repos.events.pauses()
        return [await _view(row, system.suggestions) for row in rows
                if await system.suggestions.visible(row, actor, pauses=pauses)]

    @router.post("/suggestions/{suggestion_id}/accept")
    async def accept(suggestion_id: str, payload: AcceptSuggestion, request: Request):
        actor, service = request.state.actor, system.suggestions
        try:
            if payload.only_this_week:
                subscription = await service.only_this_week(
                    actor.scope_id, actor, suggestion_id,
                    {"watch": payload.watch, "schedule": payload.schedule})
            else:
                subscription = await service.accept(actor.scope_id, actor, suggestion_id,
                                                    {"watch": payload.watch, "schedule": payload.schedule})
        except PermissionError as exc:
            raise ApiError(403, ErrorCode.FORBIDDEN, str(exc)) from exc
        except ValueError as exc:
            raise ApiError(400, ErrorCode.INVALID_REQUEST, str(exc)) from exc
        return {"subscription": subscription,
                "suggestion": await _view(await system.repos.suggestions.get(actor.scope_id, suggestion_id), service)}

    @router.post("/suggestions/{suggestion_id}/dismiss")
    async def dismiss(suggestion_id: str, request: Request):
        actor = request.state.actor
        try:
            return await _view(await system.suggestions.dismiss(actor.scope_id, actor, suggestion_id), system.suggestions)
        except PermissionError as exc:
            raise ApiError(403, ErrorCode.FORBIDDEN, str(exc)) from exc

    return router
