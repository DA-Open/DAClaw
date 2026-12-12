"""Fixed, dual-authenticated device routes for project table sync."""

import re
from typing import Literal

from fastapi import APIRouter, Header, Request, Response
from pydantic import BaseModel, ConfigDict, Field, StrictInt, model_validator

from ..contracts import InvalidRequest
from .local_devices import _evidence_body


REGISTER = "/device/v1/table-syncs/register"
CHECK = "/device/v1/table-syncs/check"
VERSIONS = "/device/v1/table-syncs/versions"
SYNC_CALLS = frozenset({("POST", REGISTER), ("POST", CHECK), ("PUT", VERSIONS)})
_SYNC_ID = r"sync_[a-f0-9]{32}"
_MAX_REVISION = 10**19 - 1
_MAX_SEQUENCE = 10**18 - 1


class RegisterIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    project_id: str = Field(pattern=r"^project_[a-f0-9]{32}$")
    workspace_binding_id: str = Field(pattern=r"^workspace_[a-f0-9]{32}$")
    directory_id: str = Field(pattern=r"^dir_[a-f0-9]{32}$")
    source_id: str = Field(pattern=r"^source_[a-f0-9]{32}$")
    selection_id: str = Field(pattern=r"^selection_[a-f0-9]{32}$")
    format: Literal["csv", "xlsx"]
    expected_revision: StrictInt = Field(gt=0, le=_MAX_REVISION)


class CheckIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    sync_id: str = Field(pattern=f"^{_SYNC_ID}$")
    pending_sequence: StrictInt | None = Field(default=None, gt=0, le=_MAX_SEQUENCE)
    retire_uncommitted: bool = False

    @model_validator(mode="after")
    def retirement_needs_sequence(self):
        if self.retire_uncommitted and self.pending_sequence is None:
            raise ValueError("retirement requires the original operation sequence")
        return self


def routes(system, syncs):
    router = APIRouter()

    @router.post(REGISTER, status_code=201)
    async def register(request: Request, response: Response):
        payload = await _evidence_body(request, RegisterIn, 4096)
        response.headers["Cache-Control"] = "no-store"
        return await syncs.register(request.state.actor, request.state.local_device, **payload.model_dump())

    @router.post(CHECK)
    async def check(request: Request, response: Response):
        payload = await _evidence_body(request, CheckIn, 2048)
        response.headers["Cache-Control"] = "no-store"
        return await syncs.check(request.state.actor, request.state.local_device, **payload.model_dump())

    @router.put(VERSIONS, status_code=202)
    async def version(request: Request, response: Response,
                      sync_id: str | None = Header(None, alias="X-Dara-Sync-ID"),
                      sequence: str | None = Header(None, alias="Idempotency-Key"),
                      revision: str | None = Header(None, alias="Expected-Revision")):
        if not sync_id or not re.fullmatch(_SYNC_ID, sync_id):
            raise InvalidRequest("valid X-Dara-Sync-ID is required")
        if not sequence or not re.fullmatch(r"[1-9][0-9]{0,17}", sequence):
            raise InvalidRequest("Idempotency-Key must be the positive sync operation sequence")
        if not revision or not re.fullmatch(r"[1-9][0-9]{0,18}", revision):
            raise InvalidRequest("Expected-Revision must be the positive revision from the project source")
        response.headers["Cache-Control"] = "no-store"
        receipt, event = await syncs.publish(request.state.actor, request.state.local_device, sync_id, int(sequence),
                                             int(revision), request.stream())
        if event is not None:
            await system.proactive.on_event(event)
        return receipt

    @router.get("/projects/{project_id}/table-syncs")
    async def listing(project_id: str, request: Request):
        return {"items": await syncs.listing(request.state.actor, project_id)}

    @router.delete("/projects/{project_id}/table-syncs/{sync_id}")
    async def revoke(project_id: str, sync_id: str, request: Request):
        return await syncs.revoke(request.state.actor, project_id, sync_id)

    return router
