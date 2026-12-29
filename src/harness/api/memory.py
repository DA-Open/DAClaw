"""Owner-authenticated memory lifecycle; identity comes from the bearer token."""
from datetime import datetime
from typing import Literal

from fastapi import APIRouter, Request
from pydantic import BaseModel, ConfigDict, Field

from ..contracts import ErrorCode, InvalidTransition, MemoryKind, MemoryStatus, NotFound
from ..personal.memory import ALL_RECORDS, MemoryRevision, has_pinned_tag
from ..storage.memory_store import is_current
from ..personal.recommendations import valid_city
from .errors import ApiError


class CreateMemory(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: Literal["preference", "fact"]
    text: str = Field(max_length=4000)
    summary: str = Field(min_length=1, max_length=300)
    tags: list[str] = Field(default_factory=list, max_length=16)
    status: MemoryStatus = MemoryStatus.CONFIRMED
    expires_at: datetime | None = None
    pinned: bool = False
    source_refs: list[str] = Field(default_factory=list, max_length=32)
    project_id: str | None = Field(None, min_length=1, max_length=128)
    project_source_ids: list[str] = Field(default_factory=list, max_length=32)


def routes(system):
    router = APIRouter()
    service = system.memory
    dialogue = getattr(system, "dialogue", None)

    def invalidate_preferences(actor, record):
        if dialogue and record.kind == MemoryKind.PREFERENCE:
            dialogue.preference_compactor.prune(actor)
        return record

    async def readable(actor, record):
        try:
            if dialogue:
                await dialogue.memory_owner(actor, record)
            return await system.delivery.memory_permitted(record)
        except NotFound:
            return False

    async def check_pin(actor, tags, previous_tags):
        if has_pinned_tag(tags) and not has_pinned_tag(previous_tags):
            current = await service.memories.list(actor.scope_id, now=service.clock(),
                                                  source_ref=f"user:{actor.actor_id}", limit=ALL_RECORDS)
            if sum(has_pinned_tag(r.tags) for r in current) >= 5:
                raise ApiError(400, ErrorCode.INVALID_REQUEST, "at most 5 current memories may be pinned")

    @router.post("/memories", status_code=201)
    async def create(payload: CreateMemory, request: Request):
        actor = request.state.actor
        tags = list(payload.tags)
        if "weather.city" in tags and (payload.kind != "preference" or not valid_city(payload.text.strip())):
            raise ApiError(400, ErrorCode.INVALID_REQUEST, "请只填写要用于公开天气查询的城市名。")
        if payload.pinned and not has_pinned_tag(tags):
            tags.append("pinned")
        await check_pin(actor, tags, [])
        project = None
        if payload.project_id or payload.project_source_ids:
            from ..personal.memory_lookup import rule_scope
            ids = payload.project_source_ids
            if (not dialogue or not payload.project_id or not ids or len(set(ids)) != len(ids)
                    or payload.source_refs or payload.kind != MemoryKind.FACT
                    or payload.status != MemoryStatus.CONFIRMED):
                raise ApiError(400, ErrorCode.INVALID_REQUEST, "select project sources for a confirmed fact")
            await dialogue.store.get("projects", payload.project_id, actor)
            sources = {r["id"]: r for r in await dialogue.store.sources(actor, payload.project_id)}
            for key in ids:
                if key not in sources or not sources[key]["active"]:
                    raise NotFound("project source is unavailable")
                await dialogue.source_version(actor, sources[key]["path"], foreground=True)
            project = rule_scope(payload.project_id, ids)
        if payload.source_refs:
            if payload.kind != MemoryKind.FACT or any(not ref.startswith("file:") for ref in payload.source_refs):
                raise ApiError(400, ErrorCode.INVALID_REQUEST, "fact source_refs must be registered file references")
            if dialogue:
                from ..dialogue_attachments import private_ref_parts
                if any(private_ref_parts(system.proactive.versions, ref) for ref in payload.source_refs):
                    raise ApiError(400, ErrorCode.INVALID_REQUEST, "use a conversation for private dataset facts")
            project = await system.main_memories.source_scope(actor.scope_id, payload.source_refs)
            if not project:
                raise ApiError(400, ErrorCode.INVALID_REQUEST, "fact source_refs are unavailable")
        try:
            return await service.remember(actor.scope_id, actor.actor_id, payload.kind, payload.text,
                status=payload.status, summary=payload.summary, tags=tags, source_ref=f"user:{actor.actor_id}",
                subject_ref=project, expires_at=payload.expires_at)
        except ValueError as exc:
            raise ApiError(400, ErrorCode.INVALID_REQUEST, str(exc)) from exc

    @router.get("/memories")
    async def listing(request: Request, kind: MemoryKind | None = None,
                      status: MemoryStatus | None = None, include_ended: bool = False):
        actor = request.state.actor
        scope = actor.scope_id
        items = await service.memories.list(scope, now=service.clock(),
            kinds=[kind] if kind is not None else None, statuses=[status] if status is not None else None,
            include_ended=include_ended)
        candidates = await service.memories.list(scope, now=service.clock(),
            statuses=[MemoryStatus.CANDIDATE], limit=ALL_RECORDS)
        allowed_items = [row for row in items if await readable(actor, row)]
        allowed_candidates = [row for row in candidates if await readable(actor, row)]
        return {"items": allowed_items, "candidates": {"count": len(allowed_candidates), "limit": 10}}

    @router.get("/memories/{memory_id}")
    async def read(memory_id: str, request: Request):
        actor = request.state.actor
        source = await service.memories.get(actor.scope_id, memory_id)
        if not await readable(actor, source):
            raise NotFound("memory not found")
        record, text = await service.read(actor.scope_id, actor.actor_id, memory_id)
        return {"record": record, "text": text}

    @router.post("/memories/{memory_id}/revise")
    async def revise(memory_id: str, payload: MemoryRevision, request: Request):
        actor = request.state.actor
        old = await service.memories.get(actor.scope_id, memory_id)
        if not await readable(actor, old):
            raise NotFound("memory not found")
        if not is_current(old, service.clock()):
            raise InvalidTransition("memory is no longer current")
        if "weather.city" in payload.tags and (old.kind != MemoryKind.PREFERENCE or not valid_city(payload.text.strip())):
            raise ApiError(400, ErrorCode.INVALID_REQUEST, "请只填写要用于公开天气查询的城市名。")
        await check_pin(actor, payload.tags, old.tags)
        try:
            artifact = await system.repos.artifacts.get(actor.scope_id, old.content_ref)
            revised = await service.revise(actor.scope_id, actor.actor_id, memory_id, payload,
                                           source_refs=artifact.source_refs)
            return invalidate_preferences(actor, revised)
        except ValueError as exc:
            raise ApiError(400, ErrorCode.INVALID_REQUEST, str(exc)) from exc

    @router.post("/memories/{memory_id}/confirm")
    async def confirm(memory_id: str, request: Request):
        actor = request.state.actor
        if not await readable(actor, await service.memories.get(actor.scope_id, memory_id)):
            raise NotFound("memory not found")
        return invalidate_preferences(actor, await service.confirm(actor.scope_id, actor.actor_id, memory_id))

    @router.post("/memories/{memory_id}/reject")
    async def reject(memory_id: str, request: Request):
        actor = request.state.actor
        if dialogue:
            await dialogue.memory_owner(actor, await service.memories.get(actor.scope_id, memory_id))
        return await service.reject(actor.scope_id, actor.actor_id, memory_id)

    @router.post("/memories/{memory_id}/forget")
    async def forget(memory_id: str, request: Request):
        actor = request.state.actor
        if dialogue:
            await dialogue.memory_owner(actor, await service.memories.get(actor.scope_id, memory_id))
        return invalidate_preferences(actor, await service.forget(actor.scope_id, actor.actor_id, memory_id))

    return router
