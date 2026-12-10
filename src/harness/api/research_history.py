"""Authorized research snapshots, pending run recovery, and archived exports."""
from fastapi import APIRouter, Header, Query, Request

from ..research_archive import Format, RunInput
from .dialogue import _idempotency
from .research import export_response


def routes(system):
    router = APIRouter(prefix="/research/runs")
    archive = system.research_archive

    @router.get("")
    async def list_runs(request: Request, before: str | None = Query(None, max_length=80),
                        limit: int = Query(20, ge=1, le=50)):
        return await archive.list(request.state.actor, before=before, limit=limit)

    @router.post("")
    async def create_run(payload: RunInput, request: Request,
                         key: str | None = Header(None, alias="Idempotency-Key")):
        return await archive.create(request.state.actor, payload, _idempotency(key))

    @router.get("/{run_id}")
    async def view_run(run_id: str, request: Request):
        return await archive.get(request.state.actor, run_id)

    @router.post("/{run_id}/finalize")
    async def finalize_run(run_id: str, request: Request):
        return await archive.finalize(request.state.actor, run_id)

    @router.get("/{run_id}/files/{format}")
    async def download(run_id: str, format: Format, request: Request):
        content, digest = await archive.file(request.state.actor, run_id, format)
        return export_response(content, format, digest=digest)

    @router.delete("/{run_id}")
    async def delete_run(run_id: str, request: Request):
        await archive.delete(request.state.actor, run_id)
        return {"deleted": True}

    return router
