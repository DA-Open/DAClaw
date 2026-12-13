"""Authenticate a project user and their device before accepting one text snapshot."""

from base64 import b64decode
from binascii import Error as Base64Error

from fastapi import APIRouter, Header, Request, Response
from pydantic import BaseModel, ConfigDict, Field, StrictInt

from ..contracts import InvalidRequest
from ..workspace_pages import MAX_SOURCES
from .local_devices import _evidence_body, _evidence_key


CHECK = "/device/v1/workspace-snapshots/check"
UPLOAD = "/device/v1/workspace-snapshots"
CHECK_MANY = f"{UPLOAD}/many/check"
UPLOAD_MANY = f"{UPLOAD}/many"
SNAPSHOT_CALLS = frozenset(("POST", path) for path in (CHECK, UPLOAD, CHECK_MANY, UPLOAD_MANY))


class Target(BaseModel):
    model_config = ConfigDict(extra="forbid")

    conversation_id: str = Field(pattern=r"^conv_[a-f0-9]{32}$")
    binding_id: str = Field(pattern=r"^workspace_[a-f0-9]{32}$")


class Check(Target):
    question_sha256: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")


class Source(BaseModel):
    model_config = ConfigDict(extra="forbid")

    relative_path: str = Field(min_length=1, max_length=512)
    file_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    content_base64: str = Field(min_length=4, max_length=32768)


class UploadTarget(Target):
    expected_generation: StrictInt = Field(gt=0, le=2**31 - 1)
    question_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")


class Snapshot(UploadTarget, Source):
    pass


class Sources(UploadTarget):
    sources: list[Source] = Field(min_length=1, max_length=MAX_SOURCES)


def _decode(data):
    try:
        return b64decode(data, validate=True)
    except (Base64Error, ValueError):
        raise InvalidRequest("invalid workspace snapshot encoding") from None


def routes(pages):
    router = APIRouter()

    @router.post(CHECK)
    async def check(request: Request, response: Response, key: str | None = Header(None, alias="Idempotency-Key")):
        return await _check(request, response, key, many=False)

    @router.post(CHECK_MANY)
    async def check_many(request: Request, response: Response, key: str | None = Header(None, alias="Idempotency-Key")):
        return await _check(request, response, key, many=True)

    async def _check(request, response, key, *, many):
        body = await _evidence_body(request, Check, 2048)
        if (key is None) != (body.question_sha256 is None):
            raise InvalidRequest("checking a previous snapshot requires a key and question hash")
        response.headers["Cache-Control"] = "no-store"
        return await pages.check(request.state.actor, request.state.local_device, **body.model_dump(),
                                 key=_evidence_key(key) if key is not None else None, many=many)

    @router.post(UPLOAD, status_code=201)
    async def upload(request: Request, response: Response, key: str | None = Header(None, alias="Idempotency-Key")):
        body = await _evidence_body(request, Snapshot, 40 * 1024)
        data = _decode(body.content_base64)
        response.headers["Cache-Control"] = "no-store"
        return await pages.upload(request.state.actor, request.state.local_device, _evidence_key(key),
                                  **body.model_dump(exclude={"content_base64"}), data=data)

    @router.post(UPLOAD_MANY, status_code=201)
    async def upload_many(request: Request, response: Response, key: str | None = Header(None, alias="Idempotency-Key")):
        body = await _evidence_body(request, Sources, 64 * 1024)
        sources = [(item.relative_path, item.file_sha256, _decode(item.content_base64)) for item in body.sources]
        response.headers["Cache-Control"] = "no-store"
        return await pages.upload_many(request.state.actor, request.state.local_device, _evidence_key(key),
                                       **body.model_dump(exclude={"sources"}), sources=sources)

    return router
