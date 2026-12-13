"""Owner management and separate credential-only device enrollment routes."""

from ipaddress import ip_address
from pathlib import PurePosixPath
import re

from fastapi import APIRouter, Request, Response
from pydantic import BaseModel, ConfigDict, Field, StrictInt, ValidationError, field_validator, model_validator

from ..contracts import ErrorCode, HarnessError, InvalidRequest
from ..device_labels import MAX_DEVICE_LABEL_LENGTH, device_label
from ..workspace_waits import message_receipt
from .auth import bearer_token


PAIR_CALL = ("POST", "/device/v1/pair")
DEVICE_CALLS = frozenset({("GET", "/device/v1/status"), ("POST", "/device/v1/directories")})
EVIDENCE_CHECK = "/device/v1/workspace-evidence/check"
EVIDENCE_UPLOAD = "/device/v1/workspace-evidence"
EVIDENCE_CALLS = frozenset({("POST", EVIDENCE_CHECK), ("POST", EVIDENCE_UPLOAD)})
WAIT_DETAIL = "/device/v1/workspace-waits/detail"
WAIT_SUBMIT = "/device/v1/workspace-waits/submit"
WAIT_CALLS = frozenset({("POST", WAIT_DETAIL), ("POST", WAIT_SUBMIT)})

_SHA256 = r"^[0-9a-f]{64}$"
_WINDOWS_DEVICE = re.compile(r"(?:con|prn|aux|nul|conin\$|conout\$|clock\$|com[1-9¹²³]|lpt[1-9¹²³])", re.I)


def require_device_transport(request):
    if request.url.scheme == "https":
        return
    try:
        loopback = request.client is not None and ip_address(request.client.host).is_loopback
    except ValueError:
        loopback = False
    if not loopback:
        raise DeviceTransportError("device routes require HTTPS outside loopback")


class DeviceTransportError(HarnessError):
    code = ErrorCode.UNAUTHENTICATED


class _Input(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class PairIn(_Input):
    project_id: str = Field(min_length=1, max_length=64)
    device_name: str = Field(min_length=1, max_length=MAX_DEVICE_LABEL_LENGTH)

    @field_validator("device_name")
    @classmethod
    def display_name(cls, value):
        return device_label(value)


class RegistrationIn(_Input):
    directory_id: str = Field(pattern=r"^dir_[a-f0-9]{32}$")
    alias: str = Field(min_length=1, max_length=MAX_DEVICE_LABEL_LENGTH)

    @field_validator("alias")
    @classmethod
    def display_name(cls, value):
        return device_label(value)


class ConfirmIn(_Input):
    expected_generation: StrictInt = Field(ge=1, le=2**31 - 1)


class EvidenceTarget(BaseModel):
    model_config = ConfigDict(extra="forbid")

    binding_id: str = Field(pattern=r"^workspace_[a-f0-9]{32}$")
    conversation_id: str = Field(pattern=r"^conv_[a-f0-9]{32}$")


class EvidenceCheckIn(EvidenceTarget):
    question_sha256: str | None = Field(default=None, pattern=_SHA256)


class EvidenceFragment(BaseModel):
    model_config = ConfigDict(extra="forbid")

    path: str = Field(min_length=1, max_length=512)
    file_sha256: str = Field(pattern=_SHA256)
    start_line: StrictInt = Field(ge=1, le=2**31 - 1)
    end_line: StrictInt = Field(ge=1, le=2**31 - 1)
    text: str = Field(min_length=1, max_length=4096)

    @model_validator(mode="after")
    def relative_excerpt(self):
        parts = self.path.split("/")
        if (len(self.path.encode("utf-8")) > 512
                or PurePosixPath(self.path).suffix.lower() not in {".txt", ".md"}
                or any(not p or p.startswith(".") or p.endswith((".", " "))
                       or _WINDOWS_DEVICE.fullmatch(p.partition(".")[0].rstrip())
                       or any(not c.isprintable() or c in '<>:"\\|?*' for c in p) for p in parts)):
            raise ValueError("workspace evidence requires a relative text path")
        if self.end_line < self.start_line or any(
            (ord(c) < 32 or 127 <= ord(c) <= 159) and c not in "\n\r\t" for c in self.text
        ):
            raise ValueError("invalid workspace evidence excerpt")
        return self


class EvidenceExcerpts(BaseModel):
    model_config = ConfigDict(extra="forbid")

    fragments: list[EvidenceFragment] = Field(min_length=1, max_length=4)

    @model_validator(mode="after")
    def excerpt_limit(self):
        if sum(len(fragment.text.encode("utf-8")) for fragment in self.fragments) > 4096:
            raise ValueError("workspace evidence exceeds the text limit")
        return self


class EvidenceIn(EvidenceTarget, EvidenceExcerpts):
    expected_generation: StrictInt = Field(ge=1, le=2**31 - 1)
    question_sha256: str = Field(pattern=_SHA256)


class WaitTarget(BaseModel):
    model_config = ConfigDict(extra="forbid")

    wait_id: str = Field(pattern=r"^msg_[a-f0-9]{32}$")


class WaitSubmission(WaitTarget, EvidenceExcerpts):
    observed_version: str | None = Field(default=None, pattern=_SHA256)


async def _evidence_body(request, model, limit):
    body = bytearray()
    async for block in request.stream():
        if len(body) + len(block) > limit:
            raise InvalidRequest("workspace evidence request exceeds the size limit")
        body.extend(block)
    try:
        return model.model_validate_json(body)
    except ValidationError:
        raise InvalidRequest("invalid workspace evidence request") from None


def _evidence_key(raw):
    if not raw or not raw.strip() or len(raw) > 200:
        raise InvalidRequest("a valid Idempotency-Key is required")
    return raw.strip()


def routes(devices, evidence=None, waits=None):
    router = APIRouter()

    @router.post("/me/devices/pairings", status_code=201)
    async def start(payload: PairIn, request: Request, response: Response):
        response.headers["Cache-Control"] = "no-store"
        return await devices.start_pairing(request.state.actor, payload.project_id, payload.device_name)

    @router.get("/me/devices")
    async def list_devices(request: Request):
        return {"items": await devices.devices(request.state.actor)}

    @router.delete("/me/devices/{device_id}")
    async def revoke_device(device_id: str, request: Request):
        return await devices.revoke_device(request.state.actor, device_id)

    @router.get("/projects/{project_id}/workspaces")
    async def list_bindings(project_id: str, request: Request):
        return {"items": await devices.bindings(request.state.actor, project_id)}

    @router.post("/projects/{project_id}/workspaces/{binding_id}/confirm")
    async def confirm(project_id: str, binding_id: str, payload: ConfirmIn, request: Request):
        return await devices.confirm(request.state.actor, project_id, binding_id, payload.expected_generation)

    @router.delete("/projects/{project_id}/workspaces/{binding_id}")
    async def revoke_binding(project_id: str, binding_id: str, request: Request):
        return await devices.revoke_binding(request.state.actor, project_id, binding_id)

    @router.post(PAIR_CALL[1], status_code=201)
    async def exchange(request: Request, response: Response):
        response.headers["Cache-Control"] = "no-store"
        return await devices.exchange(bearer_token(request.headers.get("authorization")))

    @router.get("/device/v1/status")
    async def device_status(request: Request):
        return {"device": request.state.local_device}

    @router.post("/device/v1/directories", status_code=201)
    async def register(payload: RegistrationIn, request: Request):
        return await devices.register(request.state.local_device, payload.directory_id, payload.alias)

    if evidence is not None:
        @router.post(EVIDENCE_CHECK)
        async def check(request: Request, response: Response):
            payload = await _evidence_body(request, EvidenceCheckIn, 1024)
            key = request.headers.get("idempotency-key")
            if (key is None) != (payload.question_sha256 is None):
                raise InvalidRequest("provide the Idempotency-Key together with the question digest")
            key = _evidence_key(key) if key is not None else None
            response.headers["Cache-Control"] = "no-store"
            return await evidence.check(request.state.local_device, payload.binding_id, payload.conversation_id,
                                        key=key, question_sha256=payload.question_sha256)

        @router.post(EVIDENCE_UPLOAD, status_code=201)
        async def upload(request: Request, response: Response):
            key = _evidence_key(request.headers.get("idempotency-key"))
            payload = await _evidence_body(request, EvidenceIn, 32768)
            response.headers["Cache-Control"] = "no-store"
            return await evidence.upload(request.state.local_device, key, **payload.model_dump())

    if waits is not None and waits.configured():
        @router.post(WAIT_DETAIL)
        async def local_wait_detail(request: Request, response: Response):
            payload = await _evidence_body(request, WaitTarget, 1024)
            response.headers["Cache-Control"] = "no-store"
            return await waits.detail(request.state.actor, request.state.local_device, payload.wait_id)

        @router.post(WAIT_SUBMIT)
        async def local_wait_submit(request: Request, response: Response):
            payload = await _evidence_body(request, WaitSubmission, 32768)
            response.headers["Cache-Control"] = "no-store"
            row = await waits.submit(request.state.actor, request.state.local_device, payload.wait_id,
                                     [fragment.model_dump() for fragment in payload.fragments],
                                     observed_version=payload.observed_version)
            return message_receipt(row)

    return router
