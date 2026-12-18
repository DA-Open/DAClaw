"""The Harness HTTP API (spec 5.1), over one ``HarnessSystem``.

| Route | Does |
|---|---|
| ``POST /tasks`` | create a Main task; ``Idempotency-Key`` header; 202 |
| ``GET /tasks/{id}`` | status, version, wait reason, pending approvals, cleanup, usage, result, error |
| ``GET /tasks/{id}/events`` | SSE progress; ``Last-Event-ID`` resumes; ``final`` once the task stops |
| ``POST /tasks/{id}/cancel`` | idempotent cancel request |
| ``POST /tasks/{id}/resume`` | add input references and requeue a waiting/input task at the expected version |
| ``POST /tasks/{id}/approvals/{action_id}`` | record the owner's decision for the specified request hash |
| ``POST /tasks/{id}/actions/{action_id}/resolve`` | record the owner's decision about an uncertain side effect |
| ``GET /tasks/{id}/trace`` | the task's timeline (``trace.build_trace``) |
| ``GET /artifacts/{id}`` | an artifact's content, by byte range |

Workers restore checkpoints on their next claim. The scheduler runs recovery
ticks for expired leases and unresolved actions. The proactive routes handle
subscriptions, events and the inbox.

The API never runs model or tool calls in a request (spec 2): it only talks
to TaskService and the stores. Workers run tasks, in this process
(``--with-worker``) or in separate processes sharing PostgreSQL and artifacts.

Identity comes from the bearer token (``api.auth``), never from the body:
``agent_role`` is always ``main`` and ``prefer_background`` only picks the
lane. Another scope's task or artifact is 404, the same as a missing one.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from typing import Annotated, Any

from fastapi import FastAPI, Header, Query, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field

from ..app import HarnessSystem
from ..contracts import (
    Acceptance,
    ActionStatus,
    Actor,
    AgentRole,
    ErrorCode,
    HarnessError,
    Limits,
    NotFound,
    RemainingBudget,
    RunLane,
    Task,
    TaskOrigin,
    TaskRequest,
    TaskStatus,
    TriggerType,
    WaitCondition,
    utcnow,
)
from ..storage.repositories import MAX_INPUT_REFS
from ..trace import build_trace
from ..tasks.recovery import needs_manual_confirmation
from ..tools.gateway import reconciliation_history
from . import errors
from .auth import TokenAuth, bearer_token
from .local_devices import DEVICE_CALLS, EVIDENCE_CALLS, PAIR_CALL, WAIT_CALLS, require_device_transport, routes as local_device_routes
from .local_folder_remote import routes as local_folder_remote_routes
from .device_exports import EXPORT_CALLS, routes as device_export_routes
from .fixed_jobs import FIXED_JOB_CALLS, routes as fixed_job_routes
from .table_sync import SYNC_CALLS, routes as table_sync_routes
from .workspace_pages import SNAPSHOT_CALLS, routes as workspace_snapshot_routes
from .feishu_login import FeishuLogin, PUBLIC as LOGIN_PATHS
from .errors import ApiError
from .ranges import byte_range
from .approvals import approval_router
from .reconcile import reconciliation_router
from .memory import routes as memory_routes
from .transform import router as transform_router

MAIN_PROFILE = "main@1"
# Statuses after which the task does nothing until someone acts.
STOPPED = frozenset({TaskStatus.SUCCEEDED, TaskStatus.FAILED, TaskStatus.CANCELLED, TaskStatus.WAITING})
MAX_ARTIFACT_BYTES = 5 * 1024 * 1024
MAX_GOAL_CHARACTERS = 32_768
MAX_INPUT_REF_CHARACTERS = 4_096


class CreateTask(BaseModel):
    """POST /tasks body (spec 5.1). Unknown fields are refused, so a caller
    cannot slip in agent_role, scope_id or run_lane."""

    model_config = ConfigDict(extra="forbid")

    goal: str = Field(min_length=1, max_length=MAX_GOAL_CHARACTERS)
    input_refs: list[Annotated[str, Field(max_length=MAX_INPUT_REF_CHARACTERS)]] = Field(
        default_factory=list, max_length=MAX_INPUT_REFS
    )
    capability_ref: str
    acceptance: Acceptance = Field(default_factory=Acceptance)
    limits: Limits | None = None
    prefer_background: bool = False
    conversation_id: str | None = None
    subject_ref: str | None = None
    source_task_id: str | None = None


class CancelTask(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason: str = Field("user", min_length=1, max_length=500)


class ResumeTask(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_version: int = Field(ge=1)
    input_refs: list[Annotated[str, Field(max_length=MAX_INPUT_REF_CHARACTERS)]] = Field(
        default_factory=list, max_length=MAX_INPUT_REFS
    )


def task_view(task: Task) -> dict[str, Any]:
    """GET /tasks/{id}: what a caller may see of a task."""
    remaining = RemainingBudget.for_task(task, utcnow())
    return {
        "task_id": task.id,
        "status": str(task.status),
        "version": task.version,
        "agent_role": str(task.agent_role),
        "run_lane": str(task.run_lane),
        "goal": task.goal,
        "conversation_id": task.conversation_id,
        "capability_ref": task.capability_ref,
        "wait_condition": str(task.wait_condition) if task.wait_condition else None,
        "result_ref": task.result_ref,
        "error": task.error.model_dump(mode="json") if task.error else None,
        "usage": {**task.usage.model_dump(mode="json"), "total_tokens": task.usage.total_tokens},
        "limits": task.limits.model_dump(mode="json"),
        "remaining": remaining.model_dump(mode="json"),
        "cancel_requested": task.cancel_requested_at is not None,
        "created_at": task.created_at.isoformat(),
        "updated_at": task.updated_at.isoformat(),
        "deadline": task.deadline.isoformat() if task.deadline else None,
        "events_url": f"/tasks/{task.id}/events",
    }


def _sse(event_id: int | None, event: str, data: dict[str, Any]) -> str:
    lines = []
    if event_id is not None:
        lines.append(f"id: {event_id}")
    lines.append(f"event: {event}")
    lines.append("data: " + json.dumps(data, ensure_ascii=False, default=str))
    return "\n".join(lines) + "\n\n"


def create_app(
    system: HarnessSystem,
    auth: TokenAuth,
    *,
    poll_interval_sec: float = 0.5,
    max_poll_interval_sec: float = 5.0,
    keepalive_sec: float = 15.0,
    lifespan=None,
    web_login: FeishuLogin | None = None,
) -> FastAPI:
    """``lifespan`` (an async context manager factory) runs around the
    server, e.g. to start a worker in this process."""
    if poll_interval_sec <= 0 or max_poll_interval_sec < poll_interval_sec or keepalive_sec <= 0:
        raise ValueError("poll intervals must be positive and ordered; keepalive_sec must be positive")
    active_streams: dict[str, int] = {}
    dialogue = getattr(system, "dialogue", None)
    local_devices = getattr(system, "local_devices", None)
    workspace_evidence = getattr(dialogue, "workspace_evidence", None)
    workspace_waits = getattr(dialogue, "workspace_waits", None)
    waits_configured = workspace_waits is not None and workspace_waits.configured()
    table_syncs = getattr(dialogue, "table_syncs", None)
    device_exports = getattr(dialogue, "device_exports", None)
    fixed_jobs = getattr(dialogue, "fixed_jobs", None)
    workspace_pages = getattr(dialogue, "workspace_pages", None)
    pages_configured = workspace_pages is not None and workspace_pages.configured()

    class LimitedEventStream(StreamingResponse):
        async def __call__(self, scope, receive, send):
            request = Request(scope, receive)
            scope_id = request.state.actor.scope_id
            # No await between checking and reserving: all requests in this
            # API process share the event loop. Counts are per authenticated scope.
            if (
                sum(active_streams.values()) >= system.config.sse_max_connections
                or active_streams.get(scope_id, 0) >= system.config.sse_max_connections_per_scope
            ):
                response = JSONResponse(
                    errors.body(request, ErrorCode.LIMITS_EXCEEDED, "too many event streams; retry later", True),
                    status_code=429,
                    headers={"Retry-After": "1"},
                )
                await response(scope, receive, send)
                return
            active_streams[scope_id] = active_streams.get(scope_id, 0) + 1
            try:
                await super().__call__(scope, receive, send)
            finally:
                # Covers disconnects, cancellation and send/iterator failures,
                # including disconnects before the iterator first runs.
                active_streams[scope_id] -= 1
                if not active_streams[scope_id]:
                    del active_streams[scope_id]

    app = FastAPI(
        title="DaraOS harness", version="0.1", docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan
    )
    errors.install(app)
    if web_login:
        app.include_router(web_login.router())
    app.include_router(approval_router(system))
    app.include_router(reconciliation_router(system))
    if local_devices is not None:
        app.include_router(local_device_routes(local_devices, workspace_evidence, workspace_waits))
        if getattr(system.config, "remote_local_folders", False):
            app.include_router(local_folder_remote_routes(local_devices, system.clock))
    if table_syncs is not None:
        app.include_router(table_sync_routes(system, table_syncs))
    if pages_configured:
        app.include_router(workspace_snapshot_routes(workspace_pages))
    if device_exports is not None:
        app.include_router(device_export_routes(device_exports))
    if fixed_jobs is not None:
        app.include_router(fixed_job_routes(fixed_jobs))

    @app.middleware("http")
    async def _request_id(request: Request, call_next):
        # Authentication comes before body validation, so a caller without a
        # token learns nothing about the request format (401, not 400).
        desktop = getattr(web_login, "desktop", None)
        login_path = request.url.path in LOGIN_PATHS or (desktop and request.url.path in {
            "/auth/feishu/desktop", "/auth/feishu/desktop/access",
        })
        if request.url.path != "/healthz" and not (web_login and login_path):
            try:
                authorization = request.headers.get("authorization")
                operation = request.method, request.url.path
                dual_auth = (waits_configured and operation in WAIT_CALLS
                             or table_syncs is not None and operation in SYNC_CALLS
                             or pages_configured and operation in SNAPSHOT_CALLS
                             or device_exports is not None and operation in EXPORT_CALLS
                             or fixed_jobs is not None and operation in FIXED_JOB_CALLS)
                device_call = (dual_auth or operation in DEVICE_CALLS
                               or (workspace_evidence is not None and operation in EVIDENCE_CALLS))
                if local_devices is not None and (operation == PAIR_CALL or device_call):
                    require_device_transport(request)
                    if device_call:
                        request.state.local_device = await local_devices.authenticate(bearer_token(authorization))
                    if dual_auth:
                        request.state.actor = auth.actor(request.headers.get("x-dara-user-authorization"))
                else:
                    browser_actor = web_login.actor(request) if web_login and not authorization else None
                    if browser_actor and request.method not in {"GET", "HEAD", "OPTIONS"} and request.headers.get("origin") != web_login.origin:
                        return JSONResponse({"message": "请从当前网站操作。"}, status_code=403)
                    request.state.actor = browser_actor or auth.actor(authorization)
                    native = desktop and desktop.enrolled(authorization or "")
                    request.state.native_evaluation = bool(native)
                    request.state.login_method = "feishu" if browser_actor or native else request.scope.get("dara.login_method", "bearer")
                    if desktop and not native:
                        request.scope["dara.desktop_browser"] = True
                        if desktop.device_only(request.url.path):
                            return JSONResponse({"message": "请在桌面应用中操作。"}, status_code=403)
            except HarnessError as exc:
                response = JSONResponse(errors.body(request, exc.code, exc.message), status_code=401)
                response.headers["X-Request-ID"] = errors.request_id(request)
                return response
        try:
            response = await call_next(request)
        except Exception:  # noqa: BLE001 - last resort; no details to the client
            errors.log.exception("request %s failed", errors.request_id(request))
            response = JSONResponse(errors.body(request, ErrorCode.INTERNAL, "internal error"), status_code=500)
        response.headers["X-Request-ID"] = errors.request_id(request)
        return response

    def actor(request: Request) -> Actor:
        return request.state.actor

    async def own_task(who: Actor, task_id: str) -> Task:
        try:
            task = await system.tasks.get(who.scope_id, task_id)
            if dialogue:
                await dialogue.check_task(who, task)
            return task
        except NotFound:
            raise ApiError(404, ErrorCode.NOT_FOUND, f"task {task_id} not found") from None

    async def readable_task(who: Actor, task_id: str) -> Task:
        task = await own_task(who, task_id)
        if not await system.delivery.task_permitted(task):
            raise ApiError(404, ErrorCode.NOT_FOUND, f"task {task_id} not found")
        return task

    def check_inputs(who: Actor, refs: list[str], *, subject: str | None = None) -> None:
        """Files named in input_refs must sit in the caller's directories
        (the gateway refuses them at run time anyway; this answers 400 now)."""
        from pathlib import Path

        from ..dialogue_attachments import private_ref_parts

        if any(private_ref_parts(system.proactive.versions, ref) for ref in [subject, *refs]):
            raise ApiError(400, ErrorCode.FORBIDDEN, "use the authenticated attachment or project source")
        for ref in refs:
            if not ref.startswith("file:"):
                continue
            raw = ref[len("file:"):]
            if raw.startswith("//"):
                raw = raw[2:]
            try:
                # Windows resolve(strict=False) tolerates NUL and expanduser can
                # invent a sibling profile for a nonexistent named account.
                if not raw or "\x00" in raw:
                    raise ValueError
                source = Path(raw)
                if raw.startswith("~") and source.parts[0] != "~" and not Path(source.parts[0]).expanduser().is_dir():
                    raise ValueError
                path = source.expanduser().resolve()
            except (ValueError, RuntimeError, OSError):
                raise ApiError(400, ErrorCode.INVALID_REQUEST, f"input {ref!r}: invalid file path") from None
            decision = system.policy.check_path(
                path, scope_id=who.scope_id, role=AgentRole.MAIN
            )
            if not decision.allowed:
                raise ApiError(400, ErrorCode.FORBIDDEN, f"input {ref!r}: {decision.reason}")

    @app.get("/healthz")
    async def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.post("/tasks", status_code=202)
    async def create_task(
        payload: CreateTask,
        request: Request,
        idempotency_key: str | None = Header(None, alias="Idempotency-Key"),
    ) -> JSONResponse:
        who = actor(request)
        if not idempotency_key or not idempotency_key.strip() or len(idempotency_key) > 200:
            raise ApiError(400, ErrorCode.INVALID_REQUEST, "Idempotency-Key header is required (1-200 characters)")
        if (idempotency_key.strip().startswith(("dialogue:", "project-preview:"))
                or payload.capability_ref in {"dialogue_text@1", "dialogue_text@2", "table_preview@1"}
                or (payload.conversation_id or "").startswith("conv_")):
            raise ApiError(400, ErrorCode.INVALID_REQUEST, "use the conversation message endpoint")
        check_inputs(who, payload.input_refs, subject=payload.subject_ref)
        try:
            task_request = TaskRequest(
                request_key=idempotency_key.strip(),
                limits=payload.limits or system.config.default_limits,
                **payload.model_dump(exclude={"limits"}),
            )
        except ValueError as exc:
            raise ApiError(400, ErrorCode.INVALID_REQUEST, str(exc)) from None
        origin = TaskOrigin(
            agent_role=AgentRole.MAIN,
            agent_profile_ref=MAIN_PROFILE,
            run_lane=RunLane.BACKGROUND if payload.prefer_background else RunLane.FOREGROUND,
            trigger_type=TriggerType.USER,
            trigger_ref=idempotency_key.strip(),
        )
        try:
            task = await system.tasks.create(task_request, who, origin)
        except NotFound as exc:
            # An unknown capability or profile is a bad request, not a missing task.
            raise ApiError(400, ErrorCode.INVALID_REQUEST, exc.message) from None
        return JSONResponse(
            {
                "task_id": task.id,
                "agent_role": str(task.agent_role),
                "run_lane": str(task.run_lane),
                "status": str(task.status),
                "events_url": f"/tasks/{task.id}/events",
            },
            status_code=202,
        )

    @app.get("/tasks/{task_id}")
    async def get_task(task_id: str, request: Request) -> dict[str, Any]:
        who = actor(request)
        task = await own_task(who, task_id)
        actions = []
        if task.status is TaskStatus.WAITING and task.wait_condition is WaitCondition.APPROVAL:
            actions = await system.repos.actions.list_for_task(task.id)
        unsettled = await system.repos.actions.list_unsettled(task.id)
        history = await reconciliation_history(system.repos.events, task)
        by_action = {}
        for event in history:
            by_action.setdefault(event.payload["action_id"], []).append(event)
        return task_view(task) | {
            "pending_approvals": [{
                "action_id": action.id, "tool": action.tool, "logical_key": action.logical_key,
                "request_hash": action.request_hash, "args_ref": action.args_ref, "created_at": action.created_at.isoformat(),
            } for action in actions if action.status is ActionStatus.NEEDS_APPROVAL],
            "cleanup": ("pending_reconciliation" if unsettled else "done") if task.status is TaskStatus.CANCELLED else None,
            "unsettled_actions": [{
                "action_id": action.id, "tool": action.tool, "status": action.status.value,
                "needs_manual_confirmation": needs_manual_confirmation(by_action.get(action.id, [])),
                "reconciliation_ref": by_action[action.id][-1].id if action.id in by_action else None,
            } for action in unsettled],
        }

    @app.post("/tasks/{task_id}/cancel")
    async def cancel_task(
        task_id: str, request: Request, payload: CancelTask | None = None
    ) -> dict[str, Any]:
        who = actor(request)
        await own_task(who, task_id)
        task = await system.tasks.request_cancel(who.scope_id, task_id, (payload or CancelTask()).reason)
        return task_view(task)

    @app.post("/tasks/{task_id}/resume")
    async def resume_task(task_id: str, payload: ResumeTask, request: Request) -> dict[str, Any]:
        who = actor(request)
        task = await own_task(who, task_id)
        if task.actor_id != who.actor_id:
            raise ApiError(403, ErrorCode.FORBIDDEN, "only the task actor may resume it")
        if task.request_key.startswith("dialogue:") and payload.input_refs:
            raise ApiError(400, ErrorCode.INVALID_REQUEST, "submit a new project turn to change sources")
        check_inputs(who, payload.input_refs)
        resumed = await system.tasks.resume(
            who.scope_id, task_id, expected_version=payload.expected_version, input_refs=payload.input_refs
        )
        return task_view(resumed)

    @app.get("/tasks/{task_id}/trace")
    async def get_trace(task_id: str, request: Request) -> dict[str, Any]:
        who = actor(request)
        await readable_task(who, task_id)
        detail = await build_trace(system.repos, system.artifacts, who.scope_id, task_id)
        await readable_task(who, task_id)
        return detail

    @app.get("/tasks/{task_id}/events")
    async def task_events(
        task_id: str,
        request: Request,
        last_event_id: str | None = Header(None, alias="Last-Event-ID"),
    ) -> StreamingResponse:
        who = actor(request)
        observed = await readable_task(who, task_id)
        try:
            after = int(last_event_id) if last_event_id else 0
        except ValueError:
            raise ApiError(400, ErrorCode.INVALID_REQUEST, "Last-Event-ID must be an event id from this stream") from None

        async def permitted(task):
            try:
                if dialogue:
                    await dialogue.check_task(who, task)
                return await system.delivery.task_permitted(task)
            except NotFound:
                return False

        async def stream() -> AsyncIterator[str]:
            cursor = after
            idle = 0.0
            delay = poll_interval_sec
            while True:
                if await request.is_disconnected():
                    return  # a dropped client does not cancel the task (spec 5.1)
                if not await permitted(observed):
                    return
                events = await system.repos.events.list(who.scope_id, task_id=task_id, after_seq=cursor, limit=200)
                for e in events:
                    if not await permitted(observed):
                        return
                    cursor = e.seq
                    yield _sse(e.seq, "progress", {"type": str(e.type), **e.payload, "occurred_at": e.occurred_at.isoformat()})
                if events:
                    idle = 0.0
                    delay = poll_interval_sec
                    continue
                # Caught up. "final" goes out only once the result is committed
                # (spec 5.1) and every event up to it has been sent.
                task = await system.tasks.get(who.scope_id, task_id)
                if task.status in STOPPED:
                    tail = await system.repos.events.list(who.scope_id, task_id=task_id, after_seq=cursor, limit=1)
                    if not tail:
                        if not await permitted(task):
                            return
                        yield _sse(None, "final", task_view(task))
                        return
                    continue
                wait = min(delay, keepalive_sec - idle)
                await asyncio.sleep(wait)
                idle += wait
                delay = min(delay * 2, max_poll_interval_sec)
                if idle >= keepalive_sec:
                    if not await permitted(observed):
                        return
                    idle = 0.0
                    yield ": keep-alive\n\n"

        return LimitedEventStream(
            stream(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    @app.get("/artifacts/{artifact_id}")
    async def get_artifact(
        artifact_id: str,
        request: Request,
        offset: int = Query(0, ge=0),
        length: int | None = Query(None, ge=1, le=MAX_ARTIFACT_BYTES),
    ) -> Response:
        who = actor(request)
        # Scope-check metadata before returning the size in a range error.
        # The store still owns file existence and content integrity checks.
        try:
            metadata = await system.repos.artifacts.get(who.scope_id, artifact_id)
        except NotFound:
            raise ApiError(404, ErrorCode.NOT_FOUND, f"artifact {artifact_id} not found") from None
        if dialogue:
            await dialogue.artifact_owner(who, metadata)
        if not await system.delivery.artifact_permitted(metadata):
            raise ApiError(404, ErrorCode.NOT_FOUND, f"artifact {artifact_id} not found")
        size = metadata.size_bytes
        etag = f'"{metadata.content_hash}"'
        partial = "offset" in request.query_params or "length" in request.query_params
        range_header = request.headers.get("range")
        if range_header is not None and partial:
            raise ApiError(400, ErrorCode.INVALID_REQUEST, "use Range or offset/length, not both")
        if range_header is not None and request.headers.get("if-range", etag) == etag:
            selected = byte_range(range_header, size)
            if selected is not None:
                offset, length = selected
                partial = True
        if partial and (offset >= size or length == 0):
            return JSONResponse(
                errors.body(request, ErrorCode.INVALID_REQUEST, "artifact range is not satisfiable"),
                status_code=416,
                headers={"Content-Range": f"bytes */{size}", "Accept-Ranges": "bytes"},
            )
        if not partial and size > MAX_ARTIFACT_BYTES:
            raise ApiError(
                413, ErrorCode.LIMITS_EXCEEDED,
                f"artifact exceeds {MAX_ARTIFACT_BYTES} bytes; request a byte range with Range or offset/length",
            )
        read_length = min(length if length is not None else size - offset, MAX_ARTIFACT_BYTES)
        try:
            content = await system.artifacts.read(
                artifact_id, who, offset=offset, length=read_length
            )
        except NotFound:
            raise ApiError(404, ErrorCode.NOT_FOUND, f"artifact {artifact_id} not found") from None
        if not await system.delivery.artifact_permitted(metadata):
            raise ApiError(404, ErrorCode.NOT_FOUND, f"artifact {artifact_id} not found")
        if dialogue:
            await dialogue.artifact_owner(who, metadata)
        ref = content.ref
        headers = {
            "X-Artifact-Id": ref.id,
            "X-Artifact-Size": str(ref.size_bytes),
            "X-Artifact-Offset": str(content.offset),
            "X-Content-Hash": ref.content_hash,
            "Cache-Control": "private, no-store",
            "Accept-Ranges": "bytes",
            "ETag": etag,
        }
        if partial:
            end = content.offset + len(content.content) - 1
            headers["Content-Range"] = f"bytes {content.offset}-{end}/{ref.size_bytes}"
        return Response(
            content=content.content,
            status_code=206 if partial else 200,
            media_type=ref.media_type,
            headers=headers,
        )

    from .proactive import routes
    from .suggestions import routes as suggestion_routes
    app.include_router(routes(system))
    app.include_router(memory_routes(system))
    app.include_router(transform_router(system))
    app.include_router(suggestion_routes(system))
    if dialogue:
        from .account import routes as account_routes
        from .dialogue import routes as dialogue_routes
        from .feishu_chat import routes as feishu_chat_routes
        app.include_router(account_routes(system))
        app.include_router(dialogue_routes(system))
        app.include_router(feishu_chat_routes(system))
        if getattr(system.config, "project_report_updates", False):
            from .report_input_updates import routes as update_routes

            app.include_router(update_routes(system))
        if getattr(system.config, "project_methods", False):
            from .project_methods import routes as method_routes
            app.include_router(method_routes(system))
        from .web_watches import routes as web_watch_routes
        app.include_router(web_watch_routes(system))
        if system.scheduled_tasks is not None:
            from .scheduled_tasks import routes as scheduled_task_routes
            app.include_router(scheduled_task_routes(system))
        from .data_workflows import routes as flow_routes
        app.include_router(flow_routes(system))
        from .project_overviews import routes as project_overview_routes
        app.include_router(project_overview_routes(system))
        from .research import router as research_router
        app.include_router(research_router)
        if system.research_archive is not None:
            from .research_history import routes as research_history_routes
            app.include_router(research_history_routes(system))
        if system.research_evaluations is not None:
            from .research_evaluations import routes as research_evaluation_routes
            app.include_router(research_evaluation_routes(system.research_evaluations))
    return app


__all__ = ["CreateTask", "ResumeTask", "create_app", "task_view"]
