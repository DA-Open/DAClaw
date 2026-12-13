"""Fixed dual-authenticated endpoints for the bounded CSV recipe."""

from typing import Literal

from fastapi import APIRouter, Header, Request, Response
from pydantic import BaseModel, ConfigDict, Field, StrictInt, model_validator

from ..device_labels import DEVICE_CREDENTIAL
from ..fixed_job_recipe import ColumnName, FrequencyResult, MAX_RESULT_BYTES, RECIPE
from .local_devices import _evidence_body, _evidence_key


PREFIX = "/device/v1/fixed-jobs"
FIXED_JOB_CALLS = frozenset(("POST", f"{PREFIX}/{operation}") for operation in ("check", "submit", "status"))


class Target(BaseModel):
    model_config = ConfigDict(extra="forbid")

    conversation_id: str = Field(pattern=r"^conv_[a-f0-9]{32}$")
    sync_id: str = Field(pattern=r"^sync_[a-f0-9]{32}$")


class Submit(Target):
    recipe: Literal[RECIPE]
    revision: StrictInt = Field(ge=1)
    sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    column: ColumnName
    result: FrequencyResult

    @model_validator(mode="after")
    def reject_credentials(self):
        if DEVICE_CREDENTIAL.search(self.column) or any(
            group.value is not None and DEVICE_CREDENTIAL.search(group.value) for group in self.result.groups
        ):
            raise ValueError("credential-like values cannot be submitted")
        return self


def routes(jobs):
    router = APIRouter(prefix=PREFIX)

    @router.post("/check")
    async def check(request: Request, response: Response):
        body = await _evidence_body(request, Target, 1024)
        response.headers["Cache-Control"] = "no-store"
        return await jobs.check(request.state.actor, request.state.local_device, **body.model_dump())

    @router.post("/submit", status_code=202)
    async def submit(request: Request, response: Response, key: str | None = Header(None, alias="Idempotency-Key")):
        body = await _evidence_body(request, Submit, MAX_RESULT_BYTES + 4096)
        response.headers["Cache-Control"] = "no-store"
        return await jobs.submit(request.state.actor, request.state.local_device, _evidence_key(key),
                                 **body.model_dump(mode="json"))

    @router.post("/status")
    async def status(request: Request, response: Response, key: str | None = Header(None, alias="Idempotency-Key")):
        body = await _evidence_body(request, Target, 1024)
        response.headers["Cache-Control"] = "no-store"
        return await jobs.status(request.state.actor, request.state.local_device, key=_evidence_key(key),
                                 **body.model_dump())

    return router
