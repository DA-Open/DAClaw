"""Durable continuation of a verified transformation into a project analysis."""
import logging
from pathlib import Path

from . import dialogue_attachments as uploads
from .contracts import Actor, IdempotencyConflict, InvalidRequest, InvalidTransition, NotFound, TaskStatus, new_id
from .dialogue import digest, message_ids


logger = logging.getLogger(__name__)


class DataWorkflows:
    def __init__(self, dialogue):
        self.dialogue, self.store = dialogue, dialogue.store
        self._after = None

    async def start(self, actor, cid, key, source_ids, transform, analysis, transform_skills, analysis_skills, attachment_ids):
        from .dialogue_skills import skill_selection

        conversation = await self.store.get("conversations", cid, actor)
        for aid in attachment_ids:
            file = await uploads.visible(self.dialogue, actor, conversation, aid)
            if file["media"] != "table":
                raise InvalidRequest("a data workflow requires a tabular attachment")
        continuation = {"goal": analysis, "skills": skill_selection(analysis_skills, "analysis")}
        row = await self.dialogue.submit(actor, cid, key, transform, "transform", source_ids, None,
                                         skills=transform_skills, workflow=continuation, attachment_ids=attachment_ids)
        return await self.status(actor, cid, row["task_id"])

    async def status(self, actor, cid, flow_id):
        await self.store.get("conversations", cid, actor)
        row = await self.store.get("workflows", flow_id, actor)
        if row["conversation_id"] != cid:
            raise NotFound("workflow not found")
        task = await self.dialogue.tasks.get(actor.scope_id, row["transform_task_id"])
        await self.dialogue.check_task(actor, task)
        result = {"id": row["id"], "phase": row["phase"], "transform_task_id": task.id,
                  "transform_status": task.status, "transform_result_ref": task.result_ref,
                  "analysis_task_id": row["analysis_task_id"], "source_id": row["source_id"],
                  "version_event": row["version_event"], "error": row["error"]}
        if row["source_id"] and row["source_id"].startswith("att_"):
            result.update(attachment_id=row["source_id"], source_id=None)
        if result["analysis_task_id"]:
            child = await self.dialogue.tasks.get(actor.scope_id, result["analysis_task_id"])
            await self.dialogue.check_task(actor, child)
            result.update(analysis_status=child.status, analysis_result_ref=child.result_ref)
            if child.status.terminal:
                result["phase"] = child.status
        elif task.status.terminal and task.status != TaskStatus.SUCCEEDED:
            result["phase"] = task.status
        return result

    async def advance_ready(self):
        async with self.store.transaction() as tx:
            rows = await tx.finished_transforms(50, self._after)
        # Cycle past transiently failing rows even when more than one page is ready.
        self._after = rows[-1]["id"] if len(rows) == 50 else None
        for row in rows:
            try:
                await self._advance(row)
            except Exception:
                logger.exception("Could not advance data workflow %s; will retry", row["id"])

    async def _advance(self, row):
        actor = Actor(actor_id=row["actor_id"], scope_id=row["scope_id"])
        try:
            task = await self.dialogue.tasks.get(actor.scope_id, row["transform_task_id"])
            if task.status != TaskStatus.SUCCEEDED:
                updates = {"phase": task.status.value, "error": "upstream_transform_" + task.status.value}
            else:
                updates = await self.continue_analysis(actor, task, row)
        except (IdempotencyConflict, InvalidRequest, InvalidTransition, NotFound, PermissionError) as exc:
            updates = {"phase": "failed", "error": str(exc)}
        async with self.store.transaction() as tx:
            latest = await tx.get("workflows", row["id"], lock=True)
            if latest["phase"] == "transforming":
                await tx.update("workflows", row["id"], updates)

    async def continue_analysis(self, actor, task, flow):
        cid = flow["conversation_id"]
        conversation = await self.store.get("conversations", cid, actor)
        await self.dialogue.check_task(actor, task)
        parent = await self.store.run_entry(task.id)
        key = "workflow-analysis:" + task.id
        # A prior scheduler may have committed the child just before a restart.
        async with self.store.transaction() as tx:
            children = await tx.rows("entries", {"conversation_id": cid, "kind": "turn", "key": key})
        if children:
            child = children[0]
            if child["body"].get("workflow_parent") != task.id:
                raise InvalidTransition("workflow continuation key is already in use")
        else:
            try:
                receipt = await self.dialogue.transform._verified_receipt(task, task.result_ref, active_attempt=False)
            except ValueError as exc:
                raise InvalidTransition("the verified transformation receipt is unavailable") from exc
            logical = receipt.subject_ref
            event = await self.dialogue.source_version(actor, logical)
            if (event.payload.get("lineage", {}).get("run_key") != receipt.payload["lineage"]["run_key"]
                    or event.payload["sha256"] != receipt.payload["output"]["sha256"]):
                raise InvalidTransition("the published transformation has been superseded")
            if await self.dialogue.delivery.transform_status(actor.scope_id, [logical]):
                raise InvalidTransition("the selected source has an unresolved upstream transformation")
            private = any(pin["id"].startswith("att_") for pin in parent["body"]["selected"])
            output = self.output_binding(actor, conversation, event, task, private)
            pin = {"id": output["id"], "physical": event.payload["version_path"], "logical": logical,
                   "event": event.id, "revision": event.seq}
            body = {"text": flow["analysis_goal"], "reply_to": message_ids(parent)[-1], "mode": "analysis",
                    "selected": [pin], "sources": [*parent["body"]["sources"], pin],
                    "notices": parent["body"]["notices"], "workflow_parent": task.id,
                    "request_hash": digest(["analysis of published version", task.id, event.id])}
            selection = parent["body"]["workflow"]["skills"]
            if selection is not None:
                body["skills"] = selection
            analysis = await self.dialogue.prepare(actor, conversation, "dialogue:" + digest([cid, key]), body)
            child = await self.store.accept(actor, cid, key, body, analysis, output_binding=output)
        pin, = child["body"]["selected"]
        return {"phase": "analyzing", "source_id": pin["id"], "version_event": pin["event"],
                "analysis_task_id": child["task_id"]}

    @staticmethod
    def output_binding(actor, conversation, event, task, private):
        if conversation["project_id"] and not private:
            return {"id": new_id("source"), "project_id": conversation["project_id"],
                    "path": event.subject_ref, "active": True}
        aid = "att_" + digest(["derived", task.id, event.id])
        return {"id": aid, "scope_id": actor.scope_id, "actor_id": actor.actor_id, "ready": True,
                "target": "conversations", "target_id": conversation["id"], "cleared": conversation["cleared"],
                "media": "table", "name": Path(event.subject_ref).name, "logical": event.subject_ref,
                "physical": event.payload["version_path"], "event": event.id, "revision": event.seq,
                "digest": event.payload["sha256"], "size": event.payload["size_bytes"]}
