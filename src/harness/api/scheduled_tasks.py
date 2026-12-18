"""Account-scoped scheduled-task planning, management and run history."""
from fastapi import APIRouter, Header, Query, Request
from pydantic import ValidationError

from ..contracts import ErrorCode, InvalidRequest
from ..storage.scheduled_tasks import EditIn, PreviewIn, TaskSpec
from .errors import ApiError
from .local_devices import _evidence_key


async def _pause_and_confirm(tasks, actor, expected, spec, clock):
    """Only replan past scheduler ticks. Never replace a concurrent user edit."""
    from ..contracts import InvalidTransition, canonical_hash
    from ..cross_app import Change, Conflict, Resource, Snapshot, Unconfirmed, reconcile

    identifier = expected["id"]
    latest = expected

    async def read(owner):
        nonlocal latest
        latest = await tasks.get(owner, identifier)
        if any(latest[k] != expected[k] for k in TaskSpec.model_fields):
            raise InvalidTransition("任务内容已变化，请核对后重新暂停。")
        return Snapshot(canonical_hash(latest), latest["status"])

    async def pause(owner, revision, value, key):
        if value != "paused" or revision != canonical_hash(latest):
            raise Conflict
        try:
            await tasks.edit(owner, identifier, spec, True, clock(), expected=latest)
        except InvalidTransition:
            if await tasks.get(owner, identifier) == latest:
                raise
            raise Conflict from None

    async def plan(view):
        return Change("schedule", "paused")

    try:
        await reconcile(actor, "pause:" + identifier, {"schedule": Resource(read, pause)}, plan,
                        lambda view: view["schedule"].value in {"paused", "completed"},
                        permitted=lambda owner, name, op: owner == actor and name == "schedule",
                        max_steps=3)
    except (TimeoutError, ConnectionError, Unconfirmed, RuntimeError) as exc:
        raise InvalidTransition("暂时无法确认暂停结果，请刷新任务列表。") from exc
    return latest


def routes(system):
    router = APIRouter(prefix="/me/scheduled-tasks")
    tasks = system.scheduled_tasks
    runner = system.scheduler.scheduled_tasks

    async def require_active(actor, *, weather=False):
        reason = await runner.unavailable_reason(actor, weather=weather)
        if reason:
            raise ApiError(403, ErrorCode.FORBIDDEN, reason)

    async def require_local_account(request):
        if request.scope.get("dara.desktop_browser"):
            raise ApiError(403, ErrorCode.FORBIDDEN, "本机文件夹计划需要从 DaraOS 桌面版设置。")
        actor = request.state.actor
        if reason := await runner.local_unavailable_reason(actor):
            raise ApiError(403, ErrorCode.FORBIDDEN, reason)

    @router.get("")
    async def list_tasks(request: Request):
        actor = request.state.actor
        reason = await runner.unavailable_reason(actor)
        result = {"contextual_briefing": 1, "daily_weather": 1,
                  "can_schedule_weather": not await runner.unavailable_reason(actor, weather=True),
                  "items": await tasks.list(actor), "can_schedule": reason is None, "unavailable_reason": reason}
        if not request.scope.get("dara.desktop_browser") and tasks.workspace_enabled(actor):
            result["can_schedule_local_workspace"] = await runner.local_unavailable_reason(actor) is None
        return result

    @router.post("/local-receipt")
    async def local_receipt(request: Request, key: str | None = Header(None, alias="Idempotency-Key")):
        if request.scope.get("dara.desktop_browser"):
            raise ApiError(403, ErrorCode.FORBIDDEN, "本机文件夹计划回执请从 DaraOS 桌面版打开。")
        return await tasks.local_receipt(request.state.actor, _evidence_key(key))

    @router.post("/preview")
    async def preview(payload: PreviewIn, request: Request):
        actor = request.state.actor
        await require_active(actor)
        return await runner.preview(actor, payload)

    @router.post("")
    async def create(payload: TaskSpec, request: Request, key: str | None = Header(None, alias="Idempotency-Key")):
        actor = request.state.actor
        if payload.kind == "local_workspace":
            await require_local_account(request)
            return await tasks.create(actor, payload, runner.clock(), key=_evidence_key(key))
        await require_active(actor, weather=bool(payload.source.weather))
        if not payload.source.weather:
            await runner.require_model(actor, payload.model_profile_id)
        baseline = None
        if payload.kind == "web_change" and payload.schedule.kind == "once":
            baseline = await runner.baseline_for_once(payload)
            await require_active(actor)
        route_key = None
        if payload.delivery.feishu and runner.personal_feishu_enabled(actor):
            route_key = await runner.personal_feishu_key(actor, required=True)
        task_key = _evidence_key(key) if (payload.source.weather or payload.source.briefing) and key else None
        return await tasks.create(actor, payload, runner.clock(), baseline=baseline, feishu_route_key=route_key,
                                  key=task_key)

    @router.patch("/{task_id}")
    async def edit(task_id: str, payload: EditIn, request: Request):
        actor = request.state.actor
        expected = await tasks.get(actor, task_id)
        old = {key: expected[key] for key in TaskSpec.model_fields}
        previous = TaskSpec.model_validate(old)
        changes = payload.model_dump(exclude_unset=True, exclude={"paused"})
        if payload.source and payload.source.weather and not payload.source.weather.activities:
            changes.setdefault("use_preferences", False)
        try:
            spec = TaskSpec.model_validate(old | changes)
        except ValidationError:
            raise InvalidRequest("请核对任务的来源、运行时间和投递方式。") from None
        if spec.kind != "local_workspace" and (payload.paused is False or (changes and payload.paused is not True)):
            await require_active(actor, weather=bool(spec.source.weather))
            if not spec.source.weather:
                await runner.require_model(actor, spec.model_profile_id)
        if spec.kind == "local_workspace" and (payload.paused is False or (changes and payload.paused is not True)):
            await require_local_account(request)
        if (payload.paused is True and not changes and not spec.delivery.feishu
                and spec.kind != "local_workspace" and expected["status"] == "enabled"):
            return await _pause_and_confirm(tasks, actor, expected, spec, runner.clock)
        baseline = None
        reset_baseline = (spec.source != previous.source or spec.schedule != previous.schedule
                          or (payload.paused is False and expected["status"] == "paused"))
        if (spec.kind == "web_change" and spec.schedule.kind == "once" and reset_baseline
                and payload.paused is not True and (expected["status"] != "paused" or payload.paused is False)):
            baseline = await runner.baseline_for_once(spec)
            await require_active(actor)
        personal_feishu = runner.personal_feishu_enabled(actor)
        confirm_feishu = personal_feishu and payload.delivery is not None and payload.delivery.feishu and payload.paused is not True
        route_key = None
        if personal_feishu and spec.delivery.feishu and (confirm_feishu or payload.paused is False):
            route_key = await runner.personal_feishu_key(actor, required=confirm_feishu)
        return await tasks.edit(actor, task_id, spec, payload.paused, runner.clock(), expected=expected, baseline=baseline,
                                personal_feishu=personal_feishu, confirm_feishu=confirm_feishu, feishu_route_key=route_key)

    @router.delete("/{task_id}")
    async def delete(task_id: str, request: Request):
        await tasks.delete(request.state.actor, task_id, runner.clock())
        return {"deleted": True}

    @router.get("/{task_id}/runs")
    async def runs(task_id: str, request: Request, before: str | None = Query(None, max_length=72),
                   limit: int = Query(30, ge=1, le=100)):
        return await tasks.runs(request.state.actor, task_id, before=before, limit=limit)

    return router
