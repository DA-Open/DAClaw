"""Owner-only persistence for explicitly saved, verified project methods."""

from typing import Literal

from fastapi import APIRouter, Header, Request
from pydantic import BaseModel, ConfigDict, Field, StrictBool

from ..contracts import InvalidRequest
from ..project_methods import ProjectMethods
from .local_devices import _evidence_key


class SaveMethod(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    name: str = Field(min_length=1, max_length=100)
    conversation_id: str = Field(min_length=1, max_length=100)
    flow_id: str = Field(pattern=r"^task_[a-f0-9]{32}$")
    output: Literal["summary", "table"]
    confirm: StrictBool


def routes(system):
    router = APIRouter(prefix="/projects/{project_id}/methods")
    methods = ProjectMethods(system.dialogue.store, system.clock)

    @router.get("")
    async def listing(project_id: str, request: Request):
        return {"items": await methods.list(request.state.actor, project_id)}

    @router.post("", status_code=201)
    async def store(project_id: str, request: Request, data: SaveMethod,
                    key: str | None = Header(None, alias="Idempotency-Key")):
        from ..order_refunds import verified_method

        if not data.confirm or not data.name.isprintable():
            raise InvalidRequest("请确认方法名称和保存操作。")
        request_key = _evidence_key(key)
        actor = request.state.actor
        await methods.store.get("projects", project_id, actor)
        proof = await verified_method(system.dialogue, actor, data.conversation_id, data.flow_id)
        return await methods.save(actor, project_id, request_key, proof=proof, **data.model_dump(exclude={"confirm"}))

    @router.delete("/{method_id}")
    async def revoke(project_id: str, method_id: str, request: Request):
        return await methods.revoke(request.state.actor, project_id, method_id)

    return router
