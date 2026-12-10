"""Personal settings, queue supplements and owner-bound sidebar operations."""
from fastapi import APIRouter, Header, Query, Request
from fastapi.concurrency import run_in_threadpool
from pydantic import Field

from ..contracts import InvalidRequest, MemoryKind, MemoryStatus, NotFound
from ..personal.avatar import AVATAR_DATA_LIMIT, normalize_avatar
from ..personal.dialogue_profile import watches
from ..personal.memory import has_pinned_tag
from ..storage.runtime_controls import GLOBAL, actor_pause_key
from .dialogue import _Input, _actor, _conversation, _idempotency, _submission


class PinIn(_Input):
    pinned: bool


class SupplementIn(_Input):
    text: str = Field(min_length=1, max_length=8000)


class PersonalIn(_Input):
    nickname: str | None = Field(default=None, max_length=80)
    use_memory: bool | None = None
    avatar: str | None = Field(default=None, max_length=AVATAR_DATA_LIMIT)


class PersonalPauseIn(_Input):
    paused: bool


def routes(system):
    router = APIRouter()
    dialogue, store = system.dialogue, system.dialogue.store

    async def delete(name, key, actor):
        await store.delete(name, key, actor, system.clock())
        return {"id": key, "deleted": True}

    @router.put("/projects/{project_id}/pin")
    async def pin_project(project_id: str, payload: PinIn, request: Request):
        return _conversation(await store.pin("projects", project_id, _actor(request), payload.pinned))

    @router.put("/conversations/{cid}/pin")
    async def pin_conversation(cid: str, payload: PinIn, request: Request):
        return _conversation(await store.pin("conversations", cid, _actor(request), payload.pinned))

    @router.delete("/projects/{project_id}")
    async def delete_project(project_id: str, request: Request):
        return await delete("projects", project_id, _actor(request))

    @router.delete("/conversations/{cid}")
    async def delete_conversation(cid: str, request: Request):
        return await delete("conversations", cid, _actor(request))

    @router.post("/conversations/{cid}/messages/{message_id}/supplement", status_code=202)
    async def supplement(cid: str, message_id: str, payload: SupplementIn, request: Request,
                         key: str | None = Header(None, alias="Idempotency-Key")):
        actor = _actor(request)
        text = payload.text.strip()
        if not text:
            raise InvalidRequest("补充内容不能为空。")
        if not message_id.endswith(":user"):
            raise NotFound("message not found")
        entry = await store.supplement(actor, cid, message_id.removesuffix(":user"),
                                       _idempotency(key), text, system.clock())
        return _submission(entry) | {"version": entry["revision"]}

    async def settings(actor, changes=None):
        row = await store.profile(actor, changes)
        paused = await system.repos.events.pauses()
        return {"nickname": row["nickname"], "use_memory": row["use_memory"], "avatar": row.get("avatar"),
                "proactive_paused": actor_pause_key(actor.scope_id, actor.actor_id) in paused,
                "scope_paused": f"scope:{actor.scope_id}" in paused, "global_paused": GLOBAL in paused}

    @router.get("/me")
    async def me(request: Request):
        return await settings(_actor(request))

    @router.patch("/me")
    async def update_me(payload: PersonalIn, request: Request):
        actor = _actor(request)
        changes = payload.model_dump(exclude_none=True)
        if "nickname" in changes:
            changes["nickname"] = changes["nickname"].strip()
        if "avatar" in payload.model_fields_set:
            changes["avatar"] = None if payload.avatar is None else await run_in_threadpool(normalize_avatar, payload.avatar)
        result = await settings(actor, changes)
        if not result["use_memory"]:
            dialogue.preference_compactor.prune(actor)
        return result

    @router.put("/me/proactive-pause")
    async def pause(payload: PersonalPauseIn, request: Request):
        actor = _actor(request)
        await system.repos.events.set_pause(actor_pause_key(actor.scope_id, actor.actor_id),
                                            payload.paused, system.clock())
        return await settings(actor)

    @router.get("/me/memory")
    async def memory(request: Request, include_text: bool = False):
        actor = _actor(request)
        repo = system.repos.memories
        now = system.clock()
        confirmed = await repo.list(actor.scope_id, now=now, kinds=[MemoryKind.PREFERENCE, MemoryKind.FACT],
                                    statuses=[MemoryStatus.CONFIRMED], source_ref=f"user:{actor.actor_id}", limit=40)
        candidates = await repo.list(actor.scope_id, now=now, kinds=[MemoryKind.PREFERENCE, MemoryKind.FACT],
                                     statuses=[MemoryStatus.CANDIDATE], limit=100)

        async def view(row):
            item = {k: getattr(row, k) for k in ("id", "kind", "summary", "status", "version", "updated_at")} | {
                "source": "manual" if row.source_ref.startswith("user:") else "inferred",
                "pinned": has_pinned_tag(row.tags), "expires_at": row.expires_at}
            display = [tag for tag in row.tags if tag in {"display.language", "display.detail", "display.presentation"}]
            if row.kind is MemoryKind.PREFERENCE and len(display) == 1:
                item["display_slot"] = display[0]
            if include_text:
                if row.observations:
                    item["observations"] = [{"origin": observation.origin, "text": observation.text}
                                            for observation in row.observations]
                try:
                    _, item["text"] = await system.memory.read(actor.scope_id, actor.actor_id, row.id)
                except NotFound:
                    item["text"] = None
            return item

        inferred = []
        for row in candidates:
            if not await dialogue.personal_memory_owner(actor, row):
                continue
            if await system.delivery.memory_permitted(row, actor=actor):
                inferred.append((await view(row)) | {"source_ref": row.source_ref})
        return {"confirmed": [await view(row) for row in confirmed
                              if await system.delivery.memory_permitted(row, actor=actor)], "candidates": inferred}

    @router.get("/me/watches")
    async def list_watches(request: Request, metric: str = Query("", max_length=160)):
        return {"items": await watches(system, _actor(request), metric)}

    return router
