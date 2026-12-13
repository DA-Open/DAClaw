"""Authenticated preview, confirmation and receipt for an explicit Feishu send."""

from fastapi import APIRouter, Header, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field

from ..contracts import InvalidRequest
from ..personal.feishu_chat import FeishuChatSends
from .dialogue import _idempotency


class _Input(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class _Preview(_Input):
    text: str = Field(min_length=1, max_length=8000)


class _Confirm(_Input):
    confirmation_token: str = Field(pattern=r"^[A-Za-z0-9_-]{43}$")


def routes(system):
    router = APIRouter()
    service = FeishuChatSends(system.dialogue.store, getattr(system, "feishu_bots", None),
                              getattr(getattr(system, "dispatcher", None), "connector", None), system.clock)
    base = "/conversations/{cid}/feishu-sends"

    @router.get(base)
    async def list_sends(cid: str, request: Request, response: Response,
                         before: str | None = Query(None, max_length=80),
                         send_id: str | None = Query(None, min_length=1, max_length=80),
                         limit: int = Query(25, ge=1, le=50)):
        if before is not None and send_id is not None:
            raise InvalidRequest("请分别查询单条回执和历史分页。")
        response.headers["Cache-Control"] = "no-store"
        return await service.list(request.state.actor, cid, before=before, limit=limit, send_id=send_id)

    @router.post(base)
    async def create_preview(cid: str, payload: _Preview, request: Request, response: Response,
                             key: str | None = Header(None, alias="Idempotency-Key")):
        response.headers["Cache-Control"] = "no-store"
        return await service.preview(request.state.actor, cid, _idempotency(key), payload.text)

    @router.post(base + "/{send_id}/confirm")
    async def confirm_send(cid: str, send_id: str, payload: _Confirm, request: Request, response: Response,
                           key: str | None = Header(None, alias="Idempotency-Key")):
        response.headers["Cache-Control"] = "no-store"
        _idempotency(key)
        return await service.confirm(request.state.actor, cid, send_id, payload.confirmation_token)

    @router.post(base + "/{send_id}/cancel")
    async def cancel_send(cid: str, send_id: str, payload: _Input, request: Request, response: Response,
                          key: str | None = Header(None, alias="Idempotency-Key")):
        response.headers["Cache-Control"] = "no-store"
        _idempotency(key)
        return await service.cancel(request.state.actor, cid, send_id)

    return router
