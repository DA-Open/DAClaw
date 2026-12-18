"""Durable project questions that do not occupy a task until local submission."""

from datetime import datetime, timedelta
from hashlib import sha256

from .contracts import IdempotencyConflict, InvalidTransition, NotFound, canonical_json, new_id
from .workspace_evidence import _live, text_digest


WAITING_LOCAL = "waiting_local"
WAIT_ENTRY = "workspace_wait"
WAIT_TTL = timedelta(days=1)


def wait_view(row):
    wait = row["body"]["workspace_wait"]
    view = {"id": row["id"], "status": "submitted" if row["task_id"] else wait["status"],
            "expires_at": wait["expires_at"], "binding_id": wait["binding_id"], "alias": wait["alias"]}
    if planned := wait.get("planned"):
        view["planned"] = {"id": planned["rule_id"], "project_id": wait["project_id"]}
    return view


def message_receipt(row):
    entry_id, task_id = row["id"], row["task_id"]
    return {"message_id": f"{entry_id}:user", "reply_id": f"{entry_id}:assistant", "task_id": task_id,
            "events_url": f"/tasks/{task_id}/events" if task_id else None, "workspace_wait": wait_view(row)}


class WorkspaceWaits:
    def __init__(self, dialogue, evidence, clock):
        self.dialogue = dialogue
        self.store = dialogue.store
        self.evidence = evidence
        self.clock = clock

    def enabled(self, actor):
        flags = self.dialogue.delivery.policy.features.get(actor.scope_id)
        return bool(flags and flags.workspace_wait and self.evidence and self.evidence.enabled(actor))

    def configured(self):
        return self.evidence is not None and any(
            flags.local_devices and flags.workspace_evidence and flags.workspace_wait
            for flags in self.dialogue.delivery.policy.features.values()
        )

    def _require(self, actor):
        if not self.enabled(actor):
            raise NotFound("local workspace questions are unavailable")

    @staticmethod
    def _match_wait(row, conversation):
        if (not row or row["conversation_id"] != conversation["id"]
                or row["position"] <= conversation["cleared"] or not row["body"].get("workspace_wait")):
            raise NotFound("local workspace question not found")
        return row["body"]["workspace_wait"]

    async def _authorization(self, tx, actor, conversation, binding_id, *, lock):
        hint = await tx.owned("workspace_bindings", binding_id, actor)
        device = await tx.owned("local_devices", hint["device_id"], actor, lock=lock)
        binding = await tx.owned("workspace_bindings", binding_id, actor, lock=lock)
        if conversation["archived"] or not _live(conversation, device, binding, self.clock()):
            raise NotFound("local workspace binding is unavailable")
        return device, binding

    @staticmethod
    def _matches(wait, conversation, device, binding):
        return (wait["project_id"] == conversation["project_id"] and wait["device_id"] == device["id"]
                and wait["device_generation"] == device["generation"]
                and wait["binding_generation"] == binding["generation"])

    async def _set_status(self, tx, conversation, row, status):
        body = row["body"]
        return await tx.update("entries", row["id"], {
            "body": body | {"workspace_wait": body["workspace_wait"] | {"status": status}},
            "revision": await self.store.advance(tx, conversation, self.clock()),
        })

    async def _status(self, tx, actor, conversation, row):
        status = wait_view(row)["status"]
        if status != WAITING_LOCAL:
            return status
        wait = self._match_wait(row, conversation)
        if datetime.fromisoformat(wait["expires_at"]) <= self.clock():
            return "expired"
        try:
            self._require(actor)
            device, binding = await self._authorization(tx, actor, conversation, wait["binding_id"], lock=False)
            if (self._matches(wait, conversation, device, binding) and await self._planned_live(tx, actor, wait)
                    and not await self._later_turn(tx, conversation, row)):
                return status
        except NotFound:
            pass
        return "revoked"

    async def _refresh(self, tx, actor, conversation, row):
        status = await self._status(tx, actor, conversation, row)
        if status == wait_view(row)["status"]:
            return row
        return await self._set_status(tx, conversation, row, status)

    async def recovery_status(self, actor, conversation_id, wait_id):
        async with self.store.transaction() as tx:
            conversation = await tx.owned("conversations", conversation_id, actor)
            row = await tx.get("entries", wait_id)
            wait = self._match_wait(row, conversation)
            return {"wait_id": wait_id, "status": await self._status(tx, actor, conversation, row),
                    "expires_at": wait["expires_at"]}

    @staticmethod
    async def _later_turn(tx, conversation, row):
        # A legacy API can accept later messages while the placeholder is
        # unavailable. Do not insert a resumed task behind that newer history.
        return await tx.rows("entries", {"conversation_id": conversation["id"], "kind": "turn"},
                             gt={"position": row["position"]}, limit=1)

    async def ensure_no_wait(self, tx, actor, conversation):
        row = await tx.pending_workspace_wait(conversation["id"])
        if row and wait_view(await self._refresh(tx, actor, conversation, row))["status"] == WAITING_LOCAL:
            raise InvalidTransition("cancel or continue the pending local question before sending another message")

    async def revoke_pending(self, tx, conversation):
        row = await tx.pending_workspace_wait(conversation["id"])
        if row:
            await self._set_status(tx, conversation, row, "revoked")

    async def begin(self, actor, cid, key, text, binding_id):
        self._require(actor)
        request_hash = text_digest(canonical_json([text, "workspace_wait", binding_id]))
        async with self.store.transaction() as tx:
            conversation = await tx.owned("conversations", cid, actor, lock=True)
            existing = await tx.message_by_key(cid, key, preferred=WAIT_ENTRY)
            if existing:
                if existing["body"]["request_hash"] != request_hash:
                    raise IdempotencyConflict("message key already used with different input")
                return await self._refresh(tx, actor, conversation, existing)
            await self.ensure_no_wait(tx, actor, conversation)
            device, binding = await self._authorization(tx, actor, conversation, binding_id, lock=True)
            return await self.insert_wait(tx, conversation, key, text, request_hash, device, binding)

    async def insert_wait(self, tx, conversation, key, text, request_hash, device, binding, *, planned=None):
        now = self.clock()
        position = await self.store.advance(tx, conversation, now)
        expires = min(now + WAIT_TTL, binding["expires_at"], device["expires_at"])
        wait = {"binding_id": binding["id"], "binding_generation": binding["generation"],
                "device_id": device["id"], "device_generation": device["generation"],
                "project_id": conversation["project_id"], "alias": binding["alias"],
                "status": WAITING_LOCAL, "created_at": now.isoformat()}
        if planned is not None:
            expires = min(expires, datetime.fromisoformat(planned["due"]) + WAIT_TTL)
            wait["planned"] = planned
        body = {"text": text, "mode": "text", "reply_to": None, "sources": [], "notices": [], "selected": [],
                "request_hash": request_hash, "workspace_wait": wait | {"expires_at": expires.isoformat()}}
        return await tx.insert("entries", {
            "conversation_id": conversation["id"], "kind": WAIT_ENTRY, "key": key,
            "id": new_id("msg"), "position": position, "revision": position, "task_id": None,
            # The previous renderer can display the question without a task.
            "body": body, "projection": "unavailable",
        })

    async def _planned_live(self, tx, actor, wait):
        planned = wait.get("planned")
        if planned is None:
            return True
        schedules = self.dialogue.scheduled_tasks
        if schedules is None or not schedules.workspace_enabled(actor):
            return False
        try:
            rule = await tx.owned("scheduled_rules", planned["rule_id"], actor)
        except NotFound:
            return False
        return (rule["status"] in {"enabled", "completed"}
                and rule["updated_at"].isoformat() == planned["rule_revision"])

    async def get(self, actor, cid, wait_id, *, cancel=False):
        async with self.store.transaction() as tx:
            conversation = await tx.owned("conversations", cid, actor, lock=True)
            row = await tx.get("entries", wait_id)
            self._match_wait(row, conversation)
            row = await self._refresh(tx, actor, conversation, row)
            if cancel:
                if row["task_id"]:
                    raise InvalidTransition("the local question already has a task")
                if wait_view(row)["status"] == WAITING_LOCAL:
                    row = await self._set_status(tx, conversation, row, "cancelled")
            return row

    async def _device_target(self, tx, actor, authenticated, wait_id, *, lock):
        self._require(actor)
        hint = await tx.get("entries", wait_id)
        if not hint:
            raise NotFound("local workspace question not found")
        conversation = await tx.owned("conversations", hint["conversation_id"], actor, lock=lock)
        row = await tx.get("entries", wait_id)
        wait = self._match_wait(row, conversation)
        if wait["device_id"] != authenticated["id"]:
            raise NotFound("local workspace question not found")
        device, binding = await self._authorization(tx, actor, conversation, wait["binding_id"], lock=lock)
        if (not self._matches(wait, conversation, device, binding)
                or device["generation"] != authenticated["generation"]):
            raise NotFound("local workspace question not found")
        if not row["task_id"] and (
            wait["status"] != WAITING_LOCAL or datetime.fromisoformat(wait["expires_at"]) <= self.clock()
            or not await self._planned_live(tx, actor, wait) or await self._later_turn(tx, conversation, row)
        ):
            raise InvalidTransition("the local workspace question is no longer waiting")
        return conversation, row, device, binding

    async def detail(self, actor, authenticated, wait_id):
        async with self.store.transaction() as tx:
            conversation, row, _, binding = await self._device_target(tx, actor, authenticated, wait_id, lock=True)
            project = await tx.owned("projects", conversation["project_id"], actor)
            result = {"receipt": message_receipt(row), "project_id": project["id"], "project_name": project["name"],
                    "conversation_id": conversation["id"], "conversation_title": conversation["title"],
                    "binding_id": binding["id"], "directory_id": binding["directory_id"],
                    "alias": binding["alias"], "question": row["body"]["text"]}
            if planned := row["body"]["workspace_wait"].get("planned"):
                result["expected_file"] = {field: planned[field] for field in ("version", "sha256")}
            return result

    async def submit(self, actor, authenticated, wait_id, fragments, *, observed_version=None):
        async with self.store.transaction() as tx:
            conversation, row, _, _ = await self._device_target(tx, actor, authenticated, wait_id, lock=False)
            planned = row["body"]["workspace_wait"].get("planned")
            if planned:
                if (observed_version != planned["version"] or len(fragments) != 1
                        or fragments[0]["file_sha256"] != planned["sha256"] or fragments[0]["start_line"] != 1):
                    raise InvalidTransition("the planned file version no longer matches")
                # Whole UTF-8 input, optionally including its original BOM.
                raw = fragments[0]["text"].encode("utf-8")
                if planned["sha256"] not in {sha256(raw).hexdigest(), sha256(b"\xef\xbb\xbf" + raw).hexdigest()}:
                    raise InvalidTransition("the planned file bytes no longer match")
            elif observed_version is not None:
                raise InvalidTransition("only a confirmed planned question accepts a version")
        question_digest = text_digest(row["body"]["text"])
        cid = conversation["id"]
        task_key = "dialogue:" + text_digest(canonical_json([cid, row["key"]]))
        body = row["body"].copy()
        if planned and not row["task_id"]:
            gate = self.dialogue.scheduled_tasks.local_account_gate
            if gate is not None and await gate(actor):
                raise InvalidTransition("本机计划当前暂停，尚未提交给会话。")
        task = None if row["task_id"] else await self.dialogue.prepare(actor, conversation, task_key, body)
        async with self.store.transaction() as tx:
            if planned:
                await tx.lock_scope(actor.scope_id)
            conversation, row, device, binding = await self._device_target(tx, actor, authenticated, wait_id, lock=True)
            now = self.clock()
            # This server-only key is separate from the H3b-1 upload namespace.
            evidence_key = "\0workspace-wait:" + wait_id
            evidence = await self.evidence.stage(tx, conversation, device, binding, now, evidence_key,
                                                 question_digest, fragments)
            if row["task_id"]:
                if evidence["claimed_task_id"] != row["task_id"] or row["body"].get("workspace_evidence_id") != evidence["id"]:
                    raise InvalidTransition("the queued workspace question has no matching receipt")
                return row
            await self.evidence.claim(tx, actor, conversation, evidence["id"], evidence_key, task)
            await tx.create_task(task.model_copy(update={"trigger_ref": f"dialogue-position:{row['position']:020d}"}))
            await tx.insert("runs", {"task_id": task.id, "entry_id": wait_id})
            return await tx.update("entries", wait_id, {
                "kind": "turn", "task_id": task.id, "body": body | {
                    "workspace_evidence_id": evidence["id"],
                    "workspace_wait": body["workspace_wait"] | {"status": "submitted"},
                },
                "projection": "queued",
                "revision": await self.store.advance(tx, conversation, now),
            })
