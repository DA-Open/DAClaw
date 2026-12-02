"""Trusted suggestion endpoints: list, accept, dismiss (C7)."""
from typing import Any

from fastapi import APIRouter, Request
from pydantic import BaseModel, ConfigDict

from ..contracts import ErrorCode
from .errors import ApiError


class AcceptSuggestion(BaseModel):
    model_config = ConfigDict(extra="forbid")
    watch: dict[str, Any] | None = None
    schedule: str | None = None
    only_this_week: bool = False


def _view(suggestion) -> dict[str, Any]:
    return {"id": suggestion.id, "status": suggestion.status,
            "text": suggestion.body.get("text"), "evidence": suggestion.body.get("evidence", []),
            "draft": suggestion.body.get("draft", {}),
            "created_at": suggestion.created_at.isoformat(),
            "decided_at": suggestion.decided_at.isoformat() if suggestion.decided_at else None}


def routes(system):
    router = APIRouter()

    @router.get("/suggestions")
    async def listing(request: Request, status: str | None = None):
        actor = request.state.actor
        rows = await system.repos.suggestions.list(
            actor.scope_id, statuses=[status] if status else None)
        return [_view(row) for row in rows if row.actor_id == actor.actor_id]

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
                "suggestion": _view(await system.repos.suggestions.get(actor.scope_id, suggestion_id))}

    @router.post("/suggestions/{suggestion_id}/dismiss")
    async def dismiss(suggestion_id: str, request: Request):
        actor = request.state.actor
        try:
            return _view(await system.suggestions.dismiss(actor.scope_id, actor, suggestion_id))
        except PermissionError as exc:
            raise ApiError(403, ErrorCode.FORBIDDEN, str(exc)) from exc

    return router
