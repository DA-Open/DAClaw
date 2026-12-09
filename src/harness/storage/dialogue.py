"""Owner-bound timeline transactions shared by the two storage engines."""
from contextlib import asynccontextmanager

from ..contracts import IdempotencyConflict, InvalidTransition, NotFound, canonical_json, new_id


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
                   "created_at": now} | values
            if name == "conversations":
                row |= {"sequence": 0, "seen": 0, "cleared": 0, "archived": False, "activity_at": now,
                        "summary_through": 0, "summary": {}}
            if values.get("kind") == "dara":
                return await tx.ensure_dara(row)
            return await tx.insert(name, row)

    async def lookup(self, table, key):
        async with self.transaction() as tx:
            return await tx.get(table, key)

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

    async def accept(self, actor, conversation_id, key, body, task):
        async with self.transaction() as tx:
            conversation = await tx.owned("conversations", conversation_id, actor, lock=True)
            where = {"conversation_id": conversation_id, "kind": "turn", "key": key}
            existing = await tx.rows("entries", where)
            if existing:
                if existing[0]["body"]["request_hash"] != body["request_hash"]:
                    raise IdempotencyConflict("message key already used with different input")
                return existing[0]
            if conversation["archived"]:
                raise InvalidTransition("conversation is archived")
            await self._check_inputs(tx, conversation, body)
            number = await self.advance(tx, conversation, task.created_at)
            entry = await tx.insert("entries", where | {
                "id": new_id("msg"), "position": number, "revision": number,
                "task_id": task.id, "body": body, "projection": "queued"})
            await tx.create_task(task.model_copy(update={"trigger_ref": f"dialogue-position:{number:020d}"}))
            await tx.insert("runs", {"task_id": task.id, "entry_id": entry["id"]})
            return entry

    async def retry(self, actor, conversation_id, entry_id, key, task):
        async with self.transaction() as tx:
            conversation = await tx.owned("conversations", conversation_id, actor, lock=True)
            entry = await tx.get("entries", entry_id)
            if (not entry or entry["conversation_id"] != conversation_id
                    or entry["kind"] != "turn" or entry["position"] <= conversation["cleared"]):
                raise NotFound("message not found")
            recorded = entry["body"].get("retry_keys", {})
            if key in recorded:
                return entry | {"task_id": recorded[key]}
            if conversation["archived"] or await tx.rows("entries", {"conversation_id": conversation_id, "kind": "turn"},
                                                        gt={"position": entry["position"]}, limit=1):
                raise InvalidTransition("only the last turn of an active conversation may be retried")
            previous = await tx.task(actor.scope_id, entry["task_id"])
            if previous.status not in {"failed", "cancelled"}:
                raise InvalidTransition("the turn has no failed or cancelled run")
            await self._check_inputs(tx, conversation, entry["body"])
            await tx.create_task(task.model_copy(update={"trigger_ref": f"dialogue-position:{entry['position']:020d}"}))
            await tx.insert("runs", {"task_id": task.id, "entry_id": entry_id})
            revision = await self.advance(tx, conversation)
            body = entry["body"] | {"retry_keys": recorded | {key: task.id}}
            return await tx.update("entries", entry_id,
                                   {"task_id": task.id, "body": body, "revision": revision, "projection": "queued"})

    async def _check_inputs(self, tx, conversation, body):
        if body.get("reply_to"):
            parent = await tx.get("entries", body["reply_to"].partition(":")[0])
            if not parent or parent["conversation_id"] != conversation["id"] or parent["position"] <= conversation["cleared"]:
                raise NotFound("reply target is unavailable")
        if body["sources"]:
            await tx.get("projects", conversation["project_id"], lock=True)
        for source in body["sources"]:
            row = await tx.get("sources", source["id"])
            if not row or not row["active"] or row["project_id"] != conversation["project_id"]:
                raise NotFound("project source is unavailable")

    async def run_entry(self, task_id):
        async with self.transaction() as tx:
            run = await tx.get("runs", task_id)
            return await tx.get("entries", run["entry_id"]) if run else None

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
