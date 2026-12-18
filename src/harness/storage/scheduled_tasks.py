"""Account-owned schedules, completion history, and a fenced delivery outbox."""
from datetime import datetime, time, timedelta, timezone
from hashlib import sha256
import re
from typing import Literal
from uuid import NAMESPACE_URL, uuid4, uuid5
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

from ..contracts import Actor, IdempotencyConflict, InvalidRequest, InvalidTransition, NotFound, canonical_json, new_id, utcnow
from ..personal.public_search import query_terms
from ..personal.recommendations import advice_allowed, personal_scope, valid_city
from ..personal.web_page import normalize_public_url
from ..personal.web_search import web_query

LEASE = timedelta(minutes=3)
MINIMUM_LEASE = datetime(1970, 1, 1, tzinfo=timezone.utc)
MAX_RULES = 32
SUMMARY_LIMIT = 1800
SEEN_LIMIT = 256
VISIBLE = {"changed", "recommended", "searched"}
TaskKind = Literal["web_change", "paper_search", "web_search", "local_workspace"]

_HM = r"^(?:[01][0-9]|2[0-3]):[0-5][0-9]$"
_RULE_PUBLIC = ("id", "status", "created_at", "next_run_at", "last_run_at", "last_status")
_RUN_PUBLIC = ("id", "task_id", "status", "created_at", "scheduled_at", "summary", "sources")
_LEGACY_BRIEFING_ADVICE = re.compile(r"^(\[1\] .+?)\n\n建议：[^\n]+\n依据：[^\n]+$", re.S)


class _Input(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class Schedule(_Input):
    kind: Literal["once", "interval", "daily", "weekly"]
    timezone: str = Field(min_length=1, max_length=80)
    at: AwareDatetime | None = None
    interval_minutes: int | None = Field(default=None, strict=True, ge=15, le=10080)
    local_time: str | None = Field(default=None, pattern=_HM)
    weekday: int | None = Field(default=None, strict=True, ge=1, le=7)

    @model_validator(mode="after")
    def check(self):
        try:
            if not re.fullmatch(r"[A-Za-z0-9_+\-/]+", self.timezone):
                raise ValueError
            ZoneInfo(self.timezone)
        except (ValueError, ZoneInfoNotFoundError):
            raise ValueError("请选择有效的 IANA 时区。") from None
        expected = {"once": {"at"}, "interval": {"interval_minutes"}, "daily": {"local_time"},
                    "weekly": {"local_time", "weekday"}}[self.kind]
        if {x for x in ("at", "interval_minutes", "local_time", "weekday") if getattr(self, x) is not None} != expected:
            raise ValueError("重复类型与选择的时间参数不匹配。")
        return self


class Delivery(_Input):
    web: bool = Field(default=True, strict=True)
    feishu: bool = Field(default=False, strict=True)
    send_local_time: str | None = Field(default=None, pattern=_HM)

    @model_validator(mode="after")
    def check(self):
        if not (self.web or self.feishu):
            raise ValueError("请至少选择一种结果投递方式。")
        return self


class WorkspacePlan(_Input):
    conversation_id: str = Field(min_length=1, max_length=100)
    binding_id: str = Field(pattern=r"^workspace_[a-f0-9]{32}$")
    binding_generation: int = Field(gt=0, strict=True)
    device_generation: int = Field(gt=0, strict=True)
    version: str = Field(pattern=r"^[a-f0-9]{64}$")
    sha256: str = Field(pattern=r"^[a-f0-9]{64}$")


class DailyWeather(_Input):
    city: str = Field(min_length=2, max_length=40)
    activities: bool = Field(default=False, strict=True)
    quiet_start: str | None = Field(default=None, pattern=_HM)
    quiet_end: str | None = Field(default=None, pattern=_HM)

    @model_validator(mode="after")
    def check(self):
        if not valid_city(self.city):
            raise ValueError("请只填写公开查询的城市名称。")
        if bool(self.quiet_start) != bool(self.quiet_end) or (self.quiet_start and self.quiet_start == self.quiet_end):
            raise ValueError("请填写完整且不相同的静默起止时间。")
        return self

    def quiet(self, clock):
        start, end = self.quiet_start, self.quiet_end
        if not start:
            return False
        return start <= clock < end if start < end else clock >= start or clock < end

    def timely(self, scheduled, now, zone):
        local = now.astimezone(ZoneInfo(zone))
        return (timedelta(0) <= now - scheduled < timedelta(hours=2)
                and local.date() == scheduled.astimezone(ZoneInfo(zone)).date()
                and not self.quiet(local.strftime("%H:%M")))


class Source(_Input):
    weather: DailyWeather | None = None
    briefing: bool = Field(default=False, strict=True)
    url: str | None = Field(default=None, min_length=1, max_length=2048)
    query: str | None = Field(default=None, min_length=1, max_length=180)
    lookback_days: int | None = Field(default=None, strict=True, ge=1, le=90)
    workspace: WorkspacePlan | None = None


class TaskSpec(_Input):
    name: str = Field(min_length=1, max_length=120)
    instruction: str = Field(min_length=1, max_length=1500)
    kind: TaskKind
    source: Source
    schedule: Schedule
    delivery: Delivery = Field(default_factory=Delivery)
    model_profile_id: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_-]{1,96}$")
    use_preferences: bool = Field(default=False, strict=True)

    @model_validator(mode="after")
    def check(self):
        if self.source.briefing and (self.kind != "web_search" or self.source.weather or self.delivery.send_local_time):
            raise ValueError("每期核实建议只适用于单独投递的普通网页搜索。")
        if weather := self.source.weather:
            if self.kind != "web_search" or self.schedule.kind != "daily":
                raise ValueError("天气简报只支持每日定时搜索。")
            if self.use_preferences and not weather.activities:
                raise ValueError("发送纯天气时请关闭个人偏好。")
            if weather.quiet(self.schedule.local_time):
                raise ValueError("请把每日天气安排在静默时段以外。")
            self.source.query = weather.city + "天气"
        if not self.name.isprintable():
            raise ValueError("请填写有效的任务名称。")
        if (self.kind == "local_workspace") != (self.source.workspace is not None):
            raise ValueError("需为本机计划确认原项目和文件版本。")
        if self.kind == "local_workspace":
            if (self.source.url or self.source.query or self.source.lookback_days or self.delivery.feishu
                    or self.delivery.send_local_time or self.model_profile_id or self.use_preferences):
                raise ValueError("本机待续接计划只接原会话与已确认的本机输入。")
            if self.schedule.kind != "once":
                raise ValueError("依赖本机文件版本的计划只运行一次。")
        elif self.kind == "web_change":
            if self.source.url is None or self.source.query is not None or self.source.lookback_days is not None:
                raise ValueError("网页变化任务需要一个公开 HTTPS 地址。")
            self.source.url = normalize_public_url(self.source.url)
        elif self.kind == "paper_search":
            if self.source.query is None or self.source.url is not None:
                raise ValueError("论文定时任务需要明确的搜索主题。")
            query_terms(self.source.query)
            self.source.lookback_days = self.source.lookback_days or 7
        else:
            if self.source.query is None or self.source.url is not None or self.source.lookback_days is not None:
                raise ValueError("定时网页搜索只需一个公开搜索主题。")
            self.source.query = web_query(self.source.query)
        if self.delivery.send_local_time and self.schedule.kind != "interval":
            raise ValueError("请仅在按间隔检查时设置独立的每日汇总时间。")
        return self

    def timely(self, scheduled, now):
        if self.source.weather:
            return self.source.weather.timely(scheduled, now, self.schedule.timezone)
        if not self.source.briefing:
            return True
        zone = ZoneInfo(self.schedule.timezone)
        minutes = min(120, self.schedule.interval_minutes or 120)
        return (timedelta(0) <= now - scheduled < timedelta(minutes=minutes)
                and scheduled.astimezone(zone).date() == now.astimezone(zone).date())

    def permits_advice(self):
        return advice_allowed(self.instruction) and advice_allowed(self.source.query or "")

    def permits_personalization(self):
        return self.use_preferences and personal_scope(self.instruction) and personal_scope(self.source.query or "")

    def advice_revision(self, updated_at):
        return sha256(canonical_json([self.record(), updated_at.isoformat()]).encode()).hexdigest()

    def record(self):
        data = self.model_dump(mode="json")
        if not self.source.briefing:
            data["source"].pop("briefing")
        if not self.source.weather:
            data["source"].pop("weather")
        if self.kind != "local_workspace":
            data["source"].pop("workspace")
        return data


class PreviewIn(_Input):
    instruction: str = Field(min_length=1, max_length=1500)
    schedule: Schedule | None = None
    delivery: Delivery = Field(default_factory=Delivery)
    model_profile_id: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_-]{1,96}$")
    use_preferences: bool = Field(default=False, strict=True)


class EditIn(_Input):
    name: str | None = Field(default=None, min_length=1, max_length=120)
    instruction: str | None = Field(default=None, min_length=1, max_length=1500)
    kind: TaskKind | None = None
    source: Source | None = None
    schedule: Schedule | None = None
    delivery: Delivery | None = None
    model_profile_id: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_-]{1,96}$")
    use_preferences: bool | None = Field(default=None, strict=True)
    paused: bool | None = Field(default=None, strict=True)

    @model_validator(mode="after")
    def check(self):
        if not self.model_fields_set or any(getattr(self, k) is None for k in self.model_fields_set - {"model_profile_id"}):
            raise ValueError("请提供要修改的任务设置。")
        return self


def _wall_after(now, timezone_name, local_time, *, weekday=None):
    zone = ZoneInfo(timezone_name)
    day = now.astimezone(zone).date()
    clock = time.fromisoformat(local_time)
    # During daylight saving transitions, choose the first occurrence of a
    # repeated clock reading and skip a time that does not exist that day.
    for offset in range(15):
        date = day + timedelta(days=offset)
        if weekday is not None and date.isoweekday() != weekday:
            continue
        local = datetime.combine(date, clock, tzinfo=zone)
        stamp = local.astimezone(timezone.utc)
        if stamp > now and stamp.astimezone(zone).replace(tzinfo=None) == local.replace(tzinfo=None):
            return stamp
    raise InvalidRequest("暂时无法计算该时区的下次运行时间。")


def first_due(schedule, now):
    if schedule.kind == "once":
        current = schedule.at.astimezone(timezone.utc)
        if current <= now:
            raise InvalidRequest("单次任务请选择未来的运行时间。")
        return current
    if schedule.kind == "interval":
        return now
    return _wall_after(now, schedule.timezone, schedule.local_time, weekday=schedule.weekday)


def next_due(schedule, now, previous):
    if schedule.kind == "once":
        return None
    if schedule.kind == "interval":
        interval = timedelta(minutes=schedule.interval_minutes)
        return previous + (max(0, (now - previous) // interval) + 1) * interval
    return _wall_after(now, schedule.timezone, schedule.local_time, weekday=schedule.weekday)


def _owner(actor):
    return {"scope_id": actor.scope_id, "actor_id": actor.actor_id}


def local_plan_id(actor, key):
    return "scheduled_" + uuid5(
        NAMESPACE_URL, canonical_json(["daraos:folder-plan", actor.scope_id, actor.actor_id, key]),
    ).hex


def _rule_view(row):
    result = {**row["spec"], **{key: row[key] for key in _RULE_PUBLIC}}
    if row.get("feishu_authorization") is not None:
        result["feishu_confirmation"] = row["feishu_authorization"].get("confirmation")
    return result


def _personal_feishu_authorization(route_key, now):
    return {"route_key": route_key, "after": now.isoformat(), "confirmation": uuid4().hex}


def _feishu_start(schedule, now):
    if schedule.kind == "interval":
        return next_due(schedule, now, now)
    return first_due(schedule, now)


def _new_run_id(rule, ordinal):
    return "scheduledrun_" + uuid5(NAMESPACE_URL, f"daraos:scheduled:{rule['id']}:{ordinal}").hex


def _legacy_briefing_facts(row):
    # Ordinary searches use the ordinal ID. Weather uses a time slot too,
    # but its native forecast format has no numbered-quotation body.
    if (row.get("kind") == "web_search" and row.get("status") == "searched" and row.get("ordinal") is not None
            and row["id"] != _new_run_id({"id": row["task_id"]}, row["ordinal"])
            and (match := _LEGACY_BRIEFING_ADVICE.fullmatch(row["summary"]))):
        return match[1]
    return None


def scheduled_advice(row):
    sources = row.get("sources") or []
    return sources[0].get("_advice") if sources else None


def _source_merge(first, second):
    sources = {s.get("id") or s["url"]: s for s in first}
    for item in second:
        sources.setdefault(item.get("id") or item["url"], item)
    return list(sources.values())[:12]


def paper_choice(row):
    return next((source["_paper"] for source in (row.get("notice_sources") or row.get("sources") or ())
                 if "_paper" in source), None)


def personal_paper_choice(row):
    choice = paper_choice(row)
    return choice if choice and choice.get("digest") else None


def paper_route_envelope(profile):
    envelope = profile.get("feishu_envelope")
    return sha256(envelope).hexdigest() if envelope else None


def _paper_ids(row):
    return [source["id"] for source in (row.get("notice_sources") or row["sources"]) if "id" in source]


def _public_sources(sources):
    return [{key: value for key, value in source.items() if key != "_paper"} for source in sources
            if source.keys() != {"_paper"}]


class ScheduledTasks:
    def __init__(self, dialogue_store, *, clock=utcnow, workspace_waits=None):
        self.store, self.clock = dialogue_store, clock
        self.workspace_waits = workspace_waits
        self.local_account_gate = None
        self.weather_preferences = None
        self.context_preferences = None
        self.paper_preferences = None
        self.paper_publication_paused = None

    async def paper_authorized(self, actor, row, *, spec=None):
        choice = personal_paper_choice(row)
        if choice is None:
            return True
        profile = await self.store.profile(actor)
        if not profile["use_memory"] or choice.get("memory_epoch") != profile.get("memory_epoch"):
            return False
        if spec is None:
            async with self.store.transaction() as tx:
                rule = await tx.get("scheduled_rules", row["task_id"])
                if not rule or rule["deleted_at"] or any(rule[k] != v for k, v in _owner(actor).items()):
                    return False
                spec = TaskSpec.model_validate(rule["spec"])
        if spec.kind != "paper_search" or not spec.permits_personalization() or self.paper_preferences is None:
            return False
        live = await self.paper_preferences(actor, spec)
        return live.digest == choice["digest"]

    async def _paper_allowed(self, tx, actor, row, rule, now, *, feishu=False, profile=None):
        choice = personal_paper_choice(row)
        if choice is None:
            return True
        spec = TaskSpec.model_validate(rule["spec"])
        if (spec.kind != "paper_search" or not spec.permits_personalization()
                or any(rule[key] != value for key, value in _owner(actor).items())):
            return False
        if profile is None:
            profile = await tx.profile(actor, {}, lock=True)
        if feishu and (not choice.get("route_key") or choice.get("route_envelope") != paper_route_envelope(profile)):
            return False
        revisions = choice.get("revisions")
        return (isinstance(revisions, list) and bool(revisions) and profile["use_memory"]
                and choice.get("memory_epoch") == profile["memory_epoch"]
                and await tx.paper_revisions_current(actor, revisions, now))

    async def paper_seen(self, claim, digest, memory_epoch):
        # A prepared notice reserves its candidates until it is published or
        # suppressed, but only a completed publication advances durable seen.
        seen = set(claim["seen"])
        async with self.store.transaction() as tx:
            owner = await tx.get("scheduled_rules", claim["id"])
            if owner:
                seen.update(owner["seen"])
            ready = await tx.rows("scheduled_runs", {"task_id": claim["id"], "ready": True})
            pending_web = await tx.rows("scheduled_runs", {"task_id": claim["id"],
                                                           "web_notice": True, "web_status": "scheduled"})
        for row in {row["id"]: row for row in (*ready, *pending_web)}.values():
            choice = paper_choice(row)
            if choice and row["notice_id"] == row["id"]:
                personal = personal_paper_choice(row)
                if personal is None or (personal["digest"] == digest and personal.get("memory_epoch") == memory_epoch):
                    seen.update(_paper_ids(row))
        return seen

    async def _mark_papers_seen(self, tx, owner, row, *, ids=None):
        delivered = _paper_ids(row) if ids is None else ids
        seen = list(dict.fromkeys([*owner["seen"], *delivered]))[-SEEN_LIMIT:]
        await tx.update("scheduled_rules", owner["id"], {"seen": seen})

    async def publish_papers(self, now, *, actor=None):
        where = {"kind": "paper_search", "web_notice": True, "web_status": "scheduled"}
        if actor is not None:
            where.update(_owner(actor))
        async with self.store.transaction() as tx:
            rows = await tx.rows("scheduled_runs", where, lt={"notice_at": now + timedelta(microseconds=1)},
                                 order="notice_at")
        for prepared in rows:
            owner_actor = Actor(scope_id=prepared["scope_id"], actor_id=prepared["actor_id"])
            if (paper_choice(prepared) and self.paper_publication_paused
                    and await self.paper_publication_paused(owner_actor)):
                continue
            allowed = await self.paper_authorized(owner_actor, prepared)
            async with self.store.transaction() as tx:
                owner = await tx.get("scheduled_rules", prepared["task_id"], lock=True)
                if not owner or owner["status"] not in {"enabled", "completed"}:
                    continue
                row = await tx.get("scheduled_runs", prepared["id"], lock=True)
                if (not row or not row["web_notice"] or row["web_status"] != "scheduled"
                        or row["notice_sources"] != prepared["notice_sources"] or row["notice_summary"] != prepared["notice_summary"]):
                    continue
                if allowed and await self._paper_allowed(tx, owner_actor, row, owner, now):
                    await tx.update("scheduled_runs", row["id"], {"web_status": "recorded"})
                    if paper_choice(row):
                        await self._mark_papers_seen(tx, owner, row)
                else:
                    await tx.update("scheduled_runs", row["id"], {"web_notice": False, "web_status": "suppressed"})

    def workspace_enabled(self, actor):
        return self.workspace_waits is not None and self.workspace_waits.enabled(actor)

    async def _workspace_authorization(self, tx, actor, spec):
        if not self.workspace_enabled(actor):
            raise NotFound("本机计划未开启。")
        pin = spec.source.workspace
        conversation = await tx.owned("conversations", pin.conversation_id, actor, lock=True)
        device, binding = await self.workspace_waits._authorization(tx, actor, conversation, pin.binding_id, lock=True)
        if (device["generation"], binding["generation"]) != (pin.device_generation, pin.binding_generation):
            raise InvalidTransition("原目录授权已变化，请重新确认后另存计划。")
        return conversation, device, binding

    async def list(self, actor):
        async with self.store.transaction() as tx:
            rows = await tx.rows("scheduled_rules", {**_owner(actor), "deleted_at": None},
                                 order="created_at", descending=True, limit=MAX_RULES)
            return [await self._visible_rule(tx, row) for row in rows]

    async def get(self, actor, task_id):
        async with self.store.transaction() as tx:
            return await self._visible_rule(tx, await tx.owned("scheduled_rules", task_id, actor))

    async def _visible_rule(self, tx, row):
        view = _rule_view(row)
        if row["spec"]["kind"] == "local_workspace" and row["last_status"] == "waiting_local":
            runs = await tx.rows("scheduled_runs", {"task_id": row["id"]}, order="ordinal", descending=True, limit=1)
            if runs:
                view["last_status"] = (await self._run_view(tx, runs[0]))["status"]
        return view

    async def local_receipt(self, actor, key):
        async with self.store.transaction() as tx:
            row = await tx.owned("scheduled_rules", local_plan_id(actor, key), actor)
            if row["spec"]["kind"] != "local_workspace":
                raise NotFound("没有本机计划回执。")
            return await self._visible_rule(tx, row)

    async def create(self, actor, spec, now, *, baseline=None, key=None, feishu_route_key=None):
        if key and (spec.source.weather or spec.source.briefing):
            identity = "scheduled_" + uuid5(NAMESPACE_URL, canonical_json(
                ["daraos:weather" if spec.source.weather else "daraos:briefing", actor.scope_id, actor.actor_id, key])).hex
        else:
            identity = local_plan_id(actor, key) if key is not None else new_id("scheduled")
        values = {"id": identity, **_owner(actor), "spec": spec.record(),
                  "status": "enabled", "created_at": now, "updated_at": now, "deleted_at": None,
                  "last_run_at": None, "last_status": None, "lease_until": MINIMUM_LEASE,
                  "claim_token": None, "ordinal": 0, "digest": None, "sample": None, "seen": []} | (baseline or {})
        if feishu_route_key:
            values["feishu_authorization"] = _personal_feishu_authorization(feishu_route_key, now)
        async with self.store.transaction() as tx:
            await tx.lock_scope(actor.scope_id)
            if spec.kind == "local_workspace":
                await self._workspace_authorization(tx, actor, spec)
            if key or spec.kind == "local_workspace":
                existing = await tx.get("scheduled_rules", identity)
                if existing is not None:
                    if (existing["spec"] != values["spec"] or existing["deleted_at"] is not None
                            or (existing["scope_id"], existing["actor_id"]) != (actor.scope_id, actor.actor_id)):
                        raise IdempotencyConflict("原操作已用于另一份计划或计划已删除。")
                    return _rule_view(existing)
            if len(await tx.rows("scheduled_rules", {**_owner(actor), "deleted_at": None}, limit=MAX_RULES)) >= MAX_RULES:
                raise InvalidRequest("每个账号最多保留 32 个定时任务。")
            due = _feishu_start(spec.schedule, now) if feishu_route_key else first_due(spec.schedule, now)
            return _rule_view(await tx.insert("scheduled_rules", values | {"next_run_at": due}))

    async def edit(self, actor, task_id, spec, paused, now, *, expected, baseline=None,
                   personal_feishu=False, confirm_feishu=False, feishu_route_key=None):
        async with self.store.transaction() as tx:
            if spec.kind == "local_workspace" or expected["kind"] == "local_workspace":
                await tx.lock_scope(actor.scope_id)
            current = await tx.owned("scheduled_rules", task_id, actor, lock=True)
            if await self._visible_rule(tx, current) != expected:
                raise InvalidTransition("定时任务已更新，请重新读取后再修改。")
            old = TaskSpec.model_validate(current["spec"])
            if "local_workspace" in {old.kind, spec.kind}:
                if old.kind != spec.kind or spec.source != old.source:
                    raise InvalidTransition("请新建计划以确认不同的本机文件或授权。")
                if current["status"] == "completed":
                    if old == spec:
                        return expected
                    raise InvalidTransition("本机计划已经触发。请重新确认当前文件版本并另存计划。")
                if paused is not True:
                    await self._workspace_authorization(tx, actor, spec)
            state = current["status"]
            changed_schedule = spec.schedule != old.schedule
            changed_source = (spec.kind, spec.source) != (old.kind, old.source)
            changed_definition = spec != old
            next_run = current["next_run_at"]
            if changed_schedule:
                next_run = first_due(spec.schedule, now)
            next_state = state
            if state == "completed" and not changed_schedule and paused is not None:
                return _rule_view(current)
            if paused is True:
                next_state, next_run = "paused", None
            elif paused is False and state == "paused":
                next_state = "enabled"
                next_run = first_due(spec.schedule, now)
            elif state == "completed" and changed_schedule:
                next_state = "enabled"
            elif state == "paused":
                next_run = None
            old_authorization = current.get("feishu_authorization")
            authorization = old_authorization
            if not spec.delivery.feishu:
                authorization = None
            elif paused is True and changed_definition and (personal_feishu or old_authorization is not None):
                authorization = {}
            elif (personal_feishu or old_authorization is not None) and paused is not True:
                resuming = paused is False and state == "paused"
                same_route = (old_authorization or {}).get("route_key") == feishu_route_key
                if feishu_route_key and (confirm_feishu or (resuming and same_route)):
                    authorization = _personal_feishu_authorization(feishu_route_key, now)
                    if next_state == "enabled":
                        next_run = _feishu_start(spec.schedule, now)
                elif changed_definition:
                    authorization = {}
                if resuming and next_state == "enabled":
                    next_run = _feishu_start(spec.schedule, now)
            if not changed_definition and next_state == state and authorization == old_authorization:
                return _rule_view(current)
            changes = {"spec": spec.record(), "updated_at": now, "status": next_state,
                       "next_run_at": next_run, "claim_token": None, "lease_until": MINIMUM_LEASE}
            if changed_source:
                changes.update(digest=None, sample=None, seen=[])
            elif state == "paused" and next_state == "enabled" and spec.kind == "web_change":
                changes.update(digest=None, sample=None)
            changes.update(baseline or {})
            if authorization != old_authorization:
                changes["feishu_authorization"] = authorization
            if changed_definition or next_state == "paused" or authorization != old_authorization:
                await self._suppress_future(tx, task_id, now)
            return _rule_view(await tx.update("scheduled_rules", task_id, changes))

    async def delete(self, actor, task_id, now):
        async with self.store.transaction() as tx:
            hint = await tx.owned("scheduled_rules", task_id, actor)
            if hint["spec"]["kind"] == "local_workspace":
                await tx.lock_scope(actor.scope_id)
            await tx.owned("scheduled_rules", task_id, actor, lock=True)
            await self._suppress_future(tx, task_id, now)
            await tx.update("scheduled_rules", task_id, {"deleted_at": now, "updated_at": now, "status": "deleted",
                                                         "next_run_at": None, "claim_token": None,
                                                         "lease_until": MINIMUM_LEASE})

    async def _suppress_future(self, tx, task_id, now):
        ready = await tx.rows("scheduled_runs", {"task_id": task_id, "ready": True})
        unpublished = await tx.rows("scheduled_runs", {"task_id": task_id, "web_notice": True}, gt={"notice_at": now})
        prepared = await tx.rows("scheduled_runs", {"task_id": task_id, "kind": "paper_search",
                                                   "web_notice": True, "web_status": "scheduled"})
        for row in {r["id"]: r for r in (*ready, *unpublished, *(r for r in prepared if paper_choice(r)))}.values():
            patch = {}
            if row["ready"]:
                started_paper = personal_paper_choice(row) and row["first_attempt_at"] is not None
                if started_paper:
                    # Keep the exact claim so an in-flight provider acknowledgement can settle.
                    patch.update(ready=False, delivery_updated_at=now,
                                 feishu_status="manual_confirmation_required")
                else:
                    patch.update(ready=False, claim_token=None, delivery_updated_at=now,
                                 feishu_status="unknown" if row["first_attempt_at"] else "suppressed")
            if row["web_notice"] and (row["notice_at"] > now or (paper_choice(row) and row["web_status"] == "scheduled")):
                patch.update(web_notice=False, web_status="suppressed")
            await tx.update("scheduled_runs", row["id"], patch)

    async def claim_due(self, now, limit=4):
        claims = []
        async with self.store.transaction() as tx:
            upper = now + timedelta(microseconds=1)
            rows = await tx.rows("scheduled_rules", {"status": "enabled"},
                                 lt={"next_run_at": upper, "lease_until": upper}, order="next_run_at", limit=limit)
            for row in sorted(rows, key=lambda r: r["id"]):
                rule = await tx.get("scheduled_rules", row["id"], lock=True)
                if (rule and rule["status"] == "enabled" and rule["next_run_at"] <= now
                        and rule["lease_until"] <= now):
                    claims.append(await tx.update("scheduled_rules", row["id"],
                        {"claim_token": str(uuid4()), "lease_until": now + LEASE}))
        return claims

    async def _claimed_rule(self, tx, claim, now):
        rule = await tx.get("scheduled_rules", claim["id"], lock=True)
        if (rule and rule["status"] == "enabled" and claim["claim_token"]
                and rule["claim_token"] == claim["claim_token"] and rule["lease_until"] > now):
            return rule
        return None

    async def check_active(self, claim, now):
        async with self.store.transaction() as tx:
            return await self._claimed_rule(tx, claim, now) is not None

    async def defer(self, claim, now):
        async with self.store.transaction() as tx:
            if await self._claimed_rule(tx, claim, now) is not None:
                await tx.update("scheduled_rules", claim["id"], {"claim_token": None,
                                                                "lease_until": now + timedelta(minutes=1)})

    async def complete(self, claim, now, *, status, summary, sources=(), observed=None):
        async with self.store.transaction() as tx:
            if claim["spec"]["kind"] == "local_workspace":
                await tx.lock_scope(claim["scope_id"])
            owner = await self._claimed_rule(tx, claim, now)
            if owner is None:
                return False
            spec = TaskSpec.model_validate(owner["spec"])
            scheduled = owner["next_run_at"]
            if not spec.timely(scheduled, now):
                status, summary, sources = "skipped", "已超出当天投递时段。", []
            if status == "workspace_due":
                status, summary, sources = await self._schedule_workspace(tx, owner, spec, now, scheduled)
            following = next_due(spec.schedule, now, scheduled)
            ordinal = owner["ordinal"] + 1
            run_id = _new_run_id(owner, ordinal)
            if spec.source.weather or spec.source.briefing:
                # Local clock slot, not a mutable ordinal, identifies the occurrence.
                slot = scheduled.astimezone(ZoneInfo(spec.schedule.timezone)).isoformat(timespec="minutes")
                run_id = _new_run_id(owner, ("weather:" if spec.source.weather else "briefing:") + slot)
                if await tx.get("scheduled_runs", run_id):
                    await tx.update("scheduled_rules", owner["id"], {"next_run_at": following,
                                    "claim_token": None, "lease_until": MINIMUM_LEASE})
                    return False
            row = {"id": run_id, "task_id": owner["id"], "scope_id": owner["scope_id"], "actor_id": owner["actor_id"],
                   "name": spec.name, "kind": spec.kind, "status": status, "summary": summary[:SUMMARY_LIMIT],
                   "sources": list(sources), "ordinal": ordinal, "created_at": now, "scheduled_at": scheduled,
                   "deleted_at": None, "notice_id": None, "notice_at": None, "notice_count": 0,
                   "notice_summary": None, "notice_sources": [], "web_notice": False,
                   "web_status": "silent" if spec.delivery.web else "not_requested",
                   "feishu_status": "silent" if spec.delivery.feishu else "not_requested",
                   "ready": False, "available_at": now, "claim_token": None, "route_key": None,
                   "first_attempt_at": None, "attempts": 0, "receipt": None, "delivery_updated_at": None}
            if status in VISIBLE:
                await self._prepare_notice(tx, owner, spec, row, now)
            await tx.insert("scheduled_runs", row)
            await tx.update("scheduled_rules", owner["id"],
                {"last_run_at": now, "last_status": status, "status": "enabled" if following is not None else "completed",
                 "next_run_at": following, "ordinal": ordinal, "claim_token": None,
                 "lease_until": MINIMUM_LEASE, **(observed or {})})
            return True

    async def _schedule_workspace(self, tx, rule, spec, now, due):
        from ..workspace_evidence import text_digest
        from ..workspace_waits import WAIT_TTL

        if now >= due + WAIT_TTL:
            return "expired", "本机计划已超过本次续接时限。可以重新安排。", []
        actor = Actor(scope_id=rule["scope_id"], actor_id=rule["actor_id"])
        waits = self.workspace_waits
        try:
            conversation, device, binding = await self._workspace_authorization(tx, actor, spec)
        except (InvalidTransition, NotFound):
            return "revoked", "原会话或目录授权已变化，请重新核对计划。", []
        try:
            await waits.ensure_no_wait(tx, actor, conversation)
        except InvalidTransition:
            return "skipped", "原会话已有一道待续作的问题。本次已跳过。", []
        key = "scheduled-local:" + text_digest(rule["id"] + ":" + due.isoformat())
        pin = spec.source.workspace
        planned = {"rule_id": rule["id"], "due": due.isoformat(), "rule_revision": rule["updated_at"].isoformat(),
                   "version": pin.version, "sha256": pin.sha256}
        wait = await waits.insert_wait(tx, conversation, key, spec.instruction, text_digest(spec.instruction),
                                       device, binding, planned=planned)
        return "waiting_local", "等待原设备确认同一版本的文件。", [
            {"conversation_id": conversation["id"], "wait_id": wait["id"]},
        ]

    async def _prepare_notice(self, tx, rule, spec, run, now):
        send_time = spec.delivery.send_local_time
        send_at = _wall_after(now, spec.schedule.timezone, send_time) if send_time else now
        if send_time and not personal_paper_choice(run):
            pending = await tx.rows("scheduled_runs", {"task_id": rule["id"], "notice_at": send_at},
                                    order="ordinal", descending=True, limit=1)
            if pending:
                existing = pending[0]
                if not personal_paper_choice(existing) and (existing["web_notice"] or existing["ready"]):
                    previous = existing["notice_summary"] or existing["summary"]
                    await tx.update("scheduled_runs", existing["id"],
                        {"notice_count": existing["notice_count"] + 1,
                         "notice_summary": (previous + "\n\n" + run["summary"])[-SUMMARY_LIMIT:],
                         "notice_sources": _source_merge(existing["notice_sources"], run["sources"])})
                    run.update(notice_id=existing["id"], web_status="included" if spec.delivery.web else "not_requested",
                               feishu_status="included" if spec.delivery.feishu else "not_requested")
                    return
        run.update(notice_id=run["id"], notice_at=send_at, notice_count=1, notice_summary=run["summary"],
                   notice_sources=run["sources"], web_notice=spec.delivery.web,
                   web_status="scheduled" if spec.delivery.web else "not_requested",
                   feishu_status="pending" if spec.delivery.feishu else "not_requested",
                   ready=spec.delivery.feishu, available_at=send_at, delivery_updated_at=now)

    async def runs(self, actor, task_id, *, before=None, limit=30):
        await self.publish_papers(self.clock(), actor=actor)
        async with self.store.transaction() as tx:
            await tx.owned("scheduled_rules", task_id, actor)
            where = {"task_id": task_id, **_owner(actor)}
            if before:
                previous = await tx.owned("scheduled_runs", before, actor)
                if previous["task_id"] != task_id:
                    raise NotFound("未找到该任务的运行记录。")
            rows = await tx.rows("scheduled_runs", where, order="ordinal", descending=True,
                                 lt={"ordinal": previous["ordinal"]} if before else None, limit=limit + 1)
            items = [await self._run_view(tx, row) for row in rows[:limit]]
        items = await self.visible_advice(actor, items)
        return {"items": items, "next_before": items[-1]["id"] if len(rows) > limit else None}

    async def _run_view(self, tx, row):
        notice = row
        if row["notice_id"] and row["notice_id"] != row["id"]:
            notice = await tx.get("scheduled_runs", row["notice_id"])
        published = notice["web_notice"] and notice["notice_at"] <= self.clock()
        if paper_choice(notice):
            published = published and notice["web_status"] == "recorded"
        result = {**{key: row[key] for key in _RUN_PUBLIC}, "message_id": notice["id"] if published else None,
                  "delivery": {"web": "recorded" if published else notice["web_status"],
                               "feishu": notice["feishu_status"]}}
        if scheduled_advice(row) is None and (facts := _legacy_briefing_facts(row)):
            result["summary"] = facts
        if (row["status"] == "recommended" and paper_choice(notice) and not published
                and notice["feishu_status"] != "succeeded"):
            result.update(sources=[], summary="论文简讯尚未投递。")
        if row["kind"] == "local_workspace" and row["sources"]:
            target = row["sources"][0]
            actor = Actor(scope_id=row["scope_id"], actor_id=row["actor_id"])
            result["workspace_wait"] = target
            result["sources"] = []
            try:
                conversation = await tx.owned("conversations", target["conversation_id"], actor)
                wait = await tx.get("entries", target["wait_id"])
                from ..workspace_waits import WAITING_LOCAL, WorkspaceWaits, wait_view

                WorkspaceWaits._match_wait(wait, conversation)
                state = wait_view(wait)["status"]
                if state == WAITING_LOCAL:
                    state = await self.workspace_waits._status(tx, actor, conversation, wait) if self.workspace_enabled(actor) else "revoked"
                result["status"] = state
            except NotFound:
                result["status"] = "revoked"
            result["summary"] = {
                "waiting_local": "等待原设备确认同一版本的文件。",
                "submitted": "已将核对过的文件交给原会话。",
                "revoked": "原会话或目录权限当前不可用。",
                "cancelled": "已取消本次续作。",
                "expired": "本次续作已过期。",
            }[result["status"]]
        return result

    async def notices(self, actor, *, since=None, limit=100):
        now = self.clock()
        await self.publish_papers(now, actor=actor)
        async with self.store.transaction() as tx:
            where = {**_owner(actor), "web_notice": True}
            rows = await tx.rows("scheduled_runs", where, lt={"notice_at": now + timedelta(microseconds=1)},
                                 gt={"notice_at": since} if since is not None else None,
                                 order="notice_at", descending=True, limit=limit)
            notices = []
            for row in rows:
                rule = await tx.get("scheduled_rules", row["task_id"])
                if (rule and rule["deleted_at"] is None
                        and (not paper_choice(row) or row["web_status"] == "recorded")):
                    notices.append(row)
        return await self.visible_advice(actor, notices)

    async def get_notice(self, actor, run_id):
        await self.publish_papers(self.clock(), actor=actor)
        async with self.store.transaction() as tx:
            row = await tx.owned("scheduled_runs", run_id, actor)
            await tx.owned("scheduled_rules", row["task_id"], actor)
            if (not row["web_notice"] or row["notice_at"] > self.clock()
                    or (paper_choice(row) and row["web_status"] != "recorded")):
                raise NotFound("该定时任务消息未发布或已撤回。")
        return (await self.visible_advice(actor, [row]))[0]

    async def advice_memory_epoch(self, actor):
        profile = await self.store.profile(actor)
        return profile["memory_epoch"] if profile["use_memory"] else None

    async def advice_preferences(self, actor, topic):
        if topic is None:
            return await self.weather_preferences(actor) if self.weather_preferences else []
        return await self.context_preferences(actor, topic) if self.context_preferences else []

    async def _advice_state(self, actor, task_ids, *, check_epoch):
        permitted = {}
        epoch = None
        if not task_ids:
            return permitted, epoch
        async with self.store.transaction() as tx:
            for task_id in sorted(task_ids):
                rule = await tx.get("scheduled_rules", task_id)
                if not rule or rule["deleted_at"] or any(rule[k] != v for k, v in _owner(actor).items()):
                    continue
                spec = TaskSpec.model_validate(rule["spec"])
                weather = spec.source.weather and spec.source.weather.activities
                if spec.permits_advice() and (spec.source.briefing or weather):
                    topic = spec.source.query if spec.source.briefing else None
                    permitted[task_id] = (topic, spec.permits_personalization(),
                                          spec.advice_revision(rule["updated_at"]))
            if check_epoch:
                profile = await tx.profile(actor, {})
                if profile["use_memory"]:
                    epoch = profile["memory_epoch"]
        return permitted, epoch

    async def visible_advice(self, actor, rows):
        # Preference lookup stays outside the transaction. Recheck authority
        # after lookup before adding any private text to a receipt.
        from ..personal.recommendations import preference_digest

        entries = [(row, scheduled_advice(row)) for row in rows]
        ids = {row["task_id"] for row, advice in entries if advice}
        private = any(advice and advice.get("digest") for _, advice in entries)
        permitted, epoch = await self._advice_state(actor, ids, check_epoch=private)
        digests = {}
        for row, advice in entries:
            if not advice or not advice.get("digest") or epoch is None or advice.get("memory_epoch") != epoch:
                continue
            scope = permitted.get(row["task_id"])
            topic = advice.get("topic")
            if scope and scope[1] and scope[0] == topic and scope[2] == advice.get("revision") and topic not in digests:
                digests[topic] = preference_digest(await self.advice_preferences(actor, topic))
        if digests:
            permitted, current_epoch = await self._advice_state(actor, ids, check_epoch=True)
            if current_epoch != epoch:
                digests.clear()

        output = []
        for row, advice in entries:
            if paper_choice(row):
                visible = "notice_id" not in row or row.get("web_status") == "recorded" or row.get("feishu_status") == "succeeded"
                output.append({**row, "sources": _public_sources(row["sources"]) if visible else [],
                    **({"notice_sources": _public_sources(row["notice_sources"]) if visible else [],
                        "notice_summary": row["notice_summary"] if visible else "论文简讯尚未投递。",
                        "summary": row["summary"] if visible else "论文简讯尚未投递。"} if "notice_id" in row else {})})
                continue
            if advice is None:
                # Earlier briefings put public advice into their factual body
                # without the subscription revision needed for replay.
                facts = _legacy_briefing_facts(row)
                output.append(row if not facts else {**row, "summary": facts,
                    **({"notice_summary": facts} if "notice_id" in row else {})})
                continue
            sources = row["sources"]
            source = dict(sources[0])
            source.pop("_advice")
            topic = advice.get("topic")
            scope = permitted.get(row["task_id"])
            version = advice.get("revision")
            digest = advice.get("digest")
            approved = scope and scope[0] == topic and version == scope[2]
            public = [source, *sources[1:]]
            summary = row["summary"]
            if approved and (not digest or (
                scope[1] and advice.get("memory_epoch") == epoch and digests.get(topic) == digest
            )):
                summary += advice["text"]
            output.append({**row, "sources": public, "summary": summary,
                           **({"notice_sources": public, "notice_summary": summary} if "notice_id" in row else {})})
        return output

    async def delivery_history(self, actor, limit=50):
        async with self.store.transaction() as tx:
            rows = await tx.rows("scheduled_runs", _owner(actor), order="ordinal", descending=True)
            output = []
            for row in sorted(rows, key=lambda r: (r["created_at"], r["id"]), reverse=True):
                if row["feishu_status"] in {"not_requested", "silent", "included"}:
                    continue
                rule = await tx.get("scheduled_rules", row["task_id"])
                if rule and rule["deleted_at"] is None:
                    output.append(row)
                    if len(output) == limit:
                        break
        return await self.visible_advice(actor, output)

    async def claim_deliveries(self, now, limit=8):
        claims = []
        async with self.store.transaction() as tx:
            rows = await tx.rows("scheduled_runs", {"ready": True}, lt={"available_at": now + timedelta(microseconds=1)},
                                 order="available_at", limit=limit)
            for item in sorted(rows, key=lambda r: (r["task_id"], r["id"])):
                rule = await tx.get("scheduled_rules", item["task_id"], lock=True)
                if not rule or rule["status"] not in {"enabled", "completed"}:
                    continue
                row = await tx.get("scheduled_runs", item["id"], lock=True)
                if row and row["ready"] and row["available_at"] <= now:
                    if personal_paper_choice(row):
                        actor = Actor(scope_id=row["scope_id"], actor_id=row["actor_id"])
                        started = row["first_attempt_at"] is not None
                        if started or not await self._paper_allowed(tx, actor, row, rule, now, feishu=True):
                            await tx.update("scheduled_runs", row["id"], {
                                "ready": False, "delivery_updated_at": now,
                                "feishu_status": "manual_confirmation_required" if started else "suppressed",
                                **({} if started else {"claim_token": None}),
                            })
                            continue
                    claim = await tx.update("scheduled_runs", row["id"],
                        {"claim_token": str(uuid4()), "available_at": now + LEASE})
                    source = rule["spec"]["source"]
                    if source.get("weather") or source.get("briefing"):
                        claim = {**claim, "advice_rule": rule["spec"]}
                    claims.append(claim)
        return claims

    async def _claimed_delivery(self, tx, claim, now, *, route_key=None, personal_feishu=False):
        rule = await tx.get("scheduled_rules", claim["task_id"], lock=True)
        if not rule or rule["status"] not in {"enabled", "completed"}:
            return None
        row = await tx.get("scheduled_runs", claim["id"], lock=True)
        if (row and row["ready"] and claim.get("claim_token") and row["claim_token"] == claim["claim_token"]
                and row["available_at"] > now):
            if route_key is not None and not TaskSpec.model_validate(rule["spec"]).timely(row["scheduled_at"], now):
                return None
            authorization = rule.get("feishu_authorization")
            if route_key is not None and (personal_feishu or authorization is not None):
                if (not personal_feishu or not authorization or authorization["route_key"] != route_key
                        or row["scheduled_at"] <= datetime.fromisoformat(authorization["after"])):
                    return None
            return row
        return None

    async def bind_route(self, claim, key, now, *, personal_feishu=False, projected_summary=None):
        async with self.store.transaction() as tx:
            row = await self._claimed_delivery(tx, claim, now, route_key=key, personal_feishu=personal_feishu)
            if row is None or (row["route_key"] and row["route_key"] != key):
                return False
            choice = personal_paper_choice(row)
            if choice:
                if choice.get("route_key") != key or row["first_attempt_at"] is not None:
                    return False
                update = {"route_key": key}
            else:
                update = {"route_key": key, "first_attempt_at": row["first_attempt_at"] or now,
                          "attempts": row["attempts"] + 1}
            if projected_summary and not row["first_attempt_at"]:
                update["notice_summary"] = projected_summary
            await tx.update("scheduled_runs", row["id"], update)
            return True

    async def start_paper_delivery(self, claim, actor, key, now, *, personal_feishu, envelope):
        async with self.store.transaction() as tx:
            row = await self._claimed_delivery(tx, claim, now, route_key=key, personal_feishu=personal_feishu)
            if row is None or row["route_key"] != key or row["first_attempt_at"] is not None:
                return False
            rule = await tx.get("scheduled_rules", row["task_id"])
            profile = await tx.profile(actor, {}, lock=True)
            if (profile.get("feishu_envelope") != envelope
                    or not await self._paper_allowed(tx, actor, row, rule, now, feishu=True, profile=profile)):
                return False
            await tx.update("scheduled_runs", row["id"], {"first_attempt_at": now, "attempts": row["attempts"] + 1})
            return True

    async def delivery_active(self, claim, key, now, *, personal_feishu=False, memory_epoch=None):
        async with self.store.transaction() as tx:
            row = await self._claimed_delivery(tx, claim, now, route_key=key, personal_feishu=personal_feishu)
            if row is None or row["route_key"] != key:
                return False
            if memory_epoch is None:
                return True
            actor = Actor(scope_id=row["scope_id"], actor_id=row["actor_id"])
            profile = await tx.profile(actor, {}, lock=True)
            return profile["use_memory"] and profile["memory_epoch"] == memory_epoch

    async def finish_delivery(self, claim, now, status, receipt=None):
        async with self.store.transaction() as tx:
            row = await self._claimed_delivery(tx, claim, now)
            if row is None:
                # Revocation or lease expiry can stop new sends, but cannot erase a real receipt.
                owner = await tx.get("scheduled_rules", claim["task_id"], lock=True)
                row = await tx.get("scheduled_runs", claim["id"], lock=True) if owner else None
                if (row is None or not personal_paper_choice(row) or row["first_attempt_at"] is None
                        or not claim.get("claim_token") or row["claim_token"] != claim["claim_token"]):
                    return False
            choice = personal_paper_choice(row)
            retry = status == "retry" and not choice and row["attempts"] < 3
            final = ("unknown" if retry else "manual_confirmation_required") if status == "retry" else status
            await tx.update("scheduled_runs", row["id"],
                {"ready": retry, "claim_token": None, "feishu_status": final, "receipt": receipt,
                 "delivery_updated_at": now, "available_at": now + timedelta(minutes=1)})
            if final == "succeeded" and paper_choice(row):
                owner = await tx.get("scheduled_rules", row["task_id"])
                # A late send belongs to the query that produced it, not a replacement query.
                if not choice or choice.get("source") == owner["spec"]["source"]:
                    await self._mark_papers_seen(tx, owner, row, ids=_paper_ids(row)[:5])
            return True
