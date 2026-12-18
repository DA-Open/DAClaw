"""One explicitly approved device-side write of an original verified result."""

from datetime import timedelta
from decimal import Decimal, InvalidOperation
from hashlib import sha256
import hmac
from pathlib import PurePosixPath
from secrets import token_urlsafe

from .contracts import IdempotencyConflict, InvalidRequest, InvalidTransition, NotFound, canonical_json, new_id
from .delivery.service import verified_result
from .device_labels import DEVICE_CREDENTIAL
from .dialogue import ANALYSIS_CAPABILITIES, CHAT_CAPABILITIES, message_ids
from .dialogue_presentation import redact_text, secret_field
from .results.checkers.analysis_evidence import ARCHIVE_QUERY_ERRORS, AnalysisEvidence
from .workspace_evidence import _live, text_digest
from .workspace_pages import PRIVATE_URI, consumed_snapshot

EXPORTS = "device_exports"
MAX_EXPORT_BYTES = 4 * 1024 * 1024
ACTION_TTL = timedelta(minutes=10)
WRITE_TTL = timedelta(seconds=30)
TERMINAL = frozenset({"written", "cancelled", "conflict", "not_written"})


def _clean_cell(value):
    if redact_text(value) != value:
        return False
    stripped = value.lstrip()
    if not stripped or stripped[0] not in "=+-@":
        return not value.startswith(("\t", "\r", "\n"))
    if stripped[0] in "+-":
        try:
            return Decimal(stripped).is_finite()
        except InvalidOperation:
            pass
    return False


class DeviceExports:
    def __init__(self, dialogue, devices, clock):
        self.dialogue, self.devices, self.clock = dialogue, devices, clock
        self.store = dialogue.store

    def configured(self):
        return self.devices is not None and any(flags.local_devices and flags.device_export
                                                for flags in self.dialogue.delivery.policy.features.values())

    def enabled(self, actor):
        flags = self.dialogue.delivery.policy.features.get(actor.scope_id)
        return bool(flags and flags.device_export and self.devices and self.devices.enabled(actor))

    def revisions_enabled(self, actor):
        flags = self.dialogue.delivery.policy.features.get(actor.scope_id)
        pages = getattr(self.dialogue, "workspace_pages", None)
        return bool(flags and flags.device_revision and self.enabled(actor) and pages and pages.enabled(actor))

    def require(self, actor):
        if not self.enabled(actor):
            raise NotFound("device export is unavailable")

    async def _verified_turn(self, actor, cid, mid, *, revision=False):
        self.require(actor)
        dialogue = self.dialogue
        conversation = await self.store.get("conversations", cid, actor)
        row = await dialogue.parent(actor, conversation, mid)
        if (conversation["kind"] != "project" or conversation["archived"] or row["kind"] != "turn"
                or not row["task_id"] or mid != message_ids(row)[1]
                or bool(row["body"].get("workspace_snapshot_id")) != revision):
            raise NotFound("exportable result not found")
        task = await dialogue.tasks.get(actor.scope_id, row["task_id"])
        await dialogue.check_task(actor, task)
        verification = await verified_result(dialogue.repos, task, task.result_ref)
        if task.actor_id != actor.actor_id or not verification:
            raise NotFound("exportable result not found")
        return conversation, task, verification, row

    async def _choices(self, actor, cid, mid):
        conversation, task, verification, _ = await self._verified_turn(actor, cid, mid)
        if task.capability_ref not in CHAT_CAPABILITIES | ANALYSIS_CAPABILITIES:
            return conversation, task, {}
        choices = {task.result_ref: None}
        if task.capability_ref in ANALYSIS_CAPABILITIES:
            refs = dict.fromkeys(ref for check in verification.checks if check.id == "report_numbers" and check.status == "passed"
                                 for ref in check.evidence_refs if ref.startswith("art_"))
            for ref in list(refs)[:16]:
                try:
                    record = await self.dialogue.repos.artifacts.get(actor.scope_id, ref)
                    if record.task_id == task.id and record.media_type == "application/json" and len(record.source_refs) == 1:
                        choices[record.source_refs[0]] = ref
                except NotFound:
                    continue
        return conversation, task, choices

    async def _representation(self, actor, task, artifact_id, query_ref):
        dialogue = self.dialogue
        artifact = await dialogue.repos.artifacts.get(actor.scope_id, artifact_id)
        if (artifact.task_id != task.id or artifact.uri == PRIVATE_URI or not 0 < artifact.size_bytes <= MAX_EXPORT_BYTES
                or not await dialogue.delivery.artifact_permitted(artifact, require_read_sources=query_ref is not None)):
            raise NotFound("exportable result not found")
        media = artifact.media_type.partition(";")[0]
        if artifact_id == task.result_ref and media in {"text/plain", "text/markdown"}:
            form, content_type = "txt", "text/plain"
        elif query_ref and media == "text/csv" and task.capability_ref in ANALYSIS_CAPABILITIES:
            reader = AnalysisEvidence(task, dialogue.delivery.artifacts, dialogue.repos.artifacts,
                                      await dialogue.repos.actions.list_for_task(task.id))
            try:
                table = await reader.table(query_ref)
            except ARCHIVE_QUERY_ERRORS:
                raise NotFound("verified export table is unavailable") from None
            if (table.record.csv_ref != artifact.id or any(secret_field(column) or not _clean_cell(column)
                                                         for column in table.columns)
                    or any(not _clean_cell(value) for row in table.rows for value in row)):
                raise NotFound("verified export table is unavailable")
            # A whole-table CSV includes columns the conversation may not
            # have quoted. Do not add prose to, or alter, its verified bytes.
            reader.use_columns(table.ref, table.columns)
            if reader.take_grain_review_refs():
                raise NotFound("口径待核：该表包含可能重复计入的汇总列，请核对后重新分析再导出。")
            form, content_type = "csv", "text/csv"
        else:
            raise NotFound("exportable result not found")
        data = (await dialogue.delivery.artifacts.read(artifact_id, actor)).content
        if form == "txt" and task.capability_ref in ANALYSIS_CAPABILITIES:
            data = (await dialogue.analysis_reply(task, data.decode("utf-8"))).encode("utf-8")
        if not 0 < len(data) <= MAX_EXPORT_BYTES or b"\0" in data:
            raise NotFound("exportable result not found")
        # CSV rows come from the verified table, excluding its header and embedded newlines.
        row_count = len(table.rows) if form == "csv" else len(data.decode("utf-8").splitlines())
        await dialogue.check_task(actor, task)
        return {"task_id": task.id, "artifact_id": artifact.id, "row_count": row_count, "source_hash": artifact.content_hash,
                "format": form, "media_type": content_type, "sha256": sha256(data).hexdigest(), "size_bytes": len(data)}, data

    async def choices(self, actor, cid, mid):
        _, task, choices = await self._choices(actor, cid, mid)
        offered = []
        for artifact_id, query in choices.items():
            try:
                source, _ = await self._representation(actor, task, artifact_id, query)
            except (NotFound, UnicodeError):
                continue
            offered.append(source)
        return offered

    async def _source(self, actor, cid, mid, artifact_id):
        conversation, task, choices = await self._choices(actor, cid, mid)
        if artifact_id not in choices:
            raise NotFound("exportable result not found")
        try:
            source, data = await self._representation(actor, task, artifact_id, choices[artifact_id])
        except UnicodeError:
            raise NotFound("exportable result not found") from None
        return conversation, source | {"message_id": mid}, data

    async def _revision_source(self, actor, cid, mid, binding_id, base_sha256):
        from .device_revision import (
            MAX_PATCH_BYTES, REVISION_INSTRUCTION, RevisionConflict, RevisionMatchConflict, apply_revision,
        )

        if not self.revisions_enabled(actor):
            raise NotFound("device revision is unavailable")
        conversation, task, _, entry = await self._verified_turn(actor, cid, mid, revision=True)
        if task.capability_ref not in CHAT_CAPABILITIES or not task.goal.startswith(REVISION_INSTRUCTION):
            raise NotFound("a verified project revision suggestion is unavailable")
        snapshot_id = entry["body"]["workspace_snapshot_id"]
        base, relative_path, digest, expires = await self.dialogue.workspace_pages.revision_base(task, snapshot_id, binding_id)
        if digest != base_sha256:
            raise IdempotencyConflict("the selected original differs from the task snapshot")
        artifact = await self.dialogue.repos.artifacts.get(actor.scope_id, task.result_ref)
        if (artifact.task_id != task.id or artifact.name != "reply" or artifact.uri != PRIVATE_URI
                or not 0 < artifact.size_bytes <= MAX_PATCH_BYTES):
            raise InvalidRequest("the project reply is not a bounded revision suggestion")
        try:
            proposal = (await self.dialogue.delivery.artifacts.read(artifact.id, actor)).content.decode("utf-8")
            if DEVICE_CREDENTIAL.search(proposal):
                raise RevisionConflict("The suggestion contains credential-like text.")
            data, _ = apply_revision(base, proposal)
        except RevisionMatchConflict as exc:
            raise InvalidTransition(str(exc)) from None
        except RevisionConflict as exc:
            raise InvalidRequest(str(exc)) from None
        except UnicodeError:
            raise InvalidRequest("the revision suggestion is not UTF-8") from None
        source = {
            "task_id": task.id, "message_id": mid, "artifact_id": artifact.id, "source_hash": artifact.content_hash,
            "snapshot_id": snapshot_id, "operation": "save_revision", "original_changed": False,
            "base_sha256": digest, "suggestion_sha256": text_digest(proposal),
            "sha256": sha256(data).hexdigest(), "size_bytes": len(data),
            "format": PurePosixPath(relative_path).suffix.lower()[1:], "media_type": "text/plain",
        }
        return conversation, source, data, proposal, expires

    async def _grant(self, tx, actor, authenticated, row):
        conversation = await tx.owned("conversations", row["conversation_id"], actor, lock=True)
        device = await tx.owned("local_devices", authenticated["id"], actor, lock=True)
        binding = await tx.owned("workspace_bindings", row["binding_id"], actor, lock=True)
        now = self.clock()
        if (conversation["archived"] or row["project_id"] != conversation["project_id"]
                or not _live(conversation, device, binding, now) or device["generation"] != authenticated["generation"]
                or (row.get("device_generation", device["generation"]), row.get("binding_generation", binding["generation"]))
                != (device["generation"], binding["generation"])):
            raise NotFound("device export authorization is unavailable")
        return device, binding

    @staticmethod
    def _same_device(row, device, request_hash):
        if row["device_id"] != device["id"] or row["device_generation"] != device["generation"]:
            raise NotFound("device export is unavailable")
        if not hmac.compare_digest(row["request_hash"], request_hash):
            raise IdempotencyConflict("export parameters changed")

    def _view(self, row, *, revoked=False, permit=False):
        status, now = row["status"], self.clock()
        if status == "writing" and (revoked or row["write_expires_at"] <= now):
            status = "unknown"
        if status in {"prepared", "approved"}:
            status = "revoked" if revoked else "expired" if row["deadline"] <= now else status
        data = row["source"] | {
            "export_id": row["id"], "project_id": row["project_id"], "conversation_id": row["conversation_id"],
            "binding_id": row["binding_id"], "directory_id": row["source"]["directory_id"],
            "destination_digest": row["destination_digest"], "request_hash": row["request_hash"],
            "status": status, "created_at": row["created_at"], "deadline": row["deadline"], "write_expires_at": row["write_expires_at"],
            "receipt": row["receipt"],
        }
        return data | ({"permit": row["permit"]} if permit else {})

    async def prepare(self, actor, authenticated, key, *, conversation_id, message_id, artifact_id, binding_id,
                      destination_digest):
        conversation, source, data = await self._source(actor, conversation_id, message_id, artifact_id)
        preview = redact_text(data.decode("utf-8")[:160])
        return await self._prepare(actor, authenticated, key, conversation, binding_id, destination_digest,
                                   source, {"preview": preview})

    async def report_copy(self, actor, authenticated, *, conversation_id, message_id, artifact_id, binding_id):
        conversation, source, data = await self._source(actor, conversation_id, message_id, artifact_id)
        if source["format"] != "txt":
            raise NotFound("没有可另存的核验报告。")
        entry = await self.store.run_entry(source["task_id"])
        if entry and (origin := entry["body"].get("order_refund_origin")):
            from .order_refunds import verified_method

            proof = await verified_method(self.dialogue, actor, conversation_id, origin["task_id"])
            caption = ["", "## 核算来源", f"- 原答复 `{message_id}`", f"- 核验产物 `{proof['verified_result_ref']}`"]
            for item in proof["inputs"]:
                role = "订单" if item["role"] == "orders" else "退款"
                caption.append(f"- {item['month']} {role}，来源 `{item['source_id']}`，版本 {item['revision']}")
            data = (data.decode("utf-8").rstrip() + "\n" + "\n".join(caption) + "\n").encode("utf-8")
        if not 0 < len(data) <= 64 * 1024:
            raise InvalidRequest("网页另存报告限 64 KiB，可使用原设备导出流程处理更大的文件。")
        scope = {"conversation_id": conversation_id, "project_id": conversation["project_id"], "binding_id": binding_id}
        async with self.store.transaction() as tx:
            await tx.lock_scope(actor.scope_id)
            device, binding = await self._grant(tx, actor, authenticated, scope)
            await self._stable_turn(tx, actor, source, conversation_id, binding_id=binding_id)
        return scope | {
            "message_id": message_id, "artifact_id": artifact_id, "directory_id": binding["directory_id"],
            "binding_generation": binding["generation"], "device_generation": device["generation"],
            "text": data.decode("utf-8"), "sha256": sha256(data).hexdigest(), "size_bytes": len(data),
        }

    async def prepare_revision(self, actor, authenticated, key, *, conversation_id, message_id, binding_id,
                               destination_digest, base_sha256):
        conversation, source, _, proposal, expires = await self._revision_source(
            actor, conversation_id, message_id, binding_id, base_sha256,
        )
        return await self._prepare(actor, authenticated, key, conversation, binding_id, destination_digest,
                                   source, {"proposal": proposal}, source_expires=expires)

    async def revision_preview(self, actor, authenticated, *, conversation_id, message_id, binding_id, base_sha256):
        conversation, source, _, proposal, expires = await self._revision_source(
            actor, conversation_id, message_id, binding_id, base_sha256,
        )
        scope = {"conversation_id": conversation_id, "project_id": conversation["project_id"], "binding_id": binding_id}
        async with self.store.transaction() as tx:
            await tx.lock_scope(actor.scope_id)
            device, binding = await self._grant(tx, actor, authenticated, scope)
            await self._stable_turn(tx, actor, source, conversation_id, binding_id=binding_id)
            deadline = min(expires, device["expires_at"], binding["expires_at"])
        return {
            **scope, "message_id": message_id, "directory_id": binding["directory_id"],
            "binding_generation": binding["generation"], "device_generation": device["generation"],
            "task_id": source["task_id"], "artifact_id": source["artifact_id"], "snapshot_id": source["snapshot_id"],
            "source_hash": source["source_hash"], "base_sha256": base_sha256,
            "suggestion_sha256": source["suggestion_sha256"], "sha256": source["sha256"],
            "size_bytes": source["size_bytes"], "proposal": proposal, "deadline": deadline,
        }

    async def _prepare(self, actor, authenticated, key, conversation, binding_id,
                       destination_digest, source, preview, *, source_expires=None):
        conversation_id = conversation["id"]
        async with self.store.transaction() as tx:
            await tx.lock_scope(actor.scope_id)
            scope = {"conversation_id": conversation_id, "project_id": conversation["project_id"], "binding_id": binding_id}
            device, binding = await self._grant(tx, actor, authenticated, scope)
            source["directory_id"] = binding["directory_id"]
            await self._stable_turn(tx, actor, source, conversation_id, binding_id=binding_id)
            # Preserve existing export and revision request hashes.
            identity = {k: v for k, v in source.items() if k != "row_count"}
            key_digest = text_digest(key)
            request_hash = text_digest(canonical_json([
                source.get("operation", "create-one-file"), actor.scope_id, actor.actor_id, scope, device["id"], device["generation"],
                binding["generation"], identity, destination_digest,
            ]))
            rows = await tx.rows(EXPORTS, {"device_id": device["id"], "conversation_id": conversation_id,
                                          "key_digest": key_digest}, limit=1)
            if rows:
                self._same_device(rows[0], device, request_hash)
                view = self._view(rows[0])
                return view | (preview if view["status"] in {"prepared", "approved"} else {})
            now = self.clock()
            row = await tx.insert(EXPORTS, scope | {
                "id": new_id("export"), "scope_id": actor.scope_id, "actor_id": actor.actor_id, "device_id": device["id"],
                "device_generation": device["generation"], "binding_generation": binding["generation"],
                "key_digest": key_digest, "request_hash": request_hash, "source": source,
                "destination_digest": destination_digest, "created_at": now,
                "deadline": min(now + ACTION_TTL, device["expires_at"], binding["expires_at"],
                                source_expires or now + ACTION_TTL),
                "status": "prepared", "permit": None, "write_expires_at": None, "receipt": None,
            })
            return self._view(row) | preview

    async def _stable_turn(self, tx, actor, source, cid, *, binding_id):
        # The source result is terminal; its Task and artifact are immutable.
        # Use the same durable dialogue entry and resources under the write gate.
        task_id = source["task_id"]
        run = await tx.get("runs", task_id)
        entry = await tx.get("entries", run["entry_id"]) if run else None
        if (not entry or entry["task_id"] != task_id or entry["conversation_id"] != cid
                or message_ids(entry)[1] != source["message_id"]):
            raise NotFound("exportable result not found")
        for pin in entry["body"]["sources"]:
            if not pin["id"].startswith("att_"):
                row = await tx.get("sources", pin["id"], lock=True)
                if not row or not row["active"]:
                    raise NotFound("exportable result not found")
        if evidence_id := entry["body"].get("workspace_evidence_id"):
            from .workspace_evidence import consumed_evidence
            conversation = await tx.owned("conversations", cid, actor)
            await consumed_evidence(tx, actor, conversation, evidence_id, task_id, self.clock(), lock=True)
        if snapshot_id := source.get("snapshot_id"):
            conversation = await tx.owned("conversations", cid, actor)
            if (not self.revisions_enabled(actor) or entry["position"] <= conversation["cleared"]
                    or entry["body"].get("workspace_snapshot_id") != snapshot_id):
                raise NotFound("device revision is unavailable")
            snapshot = await consumed_snapshot(tx, actor, conversation, snapshot_id, task_id, self.clock(), lock=True)
            if snapshot["binding_id"] != binding_id or snapshot["file_sha256"] != source["base_sha256"]:
                raise NotFound("the original revision snapshot is unavailable")

    async def _original(self, actor, row):
        source = row["source"]
        if source.get("operation") == "save_revision":
            _, current, data, _, _ = await self._revision_source(
                actor, row["conversation_id"], source["message_id"], row["binding_id"], source["base_sha256"],
            )
        else:
            _, current, data = await self._source(actor, row["conversation_id"], source["message_id"], source["artifact_id"])
        if "row_count" not in source:
            current.pop("row_count", None)
        if current != {k: v for k, v in row["source"].items() if k != "directory_id"}:
            raise InvalidTransition("the original export representation changed")
        return data

    async def _device_row(self, tx, actor, authenticated, export_id, request_hash, *, lock=False):
        self.require(actor)
        row = await tx.owned(EXPORTS, export_id, actor, lock=lock)
        self._same_device(row, authenticated, request_hash)
        # Mutating callers hold the same scope lock as device revocation.
        # Leave the row unlocked here; _grant takes it after the conversation,
        # in the same order as workspace pagination and evidence publication.
        device = await tx.owned("local_devices", authenticated["id"], actor)
        await self.devices._check_device(tx, device, self.clock())
        if device["generation"] != authenticated["generation"]:
            raise NotFound("device export is unavailable")
        return row

    async def decision(self, actor, authenticated, export_id, request_hash, decision):
        async with self.store.transaction() as tx:
            await tx.lock_scope(actor.scope_id)
            row = await self._device_row(tx, actor, authenticated, export_id, request_hash, lock=True)
            status = "approved" if decision == "approve" else "cancelled"
            if row["status"] == "cancelled" and status == "cancelled":
                return self._view(row)
            if row["status"] not in {"prepared", "approved"}:
                raise InvalidTransition("the export has already reached its write decision")
            if status == "approved":
                await self._grant(tx, actor, authenticated, row)
                await self._stable_turn(tx, actor, row["source"], row["conversation_id"], binding_id=row["binding_id"])
                if row["deadline"] <= self.clock():
                    raise InvalidTransition("the export authorization expired")
            if row["status"] != status:
                row = await tx.update(EXPORTS, export_id, {"status": status})
            return self._view(row)

    async def content(self, actor, authenticated, export_id, request_hash):
        async with self.store.transaction() as tx:
            before = await self._device_row(tx, actor, authenticated, export_id, request_hash)
            await self._grant(tx, actor, authenticated, before)
            if before["status"] != "approved":
                raise InvalidTransition("the device has not approved a download for this export")
        data = await self._original(actor, before)
        # Check the exact bytes for delivery outside the scope lock.
        digest = sha256(data).hexdigest()
        if digest != before["source"]["sha256"] or len(data) != before["source"]["size_bytes"]:
            raise InvalidTransition("the downloaded bytes differ from the approved export")
        async with self.store.transaction() as tx:
            await tx.lock_scope(actor.scope_id)
            row = await self._device_row(tx, actor, authenticated, export_id, request_hash, lock=True)
            await self._grant(tx, actor, authenticated, row)
            await self._stable_turn(tx, actor, row["source"], row["conversation_id"], binding_id=row["binding_id"])
            if row["source"]["sha256"] != digest or row["source"]["size_bytes"] != len(data):
                raise InvalidTransition("the approved export changed during the download")
            if row["status"] != "approved" or row["deadline"] <= self.clock():
                raise InvalidTransition("the download authorization has ended")
        return data, row["source"]

    async def begin(self, actor, authenticated, export_id, request_hash):
        async with self.store.transaction() as tx:
            before = await self._device_row(tx, actor, authenticated, export_id, request_hash)
        await self._original(actor, before)
        async with self.store.transaction() as tx:
            await tx.lock_scope(actor.scope_id)
            row = await self._device_row(tx, actor, authenticated, export_id, request_hash, lock=True)
            await self._grant(tx, actor, authenticated, row)
            await self._stable_turn(tx, actor, row["source"], row["conversation_id"], binding_id=row["binding_id"])
            now = self.clock()
            if row["status"] == "writing" and row["write_expires_at"] > now:
                return self._view(row, permit=True)
            if row["status"] != "approved" or row["deadline"] <= now:
                raise InvalidTransition("a new write is not authorized for this export")
            row = await tx.update(EXPORTS, export_id, {"status": "writing", "permit": token_urlsafe(32),
                                                       "write_expires_at": min(row["deadline"], now + WRITE_TTL)})
            return self._view(row, permit=True)

    async def receipt(self, actor, authenticated, export_id, request_hash, permit, outcome, sha256):
        async with self.store.transaction() as tx:
            await tx.lock_scope(actor.scope_id)
            row = await self._device_row(tx, actor, authenticated, export_id, request_hash, lock=True)
            # Receipt reconciliation grants no new read or write. The same
            # still-authenticated device may settle an already issued permit.
            if not row["permit"] or not hmac.compare_digest(row["permit"], permit):
                raise NotFound("device export permit is unavailable")
            if row["status"] in TERMINAL:
                if (row["receipt"]["outcome"], row["receipt"]["sha256"]) != (outcome, sha256):
                    raise IdempotencyConflict("the export already has a different completion receipt")
                return self._view(row)
            if (outcome == "written" and sha256 != row["source"]["sha256"]) or (outcome != "written" and sha256 is not None):
                raise InvalidRequest("the write receipt does not match the original export")
            if row["status"] not in {"writing", "unknown"}:
                raise InvalidTransition("the export has no issued write permit")
            receipt = {"outcome": outcome, "sha256": sha256, "reported_at": self.clock().isoformat()}
            if row["status"] == outcome and row["receipt"] is not None:
                return self._view(row)
            row = await tx.update(EXPORTS, export_id, {"status": outcome, "receipt": receipt})
            return self._view(row)

    async def status(self, actor, export_id, *, cid=None, authenticated=None, request_hash=None):
        self.require(actor)
        async with self.store.transaction() as tx:
            row = await tx.owned(EXPORTS, export_id, actor)
            if cid is not None and row["conversation_id"] != cid:
                raise NotFound("device export is unavailable")
            if authenticated is not None:
                self._same_device(row, authenticated, request_hash)
            if row["status"] in TERMINAL | {"unknown"}:
                return self._view(row)
            device = await tx.get("local_devices", row["device_id"])
            binding = await tx.get("workspace_bindings", row["binding_id"])
            conversation = await tx.get("conversations", row["conversation_id"])
            unavailable = (not device or not binding or not conversation or conversation["archived"]
                           or not _live(conversation, device, binding, self.clock())
                           or device["generation"] != row["device_generation"]
                           or binding["generation"] != row["binding_generation"])
            if row["source"].get("operation") == "save_revision":
                unavailable = unavailable or not self.revisions_enabled(actor)
        return self._view(row, revoked=unavailable)

    async def recovery_receipt(self, actor, cid, reply_id, export_id):
        self.require(actor)
        original = await self.store.get(EXPORTS, export_id, actor)
        if original["conversation_id"] != cid or original["source"]["message_id"] != reply_id:
            raise NotFound("device operation not found for this turn")
        operation = original["source"].get("operation", "export")
        revision = operation == "save_revision"
        if revision and not self.revisions_enabled(actor):
            raise NotFound("device revision is unavailable")
        _, task, _, _ = await self._verified_turn(actor, cid, reply_id, revision=revision)
        async with self.store.transaction() as tx:
            row = await tx.owned(EXPORTS, export_id, actor)
            if row["source"] != original["source"] or row["source"]["task_id"] != task.id:
                raise NotFound("device operation not found for this turn")
            device = await tx.owned("local_devices", row["device_id"], actor)
            binding = await tx.owned("workspace_bindings", row["binding_id"], actor)
            conversation = await tx.owned("conversations", cid, actor)
            if (conversation["archived"] or not _live(conversation, device, binding, self.clock())
                    or device["generation"] != row["device_generation"]
                    or binding["generation"] != row["binding_generation"]):
                raise NotFound("device operation is unavailable")
        view = self._view(row)
        receipt = view["receipt"]
        return {"operation_id": export_id, "kind": operation, "status": view["status"],
                "receipt_outcome": receipt["outcome"] if receipt else None,
                "receipt_recorded": receipt is not None, "deadline": view["deadline"],
                "local_file_current": None}
