"""Trusted subscription/event endpoints and scope-isolated inbox access."""
import json
import shutil
from datetime import datetime
from typing import Literal

from fastapi import APIRouter, Header, Query, Request
from fastapi.responses import Response
from pydantic import BaseModel, ConfigDict, Field, model_validator

from ..contracts import (
    DeliveryMode, ErrorCode, Event, EventType, FeedbackLabel, FeedbackReason, Limits, NotFound, ProactivityLevel,
    Subscription, TaskStatus, Usage,
)
from ..dialogue_attachments import check_private_refs, private_ref_parts
from ..personal.analysis_types import SourceChangedEvent, VERSION_SOURCE, watch_candidates
from ..personal.data_cards import card_binding
from ..personal.silent_digest import check_feedback_target, silent_digest
from ..personal.transform_types import RERUN_CAPABILITY
from ..proactive_types import DataEvent, default_daily_budget
from ..storage.runtime_controls import pause_keys
from ..tasks.proactive_controller import active
from ..tasks.scheduler import HEARTBEAT_FILE, next_scheduled_check
from .errors import ApiError
from .inbox_cursor import InboxCursor

_WATCH_HISTORY_REASONS = {
    "source_changed", "subscription_inactive", "baseline_ended", "resource_permission_revoked",
    "source_not_in_baseline", "source_revision_superseded", "initial_source_version",
    "source_version_missing", "unchanged_source", "subscription_busy", "daily_budget", "scope_capacity",
    "upstream_transform_pending", "upstream_transform_failed", "paused",
}


class CreateSubscription(BaseModel):
    model_config = ConfigDict(extra="forbid")
    goal: str = Field(min_length=1, max_length=32768)
    subject_ref: str = Field(min_length=1, max_length=4096)
    resources: list[str] = Field(min_length=1, max_length=128)
    event_filter: dict[str, str] = Field(default_factory=dict)
    schedule: str | None = None
    capability_ref: Literal["data_card@1", "personal_watch@1", "analysis_watch@1"] = "data_card@1"
    limits: Limits = Field(default_factory=lambda: Limits(timeout_sec=600, max_model_calls=10, max_tool_calls=30, max_total_tokens=50000))
    daily_budget: Usage = Field(default_factory=default_daily_budget)
    proactivity: ProactivityLevel = ProactivityLevel.NORMAL
    delivery_mode: DeliveryMode = "digest"
    result_ttl_seconds: int = Field(7 * 24 * 3600, gt=0)
    quiet_hours: tuple[int, int] = (0, 0)
    focus: list[str] = Field(default_factory=list, max_length=64)
    expires_at: datetime | None = None
    baseline_ref: str | None = Field(None, max_length=200)
    watch: dict | None = None


class CreateEvent(BaseModel):
    model_config = ConfigDict(extra="forbid")
    source: str = Field(min_length=1, max_length=200)
    source_event_id: str = Field(min_length=1, max_length=200)
    subject_ref: str = Field(min_length=1, max_length=4096)
    data: DataEvent | SourceChangedEvent


class FeedbackEdit(BaseModel):
    model_config = ConfigDict(extra="forbid")
    label: FeedbackLabel | None = None
    feedback_reason: FeedbackReason | None = None
    clear_feedback: bool = False
    expected_feedback_version: int | None = Field(None, ge=0)

    @model_validator(mode="after")
    def validate_feedback(self):
        if self.clear_feedback and (self.label is not None or self.feedback_reason is not None):
            raise ValueError("clear_feedback cannot be combined with a label or reason")
        if self.feedback_reason is not None and self.label != "not_useful":
            raise ValueError("feedback_reason requires an explicit not_useful label")
        return self


class Ack(FeedbackEdit):
    status: Literal["read", "handled", "ignored"] | None = None

    @model_validator(mode="after")
    def require_ack_action(self):
        if self.status is None and self.label is None and not self.clear_feedback:
            raise ValueError("ack requires status, an explicit label or clear_feedback")
        if self.feedback_reason == "missed_alert":
            raise ValueError("missed_alert is available only on a model-silent decision")
        return self


class DecisionLabel(FeedbackEdit):
    @model_validator(mode="after")
    def require_explicit_feedback(self):
        if self.label is None and not self.clear_feedback:
            raise ValueError("an explicit label or clear_feedback is required")
        return self


class Pause(BaseModel):
    model_config = ConfigDict(extra="forbid")
    paused: bool


class Preferences(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_version: int | None = None
    goal: str | None = Field(None, min_length=1, max_length=32768)
    focus: list[str] | None = Field(None, max_length=64)
    proactivity: ProactivityLevel | None = None
    delivery_mode: DeliveryMode | None = None
    quiet_hours: tuple[int, int] | None = None
    schedule: str | None = None
    watch: dict | None = None
    expires_at: datetime | None = None
    daily_budget: Usage = Field(default_factory=Usage)
    result_ttl_seconds: int | None = Field(None, gt=0)


def preference_changes(payload):
    changes = payload.model_dump(exclude_unset=True, exclude={"expected_version"})
    for key in ("proactivity", "delivery_mode", "quiet_hours"):
        if changes.get(key) is None:
            changes.pop(key, None)
    return changes


def routes(system):
    router = APIRouter()
    dialogue = getattr(system, "dialogue", None)

    async def own_subscription(actor, subscription_id):
        if dialogue:
            sub = await system.repos.subscriptions.get(actor.scope_id, subscription_id)
            await dialogue.check_legacy_subscription_owner(actor, sub)

    async def own_inbox(actor, item_id, row=None, *, removed=False):
        if dialogue:
            sub = await dialogue.inbox_subscription(actor, item_id, row, removed=removed)
            await dialogue.check_legacy_subscription_owner(actor, sub)

    async def visible_inbox(actor, rows):
        if not dialogue:
            return rows
        visible = []
        for row in rows:
            try:
                await own_inbox(actor, row["id"], row=row)
            except NotFound:
                continue
            visible.append(row)
        return visible

    inbox_cursor = InboxCursor(system.config.artifact_root)

    @router.post("/subscriptions", status_code=201)
    async def create_subscription(payload: CreateSubscription, request: Request):
        actor = request.state.actor
        try:
            if payload.capability_ref == "data_card@1" and "project_source" in (payload.watch or {}):
                raise ValueError("请从项目数据源登记自动数据概览。")
            if dialogue:
                paths = [payload.subject_ref, *payload.resources]
                if any(private_ref_parts(system.proactive.versions, p) for p in paths):
                    if payload.capability_ref != "analysis_watch@1" or not (payload.baseline_ref or "").startswith("memory:"):
                        raise NotFound("private subscriptions need an accessible analysis baseline")
                    await check_private_refs(dialogue, actor, paths)
                await dialogue.baseline_owner(actor, payload.baseline_ref)
            sub = Subscription(
                scope_id=actor.scope_id, owner_id=actor.actor_id, daily_budget=payload.daily_budget,
                **payload.model_dump(exclude={"daily_budget"}),
            )
            return await system.proactive.create_subscription(sub)
        except PermissionError as exc:
            raise ApiError(403, ErrorCode.FORBIDDEN, str(exc)) from exc
        except ValueError as exc:
            raise ApiError(400, ErrorCode.INVALID_REQUEST, str(exc)) from exc

    @router.get("/subscriptions")
    async def subscriptions(request: Request):
        actor = request.state.actor
        rows = await system.repos.subscriptions.list_for_scope(actor.scope_id)
        visible = []
        for row in rows:
            try:
                if dialogue:
                    await dialogue.check_legacy_subscription_owner(actor, row)
            except NotFound:
                continue
            visible.append(row)
        return visible

    @router.get("/subscriptions/watch-candidates")
    async def analysis_watch_candidates(baseline_ref: str, request: Request):
        scope_id = request.state.actor.scope_id
        memory_id = baseline_ref.removeprefix("memory:").partition("@")[0]
        record = await system.repos.memories.get(scope_id, memory_id)
        if dialogue:
            await dialogue.memory_owner(request.state.actor, record)
        if not await system.delivery.memory_permitted(record):
            raise NotFound("analysis baseline is unavailable")
        try:
            baseline = await system.proactive.analysis_baseline(scope_id, baseline_ref)
            return watch_candidates(baseline.queries)
        except ValueError as exc:
            raise ApiError(400, ErrorCode.INVALID_REQUEST, str(exc)) from exc

    @router.patch("/subscriptions/{subscription_id}")
    async def update_preferences(subscription_id: str, payload: Preferences, request: Request):
        await own_subscription(request.state.actor, subscription_id)
        changes = preference_changes(payload)
        if "watch" in changes:
            sub = await system.repos.subscriptions.get(request.state.actor.scope_id, subscription_id)
            if card_binding(sub) or (sub.capability_ref == "data_card@1"
                                     and "project_source" in (changes["watch"] or {})):
                raise ApiError(400, ErrorCode.INVALID_REQUEST, "自动数据概览的数据源绑定不可修改。")
        try:
            return await system.proactive.update_preferences(request.state.actor.scope_id, subscription_id, changes,
                                                             expected_version=payload.expected_version)
        except PermissionError as exc:
            raise ApiError(403, ErrorCode.FORBIDDEN, str(exc)) from exc
        except ValueError as exc:
            raise ApiError(400, ErrorCode.INVALID_REQUEST, str(exc)) from exc

    @router.put("/runtime/pause")
    async def pause_scope(payload: Pause, request: Request):
        await system.repos.events.set_pause(f"scope:{request.state.actor.scope_id}", payload.paused, system.clock())
        return payload

    @router.put("/subscriptions/{subscription_id}/pause")
    async def pause_subscription(subscription_id: str, payload: Pause, request: Request):
        await own_subscription(request.state.actor, subscription_id)
        await system.repos.subscriptions.get(request.state.actor.scope_id, subscription_id)
        await system.repos.events.set_pause(f"subscription:{subscription_id}", payload.paused, system.clock())
        return payload

    @router.post("/subscriptions/{subscription_id}/check")
    async def check_subscription(subscription_id: str, request: Request):
        await own_subscription(request.state.actor, subscription_id)
        sub = await system.repos.subscriptions.get(request.state.actor.scope_id, subscription_id)
        if sub.capability_ref != "analysis_watch@1":
            raise ApiError(400, ErrorCode.INVALID_REQUEST, "manual check requires an analysis Watch")
        try:
            return await system.scheduler.check_analysis(sub)
        except PermissionError as exc:
            raise ApiError(403, ErrorCode.FORBIDDEN, str(exc)) from exc

    @router.get("/runtime/status")
    async def runtime_status(request: Request):
        actor = request.state.actor
        paused = await system.repos.events.pauses()
        root = system.config.artifact_root.resolve()
        try:
            snapshot = json.loads((root / HEARTBEAT_FILE).read_text(encoding="utf-8"))
            scheduler = {key: snapshot.get(key) for key in ("at", "error")} if isinstance(snapshot, dict) else None
        except (OSError, ValueError):
            scheduler = None
        disk_free = shutil.disk_usage(root).free if root.exists() else None
        inbox = await system.delivery.inbox(actor.scope_id)
        now = system.delivery.clock()
        runtime = []
        for sub in await system.repos.subscriptions.list_for_scope(actor.scope_id):
            try:
                if dialogue:
                    await dialogue.check_legacy_subscription_owner(actor, sub)
            except NotFound:
                continue
            records = await system.repos.subscriptions.decisions(actor.scope_id, sub.id)
            last = records[-1] if records else None
            task = await system.tasks.get(actor.scope_id, last.task_id) if last and last.task_id else None
            state, reason = "not_due", last.reason if last else None
            if sub.status == "revoked":
                state = "revoked"
            elif paused.intersection(pause_keys(actor.scope_id, sub.id, actor_id=sub.owner_id)) or reason == "daily_budget":
                state = "paused"
            elif task and task.error and task.error.code == ErrorCode.BUDGET_EXHAUSTED:
                state, reason = "paused", task.error.message
            elif task and task.status == TaskStatus.FAILED:
                state, reason = "failed", task.error.message if task.error else reason
            elif task and task.status not in (TaskStatus.SUCCEEDED, TaskStatus.CANCELLED):
                state = "checking"
            elif task and any(item.task_id == task.id for item in inbox):
                state = "result_ready"
            elif last and last.decision != "defer":
                state = "silent"
            if task and task.error and reason == task.error.message and not await system.delivery.task_permitted(task):
                reason = task.error.code
            pending = await system.repos.tasks.recent_subscription_tasks(
                actor.scope_id, sub.id, terminal=False, limit=1,
            )
            if pending and state not in ("revoked", "paused"):
                state, reason = "checking", None
            finished = await system.repos.tasks.recent_subscription_tasks(
                actor.scope_id, sub.id, terminal=True, limit=5,
            )
            recent = []
            for result in finished:
                authorized = await system.delivery.task_permitted(result)
                error = result.error.message if result.error and authorized else None
                recent.append({"task_id": result.id, "status": result.status, "completed_at": result.updated_at,
                               "reason": error or (result.error.code if result.error else None)})
            next_at, next_reason = None, None
            if state in ("revoked", "paused"):
                next_reason = state
            elif sub.expires_at is not None and sub.expires_at <= now:
                next_reason = "expired"
            elif not sub.schedule:
                next_reason = "waiting_for_data"
            else:
                next_at = next_scheduled_check(sub, now)
                if sub.expires_at is not None and sub.expires_at <= next_at:
                    next_at, next_reason = None, "expires_before_next_check"
            view = {"id": sub.id, "state": state, "reason": reason, "recent": recent,
                    "checking_task_id": pending[0].id if state == "checking" and pending else None,
                    "next_check_at": next_at, "next_check_reason": next_reason,
                    "last_check": last.decided_at if last else None,
                    "paused": f"subscription:{sub.id}" in paused}
            if (sub.capability_ref in {"analysis_watch@1", RERUN_CAPABILITY} and active(sub, now)
                    and system.delivery.subscription_permitted(sub)):
                paths = [sub.subject_ref] if sub.capability_ref == RERUN_CAPABILITY else sub.resources
                upstream = await system.proactive.transform_status(actor.scope_id, paths)
                if upstream and upstream["reason"] != "forbidden":
                    view["upstream_transform"] = upstream
                    if state != "paused":
                        failed = upstream["reason"] == "upstream_transform_failed"
                        view.update(state="failed" if failed else "checking", reason=upstream["reason"],
                                    checking_task_id=None if failed else upstream.get("task_id"))
                elif upstream is None and reason in {"upstream_transform_pending", "upstream_transform_failed"}:
                    view.update(state="not_due", reason=None)
            runtime.append(view)
        return {"scope_id": actor.scope_id, "actor_id": actor.actor_id, "global_paused": "global" in paused,
                "scope_paused": f"scope:{actor.scope_id}" in paused, "scheduler": scheduler,
                "disk_free_bytes": disk_free, "subscriptions": runtime}

    @router.delete("/subscriptions/{subscription_id}")
    async def revoke(subscription_id: str, request: Request):
        await own_subscription(request.state.actor, subscription_id)
        return await system.proactive.revoke(request.state.actor.scope_id, subscription_id)

    @router.get("/subscriptions/{subscription_id}/decisions")
    async def decisions(subscription_id: str, request: Request,
                        view: Literal["summary"] | None = None, limit: int = Query(12, ge=1, le=25)):
        actor = request.state.actor
        scope_id = actor.scope_id
        await own_subscription(actor, subscription_id)
        sub = await system.repos.subscriptions.get(scope_id, subscription_id)
        if view == "summary":
            if sub.owner_id != actor.actor_id or sub.capability_ref != "analysis_watch@1":
                raise NotFound("关注记录不可用。")
            if dialogue:
                await dialogue.subscription_access(sub, actor)
            rows = await system.repos.subscriptions.decisions(scope_id, subscription_id, limit=limit)
            current = await system.repos.subscriptions.get(scope_id, subscription_id)
            if dialogue:
                await dialogue.subscription_access(current, actor)
            return {"items": [
                {"at": row.decided_at, "decision": row.decision,
                 "reason": row.reason if row.reason in _WATCH_HISTORY_REASONS else None}
                for row in reversed(rows)
            ]}
        rows = await system.repos.subscriptions.decisions(scope_id, subscription_id)
        audit = [
            row if system.delivery.admission_permitted(sub, row) else row.model_copy(update={
                "input_snapshot": {}, "input_snapshot_ref": None, "evaluations": [],
            })
            for row in rows
        ]
        return Response("".join(row.model_dump_json() + "\n" for row in audit), media_type="application/x-ndjson")

    @router.get("/subscriptions/{subscription_id}/silent-digest")
    async def read_silent_digest(subscription_id: str, request: Request):
        await own_subscription(request.state.actor, subscription_id)
        return await silent_digest(system, request.state.actor.scope_id, subscription_id)

    @router.post("/subscriptions/{subscription_id}/decisions/{task_id}/label")
    async def label_decision(subscription_id: str, task_id: str, payload: DecisionLabel, request: Request):
        scope_id = request.state.actor.scope_id
        await own_subscription(request.state.actor, subscription_id)
        try:
            await check_feedback_target(system.delivery, scope_id, subscription_id, task_id, payload.feedback_reason)
        except ValueError as exc:
            raise ApiError(400, ErrorCode.INVALID_REQUEST, str(exc)) from exc
        return await system.repos.subscriptions.label_decision(
            scope_id, subscription_id, task_id, payload.label, system.delivery.clock(),
            **payload.model_dump(exclude={"label"}),
        )

    @router.post("/events", status_code=202)
    async def event(payload: CreateEvent, request: Request):
        if payload.source in {"scheduler", "scheduler-digest"} or payload.data.kind == "schedule":
            raise ApiError(400, ErrorCode.INVALID_REQUEST, "schedule events are created by Scheduler")
        if payload.source == VERSION_SOURCE or payload.source.startswith("harness:") or (isinstance(payload.data, SourceChangedEvent)
                                                and (payload.data.version_path is not None or payload.data.initial)):
            raise ApiError(400, ErrorCode.INVALID_REQUEST, "dataset version events are created by the dataset endpoint")
        paths = [payload.subject_ref]
        if isinstance(payload.data, SourceChangedEvent):
            paths.append(payload.data.path)
        if any(private_ref_parts(system.proactive.versions, path) for path in paths):
            raise ApiError(400, ErrorCode.INVALID_REQUEST, "private dataset events are registered at upload")
        event = Event(scope_id=request.state.actor.scope_id, type=EventType.EXTERNAL, source=payload.source,
                      source_event_id=payload.source_event_id, subject_ref=payload.subject_ref, payload=payload.data.model_dump())
        return {"tasks": await system.proactive.on_event(event)}

    @router.put("/datasets/versions", status_code=202)
    async def upload_version(source_path: str, request: Request,
                             key: str | None = Header(None, alias="Idempotency-Key")):
        versions = system.proactive.versions
        if versions is None:
            raise ApiError(404, ErrorCode.NOT_FOUND, "dataset versioning is unavailable")
        if not key or not key.strip() or len(key) > 200:
            raise ApiError(400, ErrorCode.INVALID_REQUEST, "Idempotency-Key header is required (1-200 characters)")
        actor = request.state.actor
        try:
            event = await versions.upload(actor.scope_id, source_path, key.strip(), request.stream())
        except PermissionError as exc:
            raise ApiError(403, ErrorCode.FORBIDDEN, str(exc)) from exc
        except ValueError as exc:
            raise ApiError(400, ErrorCode.INVALID_REQUEST, str(exc)) from exc
        tasks = await system.proactive.on_event(event)
        return {"revision": event.seq, "event_id": event.id, "tasks": tasks, **event.payload}

    @router.get("/inbox")
    async def inbox(request: Request, delivery_history: bool = False, snapshot: bool = False,
                    after: str | None = Query(None, max_length=128), limit: int = Query(100, ge=1, le=100)):
        actor = request.state.actor
        scope_id = actor.scope_id
        if not snapshot and after is None:
            return await visible_inbox(actor, await system.delivery.inbox_view(scope_id, delivery_history=delivery_history))
        if delivery_history or (snapshot and after is not None):
            raise ApiError(400, ErrorCode.INVALID_REQUEST, "choose a snapshot or a current inbox cursor")
        checkpoint = inbox_cursor.decode(scope_id, after) if after is not None else None
        page, sequence = await system.repos.delivery.sync_inbox(
            scope_id, system.delivery.clock, lambda now: system.delivery.inbox_view(scope_id, now=now),
            after=checkpoint, limit=limit,
        )
        if dialogue:
            if snapshot:
                page["items"] = await visible_inbox(actor, page["items"])
            else:
                permitted = []
                for change in page["changes"]:
                    try:
                        await own_inbox(actor, change["id"], row=change.get("item"), removed=change["type"] == "remove")
                    except NotFound:
                        continue
                    permitted.append(change)
                page["changes"] = permitted
        return page | {"cursor": inbox_cursor.encode(scope_id, sequence)}

    @router.get("/inbox/{item_id}/result")
    async def inbox_result(item_id: str, request: Request):
        await own_inbox(request.state.actor, item_id)
        return await system.delivery.read(request.state.actor.scope_id, item_id, explicit=True)

    @router.post("/inbox/{item_id}/ack")
    async def ack(item_id: str, payload: Ack, request: Request):
        await own_inbox(request.state.actor, item_id)
        if payload.label is not None or payload.clear_feedback:
            label, source = payload.label, "explicit"
        else:
            label, source = {"read": (None, None), "handled": ("useful", "behavior"),
                             "ignored": ("not_useful", "behavior")}[payload.status]
        return await system.delivery.acknowledge(
            request.state.actor.scope_id, item_id, payload.status, label, label_source=source,
            **payload.model_dump(exclude={"status", "label"}),
        )

    return router
