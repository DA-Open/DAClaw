"""Owner-bound timeline transactions shared by the two storage engines."""
from asyncio import sleep
from contextlib import asynccontextmanager

from ..contracts import Actor, IdempotencyConflict, InvalidRequest, InvalidTransition, NotFound, TaskStatus, canonical_json, new_id
from .dialogue_sessions import DeletionBusy


class DialogueRepository:
    def __init__(self, engine):
        self.engine = engine

    @asynccontextmanager
    async def transaction(self):
        async with self.engine.transaction() as tx:
            yield tx

    async def get(self, name, key, actor):
        async with self.transaction() as tx:
            return await tx.owned(name, key, actor)

    async def listing(self, name, actor, *, before=None, limit=50, **filters):
        where = {"scope_id": actor.scope_id, "actor_id": actor.actor_id} | filters
        async with self.transaction() as tx:
            return await tx.recent(name, where, before, limit)

    async def create(self, name, actor, values, now):
        async with self.transaction() as tx:
            if values.get("project_id"):
                await tx.owned("projects", values["project_id"], actor, lock=True)
            prefix = "project" if name == "projects" else "conv"
            row = {"id": new_id(prefix), "scope_id": actor.scope_id, "actor_id": actor.actor_id,
                   "created_at": now, "pinned": False, "deleted_at": None} | values
            if name == "conversations":
                row |= {"sequence": 0, "seen": 0, "cleared": 0, "archived": False, "activity_at": now,
                        "summary_through": 0, "summary": {}}
            if values.get("kind") == "dara":
                return await tx.ensure_dara(row)
            return await tx.insert(name, row)

    async def lookup(self, table, key):
        async with self.transaction() as tx:
            return await tx.get(table, key)

    async def profile(self, actor, changes=None):
        async with self.transaction() as tx:
            return await tx.profile(actor, changes or {})

    async def pin(self, name, key, actor, pinned):
        async with self.transaction() as tx:
            row = await tx.owned(name, key, actor, lock=True)
            if row.get("kind") == "dara":
                raise InvalidTransition("Dara already has a permanent entry")
            return await tx.update(name, key, {"pinned": pinned})

    async def delete(self, name, key, actor, now):
        for delay in (0.01, 0.02, 0.04):
            try:
                return await self._delete(name, key, actor, now)
            except DeletionBusy:
                await sleep(delay)
        return await self._delete(name, key, actor, now)

    async def _delete(self, name, key, actor, now):
        async with self.transaction() as tx:
            await tx.owned(name, key, actor, include_deleted=True)
            await tx.lock_scope(actor.scope_id)
            row = await tx.owned(name, key, actor, lock=True, include_deleted=True)
            if row.get("kind") == "dara":
                raise InvalidTransition("Dara cannot be deleted")
            if name == "projects":
                conversations = await tx.rows("conversations", {"project_id": key}, order="id")
                sources = await tx.rows("sources", {"project_id": key}, order="id")
            else:
                conversations = [row]
                sources = []
            conversations = [await tx.owned("conversations", conv["id"], actor, lock=True, include_deleted=True)
                             for conv in conversations]
            ids = [conv["id"] for conv in conversations]
            subs = await tx.linked_subscriptions(actor, ids)
            # A Worker may already hold a task lock while waiting for a conversation lock.
            # Acquire all affected task locks without waiting, then make the changes together.
            tasks = await tx.deletion_tasks(actor, ids, [source["id"] for source in sources], [sub.id for sub in subs])
            for conversation in conversations:
                cid = conversation["id"]
                if conversation["deleted_at"] is None:
                    await tx.update("conversations", cid, {"pinned": False, "deleted_at": now, "summary": {}})
                for flow in await tx.rows("workflows", {"conversation_id": cid}, order="id"):
                    current = await tx.get("workflows", flow["id"], lock=True)
                    if current["phase"] in {"transforming", "analyzing"}:
                        await tx.update("workflows", flow["id"], {"phase": "cancelled", "error": "conversation_deleted"})
            if name == "projects" and row["deleted_at"] is None:
                await tx.update(name, key, {"pinned": False, "deleted_at": now})
            for source in sources:
                if source["active"]:
                    await tx.update("sources", source["id"], {"active": False})
            for task in tasks:
                await tx.cancel(task, now)
            for sub in subs:
                await tx.revoke(sub, now)

    async def recover_deletions(self, now):
        async with self.transaction() as tx:
            targets = await tx.unfinished_deletions(16)
        for name, key, scope, actor_id in targets:
            try:
                await self.delete(name, key, Actor(scope_id=scope, actor_id=actor_id), now)
            except DeletionBusy:
                # The same tombstone will remain eligible on the next scheduler tick.
                continue

    async def create_preview(self, actor, project_id, conversation_id, source_id, task):
        async with self.transaction() as tx:
            if conversation_id:
                conv = await tx.owned("conversations", conversation_id, actor, lock=True)
                attachment = await tx.get("attachments", source_id)
                if not attachment or (attachment["scope_id"], attachment["actor_id"]) != (actor.scope_id, actor.actor_id):
                    raise NotFound("preview source is unavailable")
                if attachment["target"] == "conversations":
                    if attachment["target_id"] != conv["id"] or attachment["cleared"] != conv["cleared"]:
                        raise NotFound("preview source is unavailable")
                elif attachment["target_id"] != conv["project_id"] or not await tx.rows("sources", {
                        "project_id": conv["project_id"], "path": attachment["logical"], "active": True}):
                    raise NotFound("preview source is unavailable")
            else:
                await tx.owned("projects", project_id, actor, lock=True)
                source = await tx.get("sources", source_id)
                if not source or source["project_id"] != project_id or not source["active"]:
                    raise NotFound("preview source is unavailable")
            return await tx.create_task(task, replay=True)

    async def sources(self, actor, project_id):
        async with self.transaction() as tx:
            await tx.owned("projects", project_id, actor)
            return await tx.rows("sources", {"project_id": project_id, "active": True}, order="id")

    async def add_source(self, actor, project_id, path):
        async with self.transaction() as tx:
            await tx.owned("projects", project_id, actor, lock=True)
            where = {"project_id": project_id, "path": path, "active": True}
            existing = await tx.rows("sources", where)
            return existing[0] if existing else await tx.insert("sources", where | {"id": new_id("source")})

    async def remove_source(self, actor, project_id, source_id):
        async with self.transaction() as tx:
            await tx.owned("projects", project_id, actor, lock=True)
            source = await tx.get("sources", source_id)
            if source is None or source["project_id"] != project_id:
                raise NotFound("project source not found")
            return await tx.update("sources", source_id, {"active": False})

    @staticmethod
    async def advance(tx, conversation, activity=None):
        changes = {"sequence": conversation["sequence"] + 1}
        if activity is not None:
            changes["activity_at"] = max(activity, conversation["activity_at"])
        updated = await tx.update("conversations", conversation["id"], changes)
        conversation.update(updated)
        return updated["sequence"]

    async def _bind_workflow_output(self, tx, conversation, row):
        # Called while the conversation is locked. The output must become visible
        # together with its exact-version analysis task, including after a restart.
        if "project_id" in row:
            project = conversation["project_id"]
            if row["project_id"] != project:
                raise NotFound("output project is unavailable")
            previous = await tx.rows("sources", {"project_id": project, "path": row["path"]})
            for source in previous:
                if source["active"]:
                    return source["id"]
            if previous:
                raise NotFound("the project binding for the published output was removed")
            return (await tx.insert("sources", row))["id"]
        if row["cleared"] != conversation["cleared"]:
            raise NotFound("conversation was cleared")
        if not await tx.get("attachments", row["id"]):
            await tx.insert("attachments", row)
        return row["id"]

    async def accept(self, actor, conversation_id, key, body, task, *, output_binding=None):
        async with self.transaction() as tx:
            if output_binding and "project_id" in output_binding:
                # Match the project-deletion lock order before locking its conversation.
                await tx.owned("projects", output_binding["project_id"], actor, lock=True)
            conversation = await tx.owned("conversations", conversation_id, actor, lock=True)
            where = {"conversation_id": conversation_id, "kind": "turn", "key": key}
            existing = await tx.rows("entries", where)
            if existing:
                if existing[0]["body"]["request_hash"] != body["request_hash"]:
                    raise IdempotencyConflict("message key already used with different input")
                return existing[0]
            if conversation["archived"]:
                raise InvalidTransition("conversation is archived")
            if body.get("workflow_parent"):
                flow = await tx.get("workflows", body["workflow_parent"], lock=True)
                if flow is None or flow["phase"] != "transforming":
                    raise InvalidTransition("workflow has already ended")
                selected, = body["selected"]
                bound = await self._bind_workflow_output(tx, conversation, output_binding)
                pin = selected | {"id": bound}
                body = body | {"selected": [pin], "sources": [pin if source["id"] == selected["id"] else source
                                                               for source in body["sources"]]}
                await tx.update("workflows", flow["id"], {"phase": "analyzing", "source_id": pin["id"],
                                "version_event": pin["event"], "analysis_task_id": task.id})
            await self._check_inputs(tx, conversation, body)
            revision = await self.advance(tx, conversation, task.created_at)
            number = revision
            if "workflow" in body:
                # Reserve the adjacent timeline position for the later analysis.
                await self.advance(tx, conversation)
            elif body.get("workflow_parent"):
                run = await tx.get("runs", body["workflow_parent"])
                parent = await tx.get("entries", run["entry_id"])
                number = parent["position"] + 1
            entry = await tx.insert("entries", where | {
                "id": new_id("msg"), "position": number, "revision": revision,
                "task_id": task.id, "body": body, "projection": "queued"})
            await tx.create_task(task.model_copy(update={"trigger_ref": f"dialogue-position:{number:020d}"}))
            await tx.insert("runs", {"task_id": task.id, "entry_id": entry["id"]})
            if "workflow" in body:
                await tx.insert("workflows", {
                    "id": task.id, "scope_id": actor.scope_id, "actor_id": actor.actor_id,
                    "conversation_id": conversation_id, "transform_task_id": task.id,
                    "analysis_goal": body["workflow"]["goal"], "phase": "transforming",
                    "analysis_task_id": None, "source_id": None, "version_event": None, "error": None})
            return entry

    async def retry(self, actor, conversation_id, entry_id, key, task):
        async with self.transaction() as tx:
            conversation = await tx.owned("conversations", conversation_id, actor, lock=True)
            entry = await tx.get("entries", entry_id)
            if (not entry or entry["conversation_id"] != conversation_id
                    or entry["kind"] != "turn" or entry["position"] <= conversation["cleared"]):
                raise NotFound("message not found")
            if entry["body"].get("workflow") or entry["body"].get("workflow_parent"):
                raise InvalidTransition("restart the two-stage workflow with a new request key")
            recorded = entry["body"].get("retry_keys", {})
            if key in recorded:
                return entry | {"task_id": recorded[key]}
            if conversation["archived"] or await tx.rows("entries", {"conversation_id": conversation_id, "kind": "turn"},
                                                        gt={"position": entry["position"]}, limit=1):
                raise InvalidTransition("only the last turn of an active conversation may be retried")
            previous = await tx.task(actor.scope_id, entry["task_id"])
            if previous.status not in {"failed", "cancelled"}:
                raise InvalidTransition("the turn has no failed or cancelled run")
            if task.goal != entry["body"]["text"]:
                raise InvalidTransition("the turn changed while retrying; retry with the latest text")
            await self._check_inputs(tx, conversation, entry["body"])
            await tx.create_task(task.model_copy(update={"trigger_ref": f"dialogue-position:{entry['position']:020d}"}))
            await tx.insert("runs", {"task_id": task.id, "entry_id": entry_id})
            revision = await self.advance(tx, conversation)
            body = entry["body"] | {"retry_keys": recorded | {key: task.id}}
            return await tx.update("entries", entry_id,
                                   {"task_id": task.id, "body": body, "revision": revision, "projection": "queued"})

    async def supplement(self, actor, cid, entry_id, key, text, now):
        async with self.transaction() as tx:
            await tx.owned("conversations", cid, actor)
            entry = await tx.get("entries", entry_id)
            if not entry or entry["conversation_id"] != cid or entry["kind"] != "turn":
                raise NotFound("message not found")
            task = await tx.task(actor.scope_id, entry["task_id"], lock=True)
            conv = await tx.owned("conversations", cid, actor, lock=True)
            entry = await tx.get("entries", entry_id)
            if entry["position"] <= conv["cleared"]:
                raise NotFound("message not found")
            additions = entry["body"].get("supplements", {})
            if key in additions:
                receipt = additions[key]
                if receipt["text"] != text:
                    raise IdempotencyConflict("supplement key already used with different input")
                return entry | {"revision": receipt["revision"], "task_id": receipt["task_id"]}
            if (conv["archived"] or entry["task_id"] != task.id or task.status != TaskStatus.QUEUED
                    or task.lease_epoch or entry["body"].get("retry_keys")):
                raise InvalidTransition("本轮输入已冻结，或会话不可用。可将草稿作为下一轮排队。")
            if await tx.rows("entries", {"conversation_id": cid, "kind": "turn"},
                             gt={"position": entry["position"]}, limit=1):
                raise InvalidTransition("已有更新的回合。请保留草稿并选择排队。")
            goal = entry["body"]["text"] + "\n\n" + text
            if len(goal) > 8000:
                raise InvalidRequest("本轮合并后的文本超过 8000 字符。")
            await self._check_inputs(tx, conv, entry["body"])
            revision = await self.advance(tx, conv, now)
            await tx.edit_goal(task, goal, now)
            receipt = {"text": text, "revision": revision, "task_id": task.id}
            body = entry["body"] | {"text": goal, "supplements": additions | {key: receipt}}
            return await tx.update("entries", entry_id, {"revision": revision, "body": body})

    async def _check_inputs(self, tx, conversation, body):
        if body.get("reply_to"):
            parent = await tx.get("entries", body["reply_to"].partition(":")[0])
            if not parent or parent["conversation_id"] != conversation["id"] or parent["position"] <= conversation["cleared"]:
                raise NotFound("reply target is unavailable")
        attachments = {s["id"] for s in body["sources"] if s["id"].startswith("att_")}
        for aid in sorted(attachments | set(body.get("attachments", []))):
            file = await tx.get("attachments", aid, lock=True)
            if not file or not file["ready"] or (file["scope_id"], file["actor_id"]) != (conversation["scope_id"], conversation["actor_id"]):
                raise NotFound("attachment is unavailable")
            if file["target"] == "conversations":
                if file["target_id"] != conversation["id"] or file["cleared"] != conversation["cleared"]:
                    raise NotFound("attachment is unavailable")
            elif file["target_id"] != conversation["project_id"] or not await tx.rows("sources", {
                    "project_id": conversation["project_id"], "path": file["logical"], "active": True}):
                raise NotFound("attachment is unavailable")
        for source in sorted(body["sources"], key=lambda pin: pin["id"]):
            if source["id"] in attachments:
                continue
            row = await tx.get("sources", source["id"], lock=True)
            if not row or not row["active"] or row["project_id"] != conversation["project_id"]:
                raise NotFound("project source is unavailable")

    async def run_entry(self, task_id):
        async with self.transaction() as tx:
            run = await tx.get("runs", task_id)
            return await tx.get("entries", run["entry_id"]) if run else None

    async def remember_context_refs(self, actor, task, refs):
        async with self.transaction() as tx:
            conv = await tx.owned("conversations", task.conversation_id, actor, lock=True)
            run = await tx.get("runs", task.id)
            entry = await tx.get("entries", run["entry_id"])
            if entry["task_id"] != task.id or entry["position"] <= conv["cleared"]:
                raise NotFound("dialogue result is unavailable")
            body = entry["body"]
            await tx.update("entries", entry["id"], {"body": body | {
                "personal_refs": sorted(set(body.get("personal_refs", ())) | set(refs))}})

    async def queue_position(self, conversation_id, position):
        async with self.transaction() as tx:
            return 1 + await tx.turns_ahead(conversation_id, position)

    async def refresh(self, actor, cid, updates, notices, now):
        """Compare the prior revision before publishing a changed projection."""
        async with self.transaction() as tx:
            conversation = await tx.owned("conversations", cid, actor, lock=True)
            existing = {row["key"]: row for row in await tx.rows("entries", {"conversation_id": cid, "kind": "notice"})}
            for key, body in notices.items():
                if key in existing:
                    continue
                number = await self.advance(tx, conversation, now)
                await tx.insert("entries", {"id": new_id("msg"), "conversation_id": cid, "position": number,
                    "revision": number, "kind": "notice", "key": key, "task_id": None,
                    "body": {}, "projection": canonical_json(body)})
            for row, projection in updates:
                if row["projection"] == projection:
                    continue
                current = await tx.get("entries", row["id"])
                if current["revision"] != row["revision"] or current["position"] <= conversation["cleared"]:
                    continue
                revision = await self.advance(tx, conversation)
                await tx.update("entries", row["id"], {"revision": revision, "projection": projection})

    async def refresh_rows(self, actor, cid):
        async with self.transaction() as tx:
            conv = await tx.owned("conversations", cid, actor)
            return await tx.refresh_rows(conv)

    async def page(self, actor, cid, *, before=None, after=None, limit=50):
        async with self.transaction() as tx:
            conversation = await tx.owned("conversations", cid, actor, lock=True)
            order = "revision" if after is not None else "position"
            scope = {"conversation_id": cid}
            if after is not None:
                scope_gt = {"revision": max(after, conversation["cleared"]), "position": conversation["cleared"]}
            else:
                scope_gt = {"position": conversation["cleared"]}
            rows = await tx.rows("entries", scope, order=order, descending=after is None,
                                 gt=scope_gt, lt={"position": before} if before else None, limit=limit + 1)
            return conversation, rows

    async def mark(self, actor, cid, *, seen=None, clear=False, archived=None):
        async with self.transaction() as tx:
            conversation = await tx.owned("conversations", cid, actor, lock=True)
            changes = {}
            if archived is not None:
                if conversation["kind"] == "dara":
                    raise InvalidTransition("Dara cannot be archived")
                changes["archived"] = archived
            if seen is not None:
                changes["seen"] = max(conversation["seen"], min(seen, conversation["sequence"]))
            if clear:
                if conversation["kind"] != "dara":
                    raise InvalidTransition("only Dara has a clear-history operation")
                changes["cleared"] = await self.advance(tx, conversation)
                changes["seen"] = changes["cleared"]
                changes["summary_through"] = changes["cleared"]
                changes["summary"] = {}
            return await tx.update("conversations", cid, changes)

    async def summary_batch(self, actor, conversation, cutoff):
        async with self.transaction() as tx:
            return await tx.rows("entries", {"conversation_id": conversation["id"], "kind": "turn"},
                gt={"position": max(conversation["summary_through"], conversation["cleared"])},
                lt={"position": cutoff}, order="position", limit=64)

    async def save_summary(self, actor, conversation, through, summary):
        async with self.transaction() as tx:
            fresh = await tx.owned("conversations", conversation["id"], actor, lock=True)
            if fresh["cleared"] != conversation["cleared"]:
                raise NotFound("dialogue history was cleared")
            if fresh["summary_through"] == conversation["summary_through"]:
                fresh = await tx.update("conversations", fresh["id"], {"summary_through": through, "summary": summary})
            return fresh["summary"]

    async def search(self, actor, cid, text, *, before=None, limit=25):
        async with self.transaction() as tx:
            conv = await tx.owned("conversations", cid, actor)
            return conv, await tx.search(conv, text, before, limit)

    async def unseen(self, actor, cid):
        async with self.transaction() as tx:
            conv = await tx.owned("conversations", cid, actor)
            return await tx.unseen(conv)
