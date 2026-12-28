"""Authenticated offline and explicitly confirmed formal research evaluations."""
from typing import Annotated, Literal

from fastapi import APIRouter, Header, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field, StrictBool, field_validator

from .dialogue import _idempotency
from ..contracts import InvalidRequest
from ..research_benchmarks import GAIA2_PARTITIONS, SAMPLES
from ..research_evaluations import _FormalForbidden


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


class _Command(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


_Directory = Annotated[str, Field(pattern=r"^dir_[\da-f]{32}$")]


class _Inspect(_Command):
    action: Literal["inspect"]
    suite: str = Field(max_length=48)
    dataset_ref: _Directory
    partition: str | None = None

    @field_validator("partition")
    @classmethod
    def registered_partition(cls, value, info):
        if value is not None and (info.data.get("suite") != "gaia2-cli" or value not in GAIA2_PARTITIONS):
            raise ValueError("unsupported benchmark partition")
        return value


class _Prepare(_Inspect):
    action: Literal["prepare"]
    offset: int = Field(default=0, ge=0, le=10_000_000)
    count: int = Field(default=1, ge=1, le=10_000_000)
    output_ref: _Directory | None = None
    profile_id: str | None = Field(default=None, min_length=1, max_length=100)
    effort: Literal["low", "medium", "high"] = "low"


class _Download(_Command):
    action: Literal["download"]
    suite: str = Field(max_length=48)
    destination_ref: _Directory
    confirm_download: bool


class _Start(_Command):
    action: Literal["start"]
    plan_id: str = Field(pattern=r"^plan_[a-f0-9]{32}$")
    confirm_paid: bool


class _Manage(_Command):
    action: Literal["cancel", "reveal"]
    id: str = Field(pattern=r"^batch_[a-f0-9]{32}$")


Action = Annotated[_Inspect | _Prepare | _Download | _Start | _Manage, Field(discriminator="action")]


def _internal_only(request):
    if (not request.client or request.client.host not in ("127.0.0.1", "::1")
            or request.state.login_method != "bearer" or request.scope.get("dara.desktop_browser")
            or any(h in request.headers for h in ("origin", "sec-fetch-site", "cookie"))):
        raise _FormalForbidden("网页仅可查看评测成绩。")


def routes(service):
    router = APIRouter(prefix="/research/evaluations")

    @router.get("/workbench")
    async def workbench(request: Request, response: Response):
        response.headers["Cache-Control"] = "private, no-store"
        return await service.workbench(request.state.actor, desktop=request.scope.get("dara.desktop_eval") is True)

    @router.post("/workbench")
    async def command(payload: Action, request: Request, response: Response,
                      key: str | None = Header(None, alias="Idempotency-Key")):
        response.headers["Cache-Control"] = "private, no-store"
        local = service.local
        if request.scope.get("dara.desktop_eval") is not True or not local or not local.owns(request.state.actor):
            raise _FormalForbidden("仅可在本机桌面应用发起评测。")
        if isinstance(payload, _Start):
            if key != payload.plan_id or not payload.confirm_paid:
                raise InvalidRequest("请确认本次用量后再运行。")
            response.status_code = 202
        if isinstance(payload, _Download) and not payload.confirm_download:
            raise InvalidRequest("请确认下载来源和位置。")
        return await local.command(payload.action, **payload.model_dump(exclude={"action"}))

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
        _internal_only(request)
        response.headers["Cache-Control"] = "private, no-store"
        return await service.create(request.state.actor, payload.cases, _idempotency(key))

    @router.get("/runs/{run_id}")
    async def get_run(run_id: str, request: Request, response: Response):
        response.headers["Cache-Control"] = "private, no-store"
        return await service.get(request.state.actor, run_id)

    @router.post("/runs/{run_id}/cancel")
    async def cancel_run(run_id: str, request: Request, response: Response):
        _internal_only(request)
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
        _internal_only(request)
        response.headers["Cache-Control"] = "private, no-store"
        return await service.create_formal(request.state.actor, payload.suite, payload.confirm_paid, _idempotency(key))

    @router.get("/formal/runs/{run_id}")
    async def get_formal_run(run_id: str, request: Request, response: Response):
        response.headers["Cache-Control"] = "private, no-store"
        return await service.get(request.state.actor, run_id, formal=True)

    @router.post("/formal/runs/{run_id}/cancel")
    async def cancel_formal_run(run_id: str, request: Request, response: Response):
        _internal_only(request)
        response.headers["Cache-Control"] = "private, no-store"
        return await service.cancel(request.state.actor, run_id, formal=True)

    return router
