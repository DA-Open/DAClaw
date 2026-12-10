"""Explicit opt-in to rerun a verified transformation."""

from pathlib import Path

from fastapi import APIRouter, Request
from pydantic import BaseModel

from ..contracts import ErrorCode, NotFound
from ..personal.transform_types import RERUN_CAPABILITY
from ..tasks.proactive_controller import active
from .errors import ApiError


class RegistrationPause(BaseModel):
    paused: bool


async def _followed_transforms(system, dialogue, actor):
    items = []
    for sub in await system.repos.subscriptions.list_for_scope(actor.scope_id, status="active"):
        if (sub.owner_id != actor.actor_id or sub.capability_ref != RERUN_CAPABILITY
                or not sub.baseline_ref or not active(sub, system.clock())):
            continue
        try:
            task_id = (await system.repos.artifacts.get(actor.scope_id, sub.baseline_ref)).task_id
            if not task_id:
                continue
            if dialogue:
                await dialogue.subscription_access(sub, actor)
            view = await system.proactive.transform_registration(actor, task_id)
            if view["state"] not in {"active", "stopped"} or view.get("progress") == "forbidden":
                continue
            entry = await dialogue.store.run_entry(task_id) if dialogue else None
            names = {pin["logical"]: pin.get("name") for pin in entry["body"].get("sources", ())} if entry else {}
            item = {"id": sub.id, "task_id": task_id, "title": Path(sub.subject_ref).name,
                    "source_names": [names.get(path) or Path(path).name for path in sub.resources],
                    "paused": view["state"] == "stopped", "output_revision": view["output_revision"]}
            if "progress" in view:
                item["progress"] = view["progress"]
            if entry:
                conversation = await dialogue.store.get("conversations", entry["conversation_id"], actor)
                item["conversation_id"] = conversation["id"]
                if conversation["project_id"]:
                    project = await dialogue.store.get("projects", conversation["project_id"], actor)
                    item["project_name"] = project["name"]
        except (NotFound, PermissionError, ValueError):
            continue
        items.append(item)
    return sorted(items, key=lambda item: (item["title"].casefold(), item["id"]))


def router(system):
    routes = APIRouter()
    dialogue = getattr(system, "dialogue", None)

    async def manage(task_id, request, operation, *args):
        try:
            actor = request.state.actor
            if dialogue:
                task = await system.tasks.get(actor.scope_id, task_id)
                await dialogue.check_task(actor, task)
            return await operation(actor, task_id, *args)
        except PermissionError as exc:
            raise ApiError(403, ErrorCode.FORBIDDEN, str(exc)) from exc
        except ValueError as exc:
            raise ApiError(400, ErrorCode.INVALID_REQUEST, str(exc)) from exc

    @routes.get("/me/transform-watches")
    async def followed(request: Request):
        return {"items": await _followed_transforms(system, dialogue, request.state.actor)}

    @routes.get("/data-transforms/{task_id}/registration")
    async def status(task_id: str, request: Request):
        return await manage(task_id, request, system.proactive.transform_registration)

    @routes.patch("/data-transforms/{task_id}/registration")
    async def pause(task_id: str, payload: RegistrationPause, request: Request):
        return await manage(task_id, request, system.proactive.pause_transform, payload.paused)

    @routes.post("/data-transforms/{task_id}/register", status_code=201)
    async def register(task_id: str, request: Request):
        return await manage(task_id, request, system.proactive.register_transform)

    return routes
