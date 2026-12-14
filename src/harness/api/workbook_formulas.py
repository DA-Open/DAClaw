"""HTTP endpoints for previewing a formula task and downloading its XLSX copy."""
from fastapi import APIRouter, Header, Request, Response
from pydantic import BaseModel, ConfigDict, Field

from .. import workbook_formulas as formulas
from ..workbook_formulas import enabled
from .dialogue import _idempotency, _submission


class _Version(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    source_id: str = Field(min_length=1, max_length=160)
    expected_revision: int = Field(strict=True, ge=1, le=2**63 - 1)


class _Preview(_Version):
    instruction: str = Field(min_length=1, max_length=2000)


class _Submit(_Preview):
    prompt_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")


class _Copy(_Version):
    message_id: str = Field(min_length=1, max_length=80)


def routes(dialogue):
    router = APIRouter(prefix="/projects/{project_id}/conversations/{cid}/workbook-formulas")

    @router.post("/prompt")
    async def preview(project_id: str, cid: str, payload: _Preview, request: Request, response: Response):
        response.headers["Cache-Control"] = "no-store"
        return await formulas.preview(dialogue, request.state.actor, project_id, cid, payload.source_id,
                                      payload.expected_revision, payload.instruction)

    @router.post("/submit", status_code=202)
    async def submit(project_id: str, cid: str, payload: _Submit, request: Request,
                     key: str | None = Header(None, alias="Idempotency-Key")):
        entry = await formulas.submit(dialogue, request.state.actor, project_id, cid, payload.source_id,
                                      payload.expected_revision, payload.instruction, payload.prompt_sha256,
                                      _idempotency(key))
        return _submission(entry)

    @router.post("/copy")
    async def copy(project_id: str, cid: str, payload: _Copy, request: Request):
        content = await formulas.copy(dialogue, request.state.actor, project_id, cid, payload.source_id,
                                      payload.expected_revision, payload.message_id)
        return Response(content, media_type=formulas._XLSX, headers={
            "Cache-Control": "no-store", "Content-Disposition": 'attachment; filename="formula-copy.xlsx"',
        })

    return router
