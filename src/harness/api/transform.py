"""Explicit opt-in to rerun a verified transformation."""

from fastapi import APIRouter, Request

from ..contracts import ErrorCode
from .errors import ApiError


def router(system):
    routes = APIRouter()
    dialogue = getattr(system, "dialogue", None)

    @routes.post("/data-transforms/{task_id}/register", status_code=201)
    async def register(task_id: str, request: Request):
        try:
            actor = request.state.actor
            if dialogue:
                task = await system.tasks.get(actor.scope_id, task_id)
                await dialogue.check_task(actor, task)
            return await system.proactive.register_transform(request.state.actor, task_id)
        except PermissionError as exc:
            raise ApiError(403, ErrorCode.FORBIDDEN, str(exc)) from exc
        except ValueError as exc:
            raise ApiError(400, ErrorCode.INVALID_REQUEST, str(exc)) from exc

    return routes
