"""Opt a project source into versioned background data cards."""
import json
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, Query, Request
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy.exc import IntegrityError

from ..contracts import InvalidRequest, Limits, NotFound, Subscription, TaskStatus
from ..delivery.service import verified_result
from ..dialogue import digest
from ..personal.analysis_types import VERSION_SOURCE
from ..personal.data_cards import card_binding, check_card_version, numeric_profile, overview_source, summarize_profile
from ..storage.runtime_controls import pause_keys


class EditOverview(BaseModel):
    model_config = ConfigDict(extra="forbid")
    paused: bool | None = Field(default=None, strict=True)
    delivery_mode: Literal["digest", "silent"] | None = None

    @model_validator(mode="after")
    def validate_changes(self):
        if not self.model_fields_set or any(getattr(self, name) is None for name in self.model_fields_set):
            raise ValueError("请选择要更改的自动数据概览设置。")
        return self


async def registered(repos, actor, pid, sid):
    matches = [row for row in await repos.subscriptions.list_for_scope(actor.scope_id)
               if row.owner_id == actor.actor_id and card_binding(row) == {"project_id": pid, "source_id": sid}]
    return max(matches, key=lambda row: (row.created_at, row.id), default=None)


async def run_view(system, actor, sub, row, current):
    task = await system.tasks.get(actor.scope_id, row.task_id) if row.task_id else None
    output = {"status": task.status if task else row.decision, "reason": row.reason, "at": row.decided_at,
              "revision": row.input_snapshot["source_versions"][sub.subject_ref]["revision"],
              "is_current": row.event_id == current, "verified": False, "tables": []}
    if task is None:
        return output
    if task.status == TaskStatus.FAILED:
        output["reason"] = str(task.error.code) if task.error else "failed"
    if task.status != TaskStatus.SUCCEEDED or not task.result_ref:
        return output
    await check_card_version(system.dialogue, actor, task, sub)
    if await verified_result(system.repos, task, task.result_ref):
        card = await system.artifacts.read(task.result_ref, actor)
        profile = json.loads(card.content)
        output.update(verified=True, tables=summarize_profile(profile), metrics=numeric_profile(profile))
    return output


def routes(system):
    router = APIRouter(prefix="/projects/{pid}/sources/{sid}/overview")
    dialogue, repos = system.dialogue, system.repos

    async def account_source(request, pid, sid):
        actor = request.state.actor
        source = await overview_source(dialogue, actor, pid, sid)
        current = (await repos.subscriptions.current_versions(actor.scope_id, [source["path"]])).get(source["path"])
        if current:
            current = await dialogue.source_version(actor, source["path"])
        return actor, source, current

    async def view(actor, pid, sid, source, current, sub):
        result = {"registered": bool(sub and sub.status == "active"), "revision": current.seq if current else None,
                  "status": "not_registered", "current": None, "can_register": current is not None}
        if not current:
            return result | {"status": "waiting_for_upload"}
        upstream = await system.proactive.transform_status(actor.scope_id, [source["path"]])
        if upstream and upstream["reason"] == "forbidden":
            raise NotFound("项目数据源不可用。")
        if not result["registered"]:
            return result
        result |= {"delivery_mode": sub.delivery_mode,
                   "paused": f"subscription:{sub.id}" in (await repos.events.pauses())}
        if upstream:
            return result | {"status": "failed" if upstream["reason"].endswith("failed") else "recovering",
                             "reason": upstream["reason"],
                             "upstream_revisions": sorted(upstream.get("input_revisions", {}).values())}
        if (await repos.events.pauses()).intersection(pause_keys(actor.scope_id, sub.id, actor_id=actor.actor_id)):
            return result | {"status": "paused"}
        rows = await repos.subscriptions.decisions(actor.scope_id, sub.id, limit=12)
        last = next((r for r in reversed(rows) if r.event_id == current.id and
                     sub.subject_ref in r.input_snapshot.get("source_versions", {})), None)
        if not last:
            return result | {"status": "waiting_for_update"}
        selected = await run_view(system, actor, sub, last, current.id)
        state = str(selected["status"])
        if state == "succeeded":
            state = ("silent" if sub.delivery_mode == "silent" else "ready") if selected["verified"] else "failed"
        return result | {"status": state, "reason": selected["reason"], "current": selected}

    @router.get("")
    async def status(pid: str, sid: str, request: Request):
        actor, source, current = await account_source(request, pid, sid)
        return await view(actor, pid, sid, source, current, await registered(repos, actor, pid, sid))

    @router.post("")
    async def enable(pid: str, sid: str, request: Request):
        actor, source, current = await account_source(request, pid, sid)
        if current is None:
            raise InvalidRequest("请先上传并登记数据表版本。")
        previous = await registered(repos, actor, pid, sid)
        sub = previous
        if previous is None or previous.status != "active":
            now = system.clock()
            ref = "sub_card_" + digest([actor.scope_id, actor.actor_id, pid, sid, previous.id if previous else None])
            title = (await dialogue.source_view(actor, source)).get("name") or Path(source["path"]).name
            sub = Subscription(id=ref, scope_id=actor.scope_id, owner_id=actor.actor_id,
                subject_ref=source["path"], resources=[source["path"]], capability_ref="data_card@1",
                goal=("自动数据概览 · " + title)[:120], delivery_mode="digest",
                event_filter={"source": VERSION_SOURCE, "kind": "source_changed"},
                watch={"project_source": {"project_id": pid, "source_id": sid}},
                limits=Limits(timeout_sec=180, max_model_calls=6, max_tool_calls=12, max_total_tokens=28000),
                created_at=now, updated_at=now)
            try:
                sub = await system.proactive.create_subscription(sub)
            except (IntegrityError, ValueError):
                # Replaying this opt-in must never create a second subscription.
                sub = await repos.subscriptions.get(actor.scope_id, ref)
                if sub.owner_id != actor.actor_id or card_binding(sub) != {"project_id": pid, "source_id": sid}:
                    raise NotFound("自动数据概览不可用。")
            except PermissionError:
                raise NotFound("项目数据源不可用。") from None
        await system.proactive.on_event(current, subscription_id=sub.id)
        return await view(actor, pid, sid, source, current, sub)

    @router.patch("")
    async def edit(pid: str, sid: str, request: Request, payload: EditOverview):
        actor, source, current = await account_source(request, pid, sid)
        sub = await registered(repos, actor, pid, sid)
        if not sub or sub.status != "active":
            raise NotFound("自动数据概览不可用。")
        if payload.delivery_mode is not None:
            sub = await system.proactive.update_preferences(actor.scope_id, sub.id, {"delivery_mode": payload.delivery_mode},
                                                           expected_version=sub.version)
        if payload.paused is not None:
            await repos.events.set_pause(f"subscription:{sub.id}", payload.paused, system.clock())
        if payload.paused is False and current:
            await system.proactive.on_event(current, subscription_id=sub.id)
        return await view(actor, pid, sid, source, current, sub)

    @router.get("/runs")
    async def history(pid: str, sid: str, request: Request, limit: int = Query(15, ge=1, le=25)):
        actor, source, current = await account_source(request, pid, sid)
        sub = await registered(repos, actor, pid, sid)
        if not sub or sub.status != "active":
            return {"items": []}
        upstream = await system.proactive.transform_status(actor.scope_id, [source["path"]])
        version_id = current.id if current and not upstream else None
        rows = await repos.subscriptions.decisions(actor.scope_id, sub.id, limit=limit)
        runs = []
        for row in reversed(rows):
            if sub.subject_ref in row.input_snapshot.get("source_versions", {}):
                runs.append(await run_view(system, actor, sub, row, version_id))
        await overview_source(dialogue, actor, pid, sid)
        return {"items": runs}

    return router
