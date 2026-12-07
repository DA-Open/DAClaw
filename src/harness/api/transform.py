"""Explicit opt-in to rerun a verified transformation."""

from fastapi import APIRouter, Request

from ..contracts import ErrorCode
from .errors import ApiError


def router(system):
    routes = APIRouter()

    @routes.post("/data-transforms/{task_id}/register", status_code=201)
    async def register(task_id: str, request: Request):
        try:
            return await system.proactive.register_transform(request.state.actor, task_id)
        except PermissionError as exc:
            raise ApiError(403, ErrorCode.FORBIDDEN, str(exc)) from exc
        except ValueError as exc:
            raise ApiError(400, ErrorCode.INVALID_REQUEST, str(exc)) from exc

    return routes
