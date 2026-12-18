"""Fixed dual-authenticated export routes and owner-only status."""

from typing import Literal

from fastapi import APIRouter, Header, Request, Response
from pydantic import BaseModel, ConfigDict, Field

from .local_devices import _evidence_body, _evidence_key


PREFIX = "/device/v1/exports"
EXPORT_CALLS = frozenset(("POST", PREFIX + "/" + name) for name in (
    "prepare", "prepare-revision", "revision-preview", "decision", "content", "begin-write", "receipt", "status",
    "report-copy",
))
_DIGEST = r"^[a-f0-9]{64}$"


class RevisionSource(BaseModel):
    model_config = ConfigDict(extra="forbid")

    conversation_id: str = Field(pattern=r"^conv_[a-f0-9]{32}$")
    message_id: str = Field(pattern=r"^msg_[a-f0-9]{32}:assistant$")
    binding_id: str = Field(pattern=r"^workspace_[a-f0-9]{32}$")


class Target(RevisionSource):
    destination_digest: str = Field(pattern=_DIGEST)


class Prepare(Target):
    artifact_id: str = Field(pattern=r"^art_[a-f0-9]{32}$")


class PrepareRevision(Target):
    base_sha256: str = Field(pattern=_DIGEST)


class RevisionPreview(RevisionSource):
    base_sha256: str = Field(pattern=_DIGEST)


class ReportCopy(RevisionSource):
    artifact_id: str = Field(pattern=r"^art_[a-f0-9]{32}$")


class Intent(BaseModel):
    model_config = ConfigDict(extra="forbid")

    export_id: str = Field(pattern=r"^export_[a-f0-9]{32}$")
    request_hash: str = Field(pattern=_DIGEST)


class Decision(Intent):
    decision: Literal["approve", "cancel"]


class Receipt(Intent):
    permit: str = Field(pattern=r"^[A-Za-z0-9_-]{43}$")
    outcome: Literal["written", "conflict", "not_written", "unknown"]
    sha256: str | None = Field(default=None, pattern=_DIGEST)


def routes(exports):
    router = APIRouter()

    @router.get("/conversations/{cid}/messages/{mid}/device-export-sources")
    async def choices(cid: str, mid: str, request: Request, response: Response):
        response.headers["Cache-Control"] = "no-store"
        return {"items": await exports.choices(request.state.actor, cid, mid)}

    @router.get("/conversations/{cid}/device-exports/{export_id}")
    async def owner_status(cid: str, export_id: str, request: Request, response: Response):
        response.headers["Cache-Control"] = "no-store"
        return await exports.status(request.state.actor, export_id, cid=cid)

    @router.post(PREFIX + "/prepare", status_code=201)
    async def prepare(request: Request, response: Response, key: str | None = Header(None, alias="Idempotency-Key")):
        body = await _evidence_body(request, Prepare, 4096)
        response.headers["Cache-Control"] = "no-store"
        return await exports.prepare(request.state.actor, request.state.local_device, _evidence_key(key), **body.model_dump())

    @router.post(PREFIX + "/prepare-revision", status_code=201)
    async def prepare_revision(
        request: Request, response: Response, key: str | None = Header(None, alias="Idempotency-Key"),
    ):
        body = await _evidence_body(request, PrepareRevision, 4096)
        response.headers["Cache-Control"] = "no-store"
        return await exports.prepare_revision(
            request.state.actor, request.state.local_device, _evidence_key(key), **body.model_dump(),
        )

    @router.post(PREFIX + "/revision-preview")
    async def revision_preview(request: Request, response: Response):
        body = await _evidence_body(request, RevisionPreview, 4096)
        response.headers["Cache-Control"] = "no-store"
        return await exports.revision_preview(request.state.actor, request.state.local_device, **body.model_dump())

    @router.post(PREFIX + "/report-copy")
    async def report_copy(request: Request, response: Response):
        body = await _evidence_body(request, ReportCopy, 4096)
        response.headers["Cache-Control"] = "no-store"
        return await exports.report_copy(request.state.actor, request.state.local_device, **body.model_dump())

    @router.post(PREFIX + "/decision")
    async def decision(request: Request, response: Response):
        body = await _evidence_body(request, Decision, 2048)
        response.headers["Cache-Control"] = "no-store"
        return await exports.decision(request.state.actor, request.state.local_device, **body.model_dump())

    @router.post(PREFIX + "/content")
    async def content(request: Request):
        body = await _evidence_body(request, Intent, 2048)
        data, source = await exports.content(request.state.actor, request.state.local_device, **body.model_dump())
        return Response(data, media_type=source["media_type"], headers={
            "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff", "Content-Disposition": "attachment",
            "X-Content-Hash": "sha256:" + source["sha256"],
        })

    @router.post(PREFIX + "/begin-write")
    async def begin(request: Request, response: Response):
        body = await _evidence_body(request, Intent, 2048)
        response.headers["Cache-Control"] = "no-store"
        return await exports.begin(request.state.actor, request.state.local_device, **body.model_dump())

    @router.post(PREFIX + "/receipt")
    async def receipt(request: Request, response: Response):
        body = await _evidence_body(request, Receipt, 2048)
        response.headers["Cache-Control"] = "no-store"
        return await exports.receipt(request.state.actor, request.state.local_device, **body.model_dump())

    @router.post(PREFIX + "/status")
    async def status(request: Request, response: Response):
        body = await _evidence_body(request, Intent, 2048)
        response.headers["Cache-Control"] = "no-store"
        return await exports.status(request.state.actor, **body.model_dump(), authenticated=request.state.local_device)

    return router
