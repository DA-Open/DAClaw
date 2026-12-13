"""Narrow authenticated metadata API used by the loopback folder bridge."""

from datetime import timedelta
from typing import Annotated

from fastapi import APIRouter, Header, Request
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, field_validator

from ..contracts import InvalidTransition
from ..device_labels import device_label
from ..folder_authority import FolderAuthority
from ..local_devices import WORKSPACE_TTL, _digest
from .local_devices import require_device_transport

PREFIX = "/local-folder/v1"
CREDENTIAL_HEADER = "X-Dara-Local-Credential"
Hex = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
Credential = Annotated[str, Header(alias=CREDENTIAL_HEADER, max_length=60)]


class Lookup(BaseModel):
    model_config = ConfigDict(extra="forbid")
    folder_id: Hex
    locator_id: Hex


class Open(Lookup):
    name: str = Field(min_length=1, max_length=100)
    alias: str = Field(min_length=1, max_length=80)
    receipt_id: Hex
    fingerprint: Hex
    selection_expiry: AwareDatetime
    grant_expiry: AwareDatetime
    validate_alias = field_validator("alias")(device_label)


class Renew(BaseModel):
    model_config = ConfigDict(extra="forbid")
    folder_id: Hex
    receipt_id: Hex
    fingerprint: Hex
    device_generation: int = Field(gt=0, strict=True)
    binding_generation: int = Field(gt=0, strict=True)


def routes(devices, clock):
    router = APIRouter(prefix=PREFIX)

    def authority(request):
        require_device_transport(request)
        owner = request.state.actor
        devices._require_management(owner)
        return FolderAuthority(devices, clock, owner)

    @router.get("/capabilities")
    async def capabilities(request: Request):
        who = authority(request).owner
        return {"version": 1, "scope_id": who.scope_id, "actor_id": who.actor_id}

    @router.post("/lookup")
    async def lookup(request: Request, data: Lookup, credential: Credential):
        _digest(credential, "dara-device-")
        return {"folder": await authority(request).lookup(data.folder_id, data.locator_id, credential)}

    @router.post("/open")
    async def open_folder(request: Request, data: Open, credential: Credential):
        _digest(credential, "dara-device-")
        now = clock()
        selection_expiry = min(data.selection_expiry, now + timedelta(minutes=5))
        grant_expiry = min(data.grant_expiry, now + WORKSPACE_TTL)
        if grant_expiry <= now:
            raise InvalidTransition("目录授权确认期限已到，请重新选择。")
        return await authority(request).open(
            **data.model_dump(exclude={"selection_expiry", "grant_expiry"}), credential=credential,
            selection_expiry=selection_expiry, grant_expiry=grant_expiry,
        )

    @router.get("/projects/{project_id}/grant")
    async def grant(project_id: str, request: Request,
                    credential: Annotated[str | None, Header(alias=CREDENTIAL_HEADER, max_length=60)] = None):
        if credential is not None:
            _digest(credential, "dara-device-")
        return {"folder": await authority(request).grant(project_id, credential)}

    @router.post("/projects/{project_id}/renew")
    async def renew(project_id: str, request: Request, data: Renew, credential: Credential):
        _digest(credential, "dara-device-")
        return await authority(request).renew(project_id, **data.model_dump(), credential=credential)

    return router
