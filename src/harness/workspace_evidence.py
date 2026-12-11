"""Short, private device evidence that one project turn can claim."""

from datetime import timedelta
from hashlib import sha256

from .contracts import IdempotencyConflict, NotFound, canonical_json, new_id
from .local_devices import _owner


DRAFT_TTL = timedelta(minutes=5)
WORKSPACE_DATA_KIND = "workspace_evidence"


def text_digest(text: str) -> str:
    return sha256(text.encode("utf-8")).hexdigest()


def _ownership(row):
    return row["scope_id"], row["actor_id"], row["project_id"]


def _live(conversation, device, binding, now):
    return (conversation["kind"] == "project" and conversation["deleted_at"] is None
            and _ownership(conversation) == _ownership(device) == _ownership(binding)
            and binding["device_id"] == device["id"]
            and binding["status"] == "active" and binding["expires_at"] > now
            and device["revoked_at"] is None and device["expires_at"] > now)


def consumed_evidence_matches(row, conversation, device, binding, task_id, now):
    """Use the same durable identity rules for memory, SQL publication and reads."""
    return (row and device and binding and _live(conversation, device, binding, now)
            and _ownership(row) == _ownership(conversation)
            and row["conversation_id"] == conversation["id"]
            and row["binding_id"] == binding["id"] and row["device_id"] == device["id"]
            and row["binding_generation"] == binding["generation"]
            and row["device_generation"] == device["generation"]
            and row["claimed_task_id"] is not None and (task_id is None or row["claimed_task_id"] == task_id)
            and row["content_expires_at"] is not None and row["content_expires_at"] > now
            and bool(row["fragments"]))


async def consumed_evidence(tx, actor, conversation, evidence_id, task_id, now, *, lock=False):
    row = await tx.owned("workspace_evidence", evidence_id, actor)
    # Mutating enrollment paths also take the device before its binding.
    device = await tx.get("local_devices", row["device_id"], lock=lock)
    binding = await tx.get("workspace_bindings", row["binding_id"], lock=lock)
    if not consumed_evidence_matches(row, conversation, device, binding, task_id, now):
        raise NotFound("workspace evidence is unavailable")
    return row


class WorkspaceEvidence:
    def __init__(self, devices):
        self.devices = devices
        self.store = devices.store
        self.clock = devices.clock

    def enabled(self, actor):
        flags = self.devices.policy.features.get(actor.scope_id)
        return bool(flags and flags.workspace_evidence and self.devices.enabled(actor))

    def _require(self, actor):
        if not self.enabled(actor):
            raise NotFound("workspace evidence is unavailable")

    async def _target(self, tx, authenticated, binding_id, conversation_id, *, lock):
        identity = await tx.get("local_devices", authenticated["id"])
        if identity is None:
            raise NotFound("workspace evidence is unavailable")
        actor = _owner(identity)
        self._require(actor)
        conversation = await tx.owned("conversations", conversation_id, actor, lock=lock)
        device = await tx.owned("local_devices", identity["id"], actor, lock=lock)
        binding = await tx.owned("workspace_bindings", binding_id, actor, lock=lock)
        now = self.clock()
        if (not _live(conversation, device, binding, now) or conversation["archived"]
                or device["generation"] != authenticated["generation"]):
            raise NotFound("workspace evidence is unavailable")
        return conversation, device, binding, now

    @staticmethod
    async def _prior(tx, where):
        rows = await tx.rows("workspace_evidence", where)
        return rows[0] if rows else None

    @staticmethod
    def _require_replay(row, device, binding, now):
        if (row["content_expires_at"] is None or row["content_expires_at"] <= now
                or not row["fragments"]
                or row["binding_generation"] != binding["generation"]
                or row["device_generation"] != device["generation"]):
            raise NotFound("workspace evidence is unavailable")

    async def check(self, authenticated, binding_id, conversation_id, *, key=None, question_sha256=None):
        async with self.store.transaction() as tx:
            _, device, binding, now = await self._target(tx, authenticated, binding_id, conversation_id, lock=key is not None)
            result = {"binding_id": binding_id, "directory_id": binding["directory_id"],
                      "project_id": binding["project_id"], "conversation_id": conversation_id,
                      "generation": binding["generation"], "expires_at": min(device["expires_at"], binding["expires_at"])}
            if key is not None:
                prior = await self._prior(tx, {"device_id": device["id"], "conversation_id": conversation_id,
                                               "key_digest": text_digest(key)})
                if prior:
                    if prior["binding_id"] != binding_id or prior["question_sha256"] != question_sha256:
                        raise IdempotencyConflict("workspace evidence key already used with different input")
                    self._require_replay(prior, device, binding, now)
                    result["evidence_id"] = prior["id"]
        return result

    async def upload(self, authenticated, key, *, binding_id, conversation_id, expected_generation,
                     question_sha256, fragments):
        async with self.store.transaction() as tx:
            conv, device, binding, now = await self._target(tx, authenticated, binding_id, conversation_id, lock=True)
            if expected_generation != binding["generation"]:
                raise IdempotencyConflict("workspace binding generation changed")
            row = await self.stage(tx, conv, device, binding, now, key, question_sha256, fragments)
        return {"evidence_id": row["id"], "expires_at": row["draft_expires_at"]}

    async def stage(self, tx, conversation, device, binding, now, key, question_sha256, fragments):
        """Stage a bounded excerpt after the caller has locked and verified the target."""
        key_digest = text_digest(key)
        fingerprint = text_digest(canonical_json([binding["id"], binding["generation"], question_sha256, fragments]))
        where = {"device_id": device["id"], "conversation_id": conversation["id"], "key_digest": key_digest}
        row = await self._prior(tx, where)
        if row:
            if row["fingerprint"] != fingerprint:
                raise IdempotencyConflict("workspace evidence key already used with different input")
            self._require_replay(row, device, binding, now)
            return row
        expires_at = min(now + DRAFT_TTL, device["expires_at"], binding["expires_at"])
        return await tx.insert("workspace_evidence", where | {
            "id": new_id("evidence"), "scope_id": device["scope_id"], "actor_id": device["actor_id"],
            "project_id": device["project_id"], "binding_id": binding["id"],
            "binding_generation": binding["generation"], "device_generation": device["generation"],
            "fingerprint": fingerprint, "question_sha256": question_sha256, "fragments": fragments,
            "draft_expires_at": expires_at, "content_expires_at": expires_at, "claimed_task_id": None,
        })

    async def claim(self, tx, actor, conversation, evidence_id, key, task):
        self._require(actor)
        hint = await tx.owned("workspace_evidence", evidence_id, actor)
        if _ownership(hint) != _ownership(conversation) or hint["conversation_id"] != conversation["id"]:
            raise NotFound("workspace evidence is unavailable")
        device = await tx.owned("local_devices", hint["device_id"], actor, lock=True)
        binding = await tx.owned("workspace_bindings", hint["binding_id"], actor, lock=True)
        row = await tx.owned("workspace_evidence", evidence_id, actor, lock=True)
        now = self.clock()
        if (not _live(conversation, device, binding, now)
                or row["device_generation"] != device["generation"] or row["binding_generation"] != binding["generation"]
                or not row["fragments"] or row["draft_expires_at"] <= now):
            raise NotFound("workspace evidence is unavailable")
        if (row["question_sha256"] != text_digest(task.goal) or row["key_digest"] != text_digest(key)
                or row["claimed_task_id"] is not None):
            raise IdempotencyConflict("workspace evidence is tied to a different turn")
        await tx.update("workspace_evidence", evidence_id, {
            "claimed_task_id": task.id, "content_expires_at": min(device["expires_at"], binding["expires_at"]),
        })

    async def read(self, actor, conversation, evidence_id, task_id=None):
        self._require(actor)
        async with self.store.transaction() as tx:
            await tx.owned("projects", conversation["project_id"], actor)
            return await consumed_evidence(tx, actor, conversation, evidence_id, task_id, self.clock())
