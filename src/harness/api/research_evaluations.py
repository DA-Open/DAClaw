"""Authenticated offline and explicitly confirmed formal research evaluations."""
from typing import Literal

from fastapi import APIRouter, Header, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field, StrictBool, field_validator

from .dialogue import _idempotency
from ..research_benchmarks import SAMPLES


class RunInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    cases: list[Literal["data", "memory", "sheet", "events", "replan"]] = Field(min_length=1, max_length=4)


class FormalRunInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    suite: str
    confirm_paid: StrictBool

    @field_validator("suite")
    @classmethod
    def registered(cls, value):
        if value not in SAMPLES and value not in ("appworld", "sheet"):
            raise ValueError("unknown benchmark")
        return value


def routes(service):
    router = APIRouter(prefix="/research/evaluations")

    @router.get("/catalog")
    async def catalog(response: Response):
        response.headers["Cache-Control"] = "private, no-store"
        return service.catalog()

    @router.get("/runs")
    async def list_runs(request: Request, response: Response, limit: int = Query(30, ge=1, le=50)):
        response.headers["Cache-Control"] = "private, no-store"
        return await service.list(request.state.actor, limit=limit)

    @router.post("/runs", status_code=202)
    async def create_run(payload: RunInput, request: Request, response: Response,
                         key: str | None = Header(None, alias="Idempotency-Key")):
        response.headers["Cache-Control"] = "private, no-store"
        return await service.create(request.state.actor, payload.cases, _idempotency(key))

    @router.get("/runs/{run_id}")
    async def get_run(run_id: str, request: Request, response: Response):
        response.headers["Cache-Control"] = "private, no-store"
        return await service.get(request.state.actor, run_id)

    @router.post("/runs/{run_id}/cancel")
    async def cancel_run(run_id: str, request: Request, response: Response):
        response.headers["Cache-Control"] = "private, no-store"
        return await service.cancel(request.state.actor, run_id)

    @router.get("/formal/catalog")
    async def formal_catalog(request: Request, response: Response):
        response.headers["Cache-Control"] = "private, no-store"
        return await service.formal_availability(request.state.actor)

    @router.get("/formal/runs")
    async def list_formal_runs(request: Request, response: Response, limit: int = Query(30, ge=1, le=50)):
        response.headers["Cache-Control"] = "private, no-store"
        return await service.list(request.state.actor, limit=limit, formal=True)

    @router.post("/formal/runs", status_code=202)
    async def create_formal_run(payload: FormalRunInput, request: Request, response: Response,
                                key: str | None = Header(None, alias="Idempotency-Key")):
        response.headers["Cache-Control"] = "private, no-store"
        return await service.create_formal(request.state.actor, payload.suite, payload.confirm_paid, _idempotency(key))

    @router.get("/formal/runs/{run_id}")
    async def get_formal_run(run_id: str, request: Request, response: Response):
        response.headers["Cache-Control"] = "private, no-store"
        return await service.get(request.state.actor, run_id, formal=True)

    @router.post("/formal/runs/{run_id}/cancel")
    async def cancel_formal_run(run_id: str, request: Request, response: Response):
        response.headers["Cache-Control"] = "private, no-store"
        return await service.cancel(request.state.actor, run_id, formal=True)

    return router
