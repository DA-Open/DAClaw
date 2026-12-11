"""Binary uploads bound to the authenticated project or conversation."""
from fastapi import APIRouter, Header, Query, Request

from .. import dialogue_attachments as files
from ..contracts import InvalidRequest


def routes(system):
    router = APIRouter()
    dialogue = system.dialogue

    def view(row):
        return {k: row[k] for k in ("id", "name", "media", "size", "revision", "digest")}

    async def receive(target, tid, name, request, key, *, foreground=False):
        if not key or not key.strip() or len(key) > 160:
            raise InvalidRequest("send a valid Idempotency-Key")
        return await files.upload(dialogue, request.state.actor, target, tid, name, key, request.stream(),
                                  foreground=foreground)

    @router.post("/conversations/{cid}/attachments", status_code=201)
    async def attach(cid: str, request: Request, filename: str = Query(min_length=1, max_length=160),
                     key: str | None = Header(None, alias="Idempotency-Key")):
        return view(await receive("conversations", cid, filename, request, key))

    @router.post("/foreground/conversations/{cid}/attachments", status_code=201)
    async def attach_foreground(cid: str, request: Request, filename: str = Query(min_length=1, max_length=160),
                                key: str | None = Header(None, alias="Idempotency-Key")):
        return view(await receive("conversations", cid, filename, request, key, foreground=True))

    @router.get("/conversations/{cid}/attachments/{aid}")
    async def detail(cid: str, aid: str, request: Request):
        actor = request.state.actor
        conv = await dialogue.store.get("conversations", cid, actor)
        return view(await files.visible(dialogue, actor, conv, aid))

    async def bind_project_file(pid, request, row):
        from ..contracts import InvalidTransition

        actor = request.state.actor
        async with dialogue.store.transaction() as tx:
            await tx.owned("projects", pid, actor, lock=True)
            bindings = await tx.rows("sources", {"project_id": pid, "path": row["logical"]})
            if bindings and not any(r["active"] for r in bindings):
                raise InvalidTransition("this source has since been removed from the project")
            from ..contracts import new_id
            source = next((r for r in bindings if r["active"]), None)
            if source is None:
                source = await tx.insert("sources", {"project_id": pid, "path": row["logical"],
                                                     "active": True, "id": new_id("source")})
        return view(row) | {"source_id": source["id"]}

    @router.post("/projects/{pid}/uploads", status_code=201)
    async def project_file(pid: str, request: Request, filename: str = Query(min_length=1, max_length=160),
                           key: str | None = Header(None, alias="Idempotency-Key")):
        return await bind_project_file(pid, request, await receive("projects", pid, filename, request, key))

    @router.post("/foreground/projects/{pid}/uploads", status_code=201)
    async def project_file_foreground(pid: str, request: Request, filename: str = Query(min_length=1, max_length=160),
                                      key: str | None = Header(None, alias="Idempotency-Key")):
        return await bind_project_file(
            pid, request, await receive("projects", pid, filename, request, key, foreground=True),
        )

    return router
