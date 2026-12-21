"""Project table versions, sandbox previews and durable two-stage runs."""
from pathlib import Path

from fastapi import APIRouter, Header, Request
from pydantic import BaseModel, ConfigDict, Field

from ..contracts import InvalidTransition, NotFound
from ..dialogue_skills import Skill
from ..order_refunds_recipe import OrderRefundRequest
from ..project_preview import attachment_pin, message_pin, start_preview
from .dialogue import TableRevisions, _idempotency


class RankedPreview(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    column: int = Field(ge=0, lt=8)
    descending: bool
    expected_revision: int = Field(ge=1)


class ReuseIn(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    text: str = Field(min_length=1, max_length=8000)
    reply_to: str | None = Field(default=None, max_length=160)
    expected_revisions: TableRevisions | None = None


class FlowIn(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    transform: str = Field(min_length=1, max_length=8000)
    analysis: str = Field(min_length=1, max_length=8000)
    source_ids: list[str] = Field(default_factory=list, max_length=12)
    attachment_ids: list[str] = Field(default_factory=list, max_length=12)
    expected_revisions: TableRevisions | None = None
    transform_skills: list[Skill] | None = None
    analysis_skills: list[Skill] | None = None


async def _reconciliation_lineage(dialogue, actor, task, event, manifest):
    from ..order_refunds import verified_method

    if (manifest["lineage"] != event.payload["lineage"]
            or manifest["output"]["sha256"] != event.payload["sha256"]):
        raise NotFound("核算血缘与已发布版本不一致。")
    method = await verified_method(dialogue, actor, task.conversation_id, task.id)
    sources = [
        {"id": f"source:{item['source_id']}", "kind": "source", "name": item["name"], "upstream": [],
         "source_id": item["source_id"], "version_event": item["event"], "revision": item["revision"],
         "sha256": item["sha256"], "role": item["role"], "month": item["month"]}
        for item in method["inputs"]
    ]
    output, = manifest["output"]["models"]
    result = {"id": "model:" + output["name"], "name": "订单与退款核算", "kind": "fct",
              "row_count": output["row_count"], "sample": output.get("sample"),
              "upstream": [source["id"] for source in sources], "output": True}
    recipe = {"id": method["recipe"], "columns": method["columns"], "rule": method["policy"]["rule"]}
    return {"recipe": recipe, "nodes": [*sources, result]}


def routes(system):
    router = APIRouter()
    dialogue = system.dialogue
    flows = dialogue.workflows

    @router.post("/conversations/{cid}/data-workflows", status_code=202)
    async def start(cid: str, payload: FlowIn, request: Request, key: str | None = Header(None, alias="Idempotency-Key")):
        return await flows.start(request.state.actor, cid, _idempotency(key), payload.source_ids, payload.transform,
                                 payload.analysis, payload.transform_skills, payload.analysis_skills, payload.attachment_ids,
                                 expected_revisions=payload.expected_revisions)

    @router.post("/conversations/{cid}/data-workflows/reuse", status_code=202)
    async def reuse(cid: str, payload: ReuseIn, request: Request, key: str | None = Header(None, alias="Idempotency-Key")):
        from ..data_workflows import analysis_intent

        if analysis_intent(payload.text) not in {"reuse", "choose"}:
            raise InvalidTransition("请提交明确的重新分析请求。")
        actor = request.state.actor
        entry = await flows.reuse(actor, cid, _idempotency(key), payload.text, payload.reply_to, explicit=True,
                                  expected_revisions=payload.expected_revisions)
        return await flows.status(actor, cid, entry["task_id"])

    @router.get("/conversations/{cid}/data-workflows/{flow_id}")
    async def status(cid: str, flow_id: str, request: Request):
        return await flows.status(request.state.actor, cid, flow_id)

    @router.post("/conversations/{cid}/data-workflows/order-refunds", status_code=202)
    async def reconcile(cid: str, payload: OrderRefundRequest, request: Request,
                        key: str | None = Header(None, alias="Idempotency-Key")):
        from ..order_refunds import submit

        return await submit(dialogue, request.state.actor, cid, _idempotency(key), payload)

    @router.get("/conversations/{cid}/data-workflows/{flow_id}/method")
    async def method(cid: str, flow_id: str, request: Request):
        from ..order_refunds import verified_method

        return await verified_method(dialogue, request.state.actor, cid, flow_id)

    @router.post("/conversations/{cid}/data-workflows/{flow_id}/restart", status_code=202)
    async def restart(cid: str, flow_id: str, request: Request, analysis_only: bool = False,
                      key: str | None = Header(None, alias="Idempotency-Key")):
        return await flows.restart(request.state.actor, cid, flow_id, _idempotency(key), analysis_only=analysis_only)

    @router.post("/projects/{pid}/sources/{sid}/preview", status_code=202)
    async def preview(pid: str, sid: str, request: Request, key: str | None = Header(None, alias="Idempotency-Key"),
                      ranking: RankedPreview | None = None):
        return await start_preview(system, request.state.actor, pid, sid, _idempotency(key) if key is not None else None,
                                   ranking=ranking)

    @router.post("/conversations/{cid}/attachments/{aid}/preview", status_code=202)
    async def preview_attachment(cid: str, aid: str, request: Request, key: str | None = Header(None, alias="Idempotency-Key")):
        return await start_preview(system, request.state.actor, None, aid, _idempotency(key) if key is not None else None, cid=cid)

    @router.post("/conversations/{cid}/messages/{mid}/inputs/{sid}/preview", status_code=202)
    async def message_preview(cid: str, mid: str, sid: str, request: Request,
                              key: str | None = Header(None, alias="Idempotency-Key")):
        return await start_preview(system, request.state.actor, None, sid, _idempotency(key) if key is not None else None,
                                   cid=cid, mid=mid)

    @router.get("/conversations/{cid}/messages/{mid}/inputs/{sid}/lineage")
    async def message_lineage(cid: str, mid: str, sid: str, request: Request):
        return await lineage(request.state.actor, None, sid, cid=cid, mid=mid)

    @router.get("/projects/{pid}/sources/{sid}/lineage")
    async def project_lineage(pid: str, sid: str, request: Request):
        return await lineage(request.state.actor, pid, sid)

    @router.get("/conversations/{cid}/attachments/{aid}/lineage")
    async def attachment_lineage(cid: str, aid: str, request: Request):
        return await lineage(request.state.actor, None, aid, cid=cid)

    async def lineage(actor, pid, sid, *, cid=None, mid=None):
        async def source_pin():
            if mid:
                return (await message_pin(dialogue, actor, cid, mid, sid))[1]
            if cid is not None:
                return await attachment_pin(dialogue, actor, cid, sid)
            await dialogue.store.get("projects", pid, actor)
            selected, = await dialogue.source_pins(actor, {"project_id": pid}, [sid])
            return selected

        async def check_visible():
            await dialogue.check_task(actor, task)
            fresh = await source_pin()
            if fresh["event"] != pin["event"]:
                raise InvalidTransition("source changed while reading lineage")

        pin = await source_pin()
        event = await dialogue.repos.subscriptions.event(actor.scope_id, pin["event"])
        result = {"source_id": sid, "version_event": event.id, "revision": event.seq, "nodes": []}
        if not event.payload.get("lineage"):
            result["nodes"] = [{"id": "source", "name": pin.get("name") or Path(event.subject_ref).name, "kind": "source",
                                "upstream": [], "preview_url": (f"/conversations/{cid}/messages/{mid}/inputs/{sid}/preview" if mid else
                                                f"/conversations/{cid}/attachments/{sid}/preview" if cid else
                                                f"/projects/{pid}/sources/{sid}/preview")}]
            return result
        task = await dialogue.tasks.get(actor.scope_id, event.task_id)
        await dialogue.check_task(actor, task)
        if not task.result_ref:
            raise NotFound("transformation manifest not found")
        manifest = await dialogue.transform._json(actor.scope_id, actor.actor_id, task.result_ref)
        if manifest.get("order_refunds") is not None:
            result.update(await _reconciliation_lineage(dialogue, actor, task, event, manifest))
            await check_visible()
            return result
        if pid:
            known_inputs = {b["path"]: f"/projects/{pid}/sources/{b['id']}/preview"
                            for b in await dialogue.store.sources(actor, pid)}
        else:
            entry = await dialogue.store.run_entry(task.id)
            known_inputs = {b["logical"]: f"/conversations/{cid}/attachments/{b['id']}/preview"
                            for b in entry["body"]["selected"] if b["id"].startswith("att_")} if entry else {}
        recipe = manifest.get("recipe")
        sources = ({"csv": next(iter(manifest["lineage"]["input_versions"]))}
                   if recipe else manifest["pipeline"]["sources"])
        worksheets = manifest.get("pipeline", {}).get("worksheets", {})
        database_tables = manifest.get("pipeline", {}).get("database_tables", {})
        for alias, path in sources.items():
            version = manifest["lineage"]["input_versions"][path]
            source = {"id": "source:" + alias, "kind": "source", "name": Path(path).name,
                      "revision": version["revision"], "upstream": [],
                      "sample": manifest["output"].get("source_samples", {}).get(alias)}
            if worksheet := worksheets.get(alias):
                source.update(name=f"{source['name']} / {worksheet}", worksheet=worksheet)
            elif table := database_tables.get(alias):
                source.update(name=f"{source['name']} / {table}", database_table=table)
            elif path in known_inputs:
                latest = await dialogue.source_version(actor, path, foreground=True)
                if latest.seq == version["revision"]:
                    source["preview_url"] = known_inputs[path]
            result["nodes"].append(source)
        stats = {node["name"]: node for node in manifest["output"]["models"]}
        if recipe:
            node, = stats.values()
            result["recipe"] = recipe
            result["nodes"].append({"id": "model:column_counts", "name": "列频数", "kind": "fct",
                                    "row_count": node["row_count"], "sample": node.get("sample"),
                                    "upstream": ["source:csv"], "output": True})
        for model in (() if recipe else manifest["pipeline"]["models"]):
            node = stats[model["name"]]
            result["nodes"].append({"id": "model:" + model["name"], "name": model["name"], "kind": model["layer"],
                                    "sql": model["sql"], "row_count": node["row_count"], "sample": node.get("sample"),
                                    "upstream": node.get("upstream"), "output": model["name"] == manifest["pipeline"]["output_model"]})
        # Both the derived table and its upstream inputs must still be visible.
        await check_visible()
        return result

    return router
