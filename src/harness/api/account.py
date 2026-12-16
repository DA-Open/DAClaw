"""Settings that are addressed only through the current authenticated actor."""

import json
import os
import re
from collections import deque
from datetime import datetime, timedelta
from math import ceil
from threading import Lock
from time import monotonic
from typing import Literal

from fastapi import APIRouter, Query, Request
from fastapi.responses import JSONResponse

from pydantic import AliasChoices, Field, SecretStr, StrictBool

from ..contracts import Actor, ErrorCode, InvalidRequest, InvalidTransition, NotFound, utcnow
from ..runtime.models.base import ModelError
from ..tasks.scheduler import HEARTBEAT_FILE
from .dialogue import _Input
from .errors import body


class _ModelProbeLimit:
    """One sliding window for model list and checks in this API app."""

    limit = 6
    window_seconds = 60

    def __init__(self):
        self._lock = Lock()
        self._expirations: deque[tuple[float, tuple[str, str]]] = deque()
        self._actors: dict[tuple[str, str], deque[float]] = {}

    def retry_after(self, actor: Actor) -> int | None:
        """Consume one slot on success, or return the wait in seconds without charging."""
        key = (actor.scope_id, actor.actor_id)
        with self._lock:
            now = monotonic()
            while self._expirations and self._expirations[0][0] <= now:
                _, expired = self._expirations.popleft()
                uses = self._actors[expired]
                uses.popleft()
                if not uses:
                    del self._actors[expired]
            uses = self._actors.setdefault(key, deque())
            if len(uses) >= self.limit:
                return ceil(uses[0] - now)
            expires = now + self.window_seconds
            uses.append(expires)
            self._expirations.append((expires, key))
            return None


class ModelIn(_Input):
    base_url: str = Field(min_length=1, max_length=512)
    model: str = Field(min_length=1, max_length=200)
    api_key: SecretStr | None = None


class ModelProfileIn(ModelIn):
    name: str = Field(min_length=1, max_length=80)
    api_key: SecretStr


class EditModelProfileIn(_Input):
    name: str | None = Field(default=None, min_length=1, max_length=80)
    base_url: str | None = Field(default=None, min_length=1, max_length=512)
    model: str | None = Field(default=None, min_length=1, max_length=200)
    api_key: SecretStr | None = None


class ModelListIn(_Input):
    base_url: str = Field(min_length=1, max_length=512)
    api_key: SecretStr | None = None
    profile_id: str | None = Field(default=None, min_length=1, max_length=100)


class EvaluationModelIn(_Input):
    profile_id: str = Field(min_length=1, max_length=100)
    revision: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    effort: Literal["low", "medium", "high"] = "low"
    payload: dict | None = None


class BotIn(_Input):
    name: str = Field(default="", max_length=80)
    app_id: str = Field(min_length=1, max_length=100)
    app_secret: SecretStr = Field(min_length=8, max_length=256)
    recipient: str | None = Field(default=None, min_length=1, max_length=256,
                                  validation_alias=AliasChoices("recipient", "open_id"))
    upgrade_deployment: StrictBool = False


class BotCode(_Input):
    code: str = Field(pattern=r"^[0-9]{6}$")


class BotInbound(_Input):
    enabled: StrictBool


def _scheduler_feishu(root):
    try:
        heartbeat = json.loads((root / HEARTBEAT_FILE).read_text(encoding="utf-8"))
        at = datetime.fromisoformat(heartbeat["at"])
        age = utcnow() - at
        status = heartbeat["feishu"]
        if not isinstance(status, dict) or not timedelta(seconds=-5) <= age <= timedelta(seconds=60):
            return {}, None
        return status, heartbeat.get("error") is None
    except (OSError, ValueError, KeyError, TypeError):
        return {}, None


def routes(system):
    router = APIRouter()
    models = system.personal_models
    model_probes = _ModelProbeLimit()

    def require_models():
        if models is None:
            raise InvalidTransition("当前部署未启用个人模型配置。")
        return models

    @router.get("/me/session")
    async def session(request: Request):
        actor = request.state.actor
        return {"account_id": actor.account_id, "login_method": request.state.login_method}

    @router.get("/me/model")
    async def model(request: Request):
        if not models:
            return {"enabled": False, "configured": False}
        return {"enabled": True} | models.view(await models.get(request.state.actor))

    @router.put("/me/model")
    async def save(payload: ModelIn, request: Request):
        value = payload.api_key.get_secret_value() if payload.api_key is not None else None
        return {"enabled": True} | await require_models().save(
            request.state.actor, payload.base_url, payload.model, value)

    @router.delete("/me/model")
    async def clear(request: Request):
        return {"enabled": True} | await require_models().clear(request.state.actor)

    def limit_model_probe(request: Request) -> JSONResponse | None:
        wait = model_probes.retry_after(request.state.actor)
        if wait is None:
            return None
        return JSONResponse(
            body(request, ErrorCode.LIMITS_EXCEEDED, f"模型探测过于频繁，请在 {wait} 秒后重试。", retryable=True),
            status_code=429, headers={"Retry-After": str(wait)},
        )

    async def check_model(request: Request, profile_id: str | None = None):
        service = require_models()
        if limited := limit_model_probe(request):
            return limited
        try:
            await service.check(request.state.actor, profile_id)
        except ModelError as exc:
            raise InvalidTransition(exc.message) from None
        return {"ok": True}

    @router.post("/me/model/check")
    async def check(request: Request):
        return await check_model(request)

    @router.post("/me/model/list")
    async def list_models(payload: ModelListIn, request: Request):
        service = require_models()
        if limited := limit_model_probe(request):
            return limited
        secret = payload.api_key.get_secret_value() if payload.api_key is not None else None
        return {"items": await service.list_models(
            request.state.actor, payload.base_url, secret, payload.profile_id)}

    @router.post("/me/model/evaluation")
    async def evaluation_model(payload: EvaluationModelIn, request: Request):
        if (not getattr(request.state, "native_evaluation", False) or not request.client
                or request.client.host != "127.0.0.1"
                or any(h in request.headers for h in ("origin", "cookie", "sec-fetch-site"))):
            return JSONResponse({"message": "仅限本机评测。"}, status_code=403)
        try:
            return await require_models().evaluation(request.state.actor, **payload.model_dump())
        except ModelError as exc:
            return JSONResponse({"message": "评测模型请求失败。"}, status_code=exc.status_code or 502)

    @router.get("/me/model/profiles")
    async def model_profiles(request: Request):
        if models is None:
            return {"enabled": False, "active_id": None, "selection_required": False, "items": []}
        return await models.profiles(request.state.actor)

    @router.post("/me/model/profiles")
    async def add_model_profile(payload: ModelProfileIn, request: Request):
        return await require_models().add(request.state.actor, payload.name, payload.base_url, payload.model,
                                          payload.api_key.get_secret_value())

    @router.patch("/me/model/profiles/{profile_id}")
    async def edit_model_profile(profile_id: str, payload: EditModelProfileIn, request: Request):
        secret = payload.api_key.get_secret_value() if payload.api_key is not None else None
        return await require_models().edit(request.state.actor, profile_id, name=payload.name,
                                           base_url=payload.base_url, model=payload.model, api_key=secret)

    @router.delete("/me/model/profiles/{profile_id}")
    async def delete_model_profile(profile_id: str, request: Request):
        return await require_models().delete(request.state.actor, profile_id)

    @router.post("/me/model/profiles/{profile_id}/activate")
    async def activate_model_profile(profile_id: str, request: Request):
        return await require_models().activate(request.state.actor, profile_id)

    @router.post("/me/model/profiles/{profile_id}/check")
    async def check_model_profile(profile_id: str, request: Request):
        return await check_model(request, profile_id)

    @router.get("/me/feishu")
    async def feishu(request: Request):
        actor = request.state.actor
        dispatcher = system.dispatcher
        bindings = dispatcher.actor_bindings or {}
        personal = bindings.get(actor.scope_id, {}).get(actor.actor_id)
        allowed = dispatcher.personal_route_active(actor.scope_id, actor.actor_id)
        config = system.config
        scheduler, scheduler_healthy = _scheduler_feishu(config.artifact_root)
        app_id = scheduler.get("bot_app_id") or os.getenv(config.feishu_app_id_env, "")
        auto_dispatch = scheduler.get("auto_dispatch")
        has_credentials = scheduler.get("credentials_available")
        authenticated = scheduler.get("credentials_verified")
        return {"bound": bool(personal), "route_allowed": allowed,
                "auto_dispatch": auto_dispatch if isinstance(auto_dispatch, bool) else None,
                "auto_dispatch_policy": config.feishu_auto_dispatch,
                "app_credentials_available": has_credentials if isinstance(has_credentials, bool) else None,
                "scheduler_healthy": scheduler_healthy,
                "app_credentials_verified": authenticated if isinstance(authenticated, bool) else None,
                "bot_app_id": app_id if isinstance(app_id, str) and re.fullmatch(r"cli_[a-zA-Z0-9]+", app_id) else None,
                "binding_account": {"scope": actor.scope_id, "actor": actor.actor_id},
                "binding_method": "verified_deployment_policy",
                "local_personal_entry": os.getenv("DARAOS_ENABLE_MANAGED_PERSONAL") == "1"}

    @router.get("/me/feishu/deliveries")
    async def feishu_deliveries(request: Request, limit: int = Query(default=50, ge=1, le=100)):
        actor = request.state.actor
        rows = await system.delivery.inbox_view(actor.scope_id, delivery_history=True)
        items = []
        for row in sorted(rows, key=lambda entry: (entry["delivery_event_at"], entry["id"]), reverse=True):
            try:
                await system.dialogue.inbox_owner(actor, row["id"], row=row)
            except (NotFound, PermissionError):
                continue
            items.append({"id": row["id"], "topic": row["topic"], "created_at": row["created_at"],
                          "updated_at": row["delivery_event_at"], "status": row["delivery"]["status"]})
            if len(items) == limit:
                break
        if system.web_watches is not None:
            from ..tasks.web_watch import change_projection
            for change in await system.web_watches.history(actor, limit=limit):
                if change["delivery_status"] == "skipped":
                    continue
                view = change_projection(change)
                updated = change.get("delivery_updated_at") or change["created_at"]
                items.append({"id": change["id"], "topic": view["topic"], "created_at": view["created_at"],
                              "updated_at": updated.isoformat(), "status": view["delivery"]["status"]})
        if system.scheduled_tasks is not None:
            for run in await system.scheduled_tasks.delivery_history(actor, limit):
                created = run["notice_at"] or run["created_at"]
                updated = run["delivery_updated_at"] or run["created_at"]
                items.append({"id": run["id"], "topic": run["name"], "created_at": created.isoformat(),
                              "updated_at": updated.isoformat(), "status": run["feishu_status"]})
        items.sort(key=lambda row: (row["updated_at"], row["id"]), reverse=True)
        return {"items": items[:limit]}

    def bot_manager():
        if not getattr(system, "feishu_bots", None):
            raise InvalidTransition("服务尚未启用账号机器人管理。")
        return system.feishu_bots

    async def bot_view(actor):
        registry = bot_manager()
        heartbeat, healthy = _scheduler_feishu(system.config.artifact_root)
        result = await registry.view(actor, heartbeat, healthy)
        delivery = heartbeat.get("auto_dispatch") if healthy else None
        if healthy is False or system.config.feishu_auto_dispatch is False:
            delivery = False
        if not result["selected_id"] or not await system.dispatcher.selected_route_active(actor):
            delivery = False
        reason = None
        if not registry.manages(actor):
            reason = "此账号尚未开通机器人管理。可将个人信息中的账号标识发给管理员申请开通。"
        elif not result["enabled"]:
            reason = "服务尚未配置机器人的凭据存储，请联系管理员。"
        runner = getattr(getattr(system, "scheduler", None), "scheduled_tasks", None)
        scheduled = "not_enabled"
        scheduled_reason = None
        if runner is not None and result["enabled"] and runner.personal_feishu_enabled(actor):
            if not await runner.personal_feishu_key(actor):
                scheduled = "needs_verified_bot"
                if result["selected_id"]:
                    scheduled_reason = "当前账号或所选机器人受投递策略限制，请核对账号授权后再试。"
            elif await runner.unavailable_reason(actor):
                scheduled = "paused"
            elif healthy and heartbeat.get("personal_schedules") is True:
                scheduled = "ready"
            else:
                scheduled = "waiting_scheduler"
        inbound = getattr(getattr(system, "dialogue", None), "feishu_inbound", None)
        return result | {"delivery_available": delivery, "unavailable_reason": reason,
                         "scheduled_delivery_status": scheduled, "scheduled_delivery_unavailable_reason": scheduled_reason,
                         "private_chat_available": inbound is not None,
                         "private_chat_status": await inbound.status(actor) if inbound is not None else "not_enabled",
                         "local_personal_entry": not registry.manages(actor) and
                         os.getenv("DARAOS_ENABLE_MANAGED_PERSONAL") == "1"}

    @router.get("/me/feishu/bots")
    async def bots(request: Request):
        return await bot_view(request.state.actor)

    @router.post("/me/feishu/bots")
    async def add_bot(payload: BotIn, request: Request):
        actor = request.state.actor
        await bot_manager().add(actor, payload.name, payload.app_id, payload.app_secret.get_secret_value(),
                                payload.recipient, upgrade_deployment=payload.upgrade_deployment)
        return await bot_view(actor)

    @router.post("/me/feishu/bots/{bot_id}/verify")
    async def verify_bot(bot_id: str, payload: BotCode, request: Request):
        actor = request.state.actor
        await bot_manager().verify(actor, bot_id, payload.code)
        return await bot_view(actor)

    @router.post("/me/feishu/bots/{bot_id}/inbound")
    async def update_bot_inbound(bot_id: str, payload: BotInbound, request: Request):
        if getattr(getattr(system, "dialogue", None), "feishu_inbound", None) is None:
            raise InvalidTransition("此运行实例尚未启用飞书私聊问答。")
        actor = request.state.actor
        await bot_manager().set_inbound(actor, bot_id, payload.enabled)
        return await bot_view(actor)

    @router.post("/me/feishu/bots/{bot_id}/{action}")
    async def bot_action(bot_id: str, action: Literal["select", "check", "resend", "disconnect"], request: Request):
        actor = request.state.actor
        registry = bot_manager()
        if action == "resend":
            await registry.resend(actor, bot_id)
        elif action == "disconnect":
            await registry.disconnect(actor, bot_id)
        else:
            heartbeat, healthy = _scheduler_feishu(system.config.artifact_root)
            await registry.check(actor, bot_id, select=action == "select",
                                 deployment_online=heartbeat.get("credentials_verified") if healthy else None)
        return await bot_view(actor)

    @router.delete("/me/feishu/bots/{bot_id}")
    async def delete_bot(bot_id: str, request: Request):
        actor = request.state.actor
        await bot_manager().delete(actor, bot_id)
        return await bot_view(actor)

    return router
