"""One authorized immutable text snapshot, bound to a single project turn."""

from contextlib import asynccontextmanager
from contextvars import ContextVar
from datetime import timedelta
from hashlib import sha256
import hmac
import re
from secrets import token_bytes

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from .contracts import Actor, AgentRole, IdempotencyConflict, InvalidRequest, LimitsExceeded, NotFound, new_id
from .device_labels import DEVICE_CREDENTIAL
from .device_workspace import MAX_PATH_BYTES, _visible_name
from .workspace_evidence import DRAFT_TTL, _live, _ownership, text_digest


SNAPSHOTS = "workspace_snapshots"
SEALED_ARTIFACTS = "workspace_sealed_artifacts"
PAGE_TOOL = "workspace.read_page"
PAGE_KIND = "workspace_snapshot"
MAX_SNAPSHOT = 24 * 1024
BYTE_PAGE = 4096
MAX_TOTAL = 32 * 1024
MAX_PAGES = 8
SNAPSHOT_TTL = timedelta(hours=1)
PRIVATE_URI = "workspace-private:"
_CURSOR = re.compile(r"w1:(0|[1-9][0-9]{0,5}):([a-f0-9]{64})")
_ACTIVE = ContextVar("workspace_snapshot", default=None)


def active_snapshot():
    return _ACTIVE.get()


def _seal(key, value, name):
    nonce = token_bytes(12)
    return nonce + AESGCM(key).encrypt(nonce, value, name.encode())


def _open(key, blob, name):
    try:
        return AESGCM(key).decrypt(blob[:12], blob[12:], name.encode())
    except (InvalidTag, ValueError, TypeError):
        raise NotFound("workspace content is unavailable") from None


def visible_text_path(path):
    return (len(path.encode("utf-8")) <= MAX_PATH_BYTES and path.casefold().endswith((".txt", ".md"))
            and all(_visible_name(part) for part in path.split("/")) and not DEVICE_CREDENTIAL.search(path))


def snapshot_matches(row, conversation, device, binding, task_id, now):
    return (row and device and binding and _live(conversation, device, binding, now)
            and not conversation["archived"] and _ownership(row) == _ownership(conversation)
            and row["conversation_id"] == conversation["id"] and row["binding_id"] == binding["id"]
            and row["device_id"] == device["id"] and row["device_generation"] == device["generation"]
            and row["binding_generation"] == binding["generation"] and row["seal_key"] is not None
            and row["expires_at"] > now and row["claimed_task_id"] is not None
            and (task_id is None or row["claimed_task_id"] == task_id))


async def consumed_snapshot(tx, actor, conversation, snapshot_id, task_id, now, *, lock=False):
    hint = await tx.owned(SNAPSHOTS, snapshot_id, actor)
    device = await tx.get("local_devices", hint["device_id"], lock=lock)
    binding = await tx.get("workspace_bindings", hint["binding_id"], lock=lock)
    row = await tx.owned(SNAPSHOTS, snapshot_id, actor, lock=True) if lock else hint
    if not snapshot_matches(row, conversation, device, binding, task_id, now):
        raise NotFound("workspace snapshot is unavailable")
    return row


def _metadata(row):
    return {"snapshot_id": row["id"], "relative_path": row["relative_path"], "file_sha256": row["file_sha256"],
            "total_bytes": row["size"], "expires_at": row["expires_at"].isoformat()}


def _sign(row, offset):
    message = f"workspace-page\0{row['id']}\0{row['claimed_task_id']}\0{row['file_sha256']}\0{offset}".encode()
    return hmac.digest(row["seal_key"], message, "sha256").hex()


class WorkspacePages:
    def __init__(self, dialogue, devices, clock):
        self.dialogue, self.devices, self.clock = dialogue, devices, clock
        self.store = dialogue.store

    def configured(self):
        return self.devices is not None and any(flags.local_devices and flags.workspace_pages
                                                for flags in self.dialogue.delivery.policy.features.values())

    def enabled(self, actor):
        flags = self.dialogue.delivery.policy.features.get(actor.scope_id)
        return bool(flags and flags.workspace_pages and self.devices and self.devices.enabled(actor)
                    and self.dialogue.delivery.policy.check_tool(
                        PAGE_TOOL, scope_id=actor.scope_id, role=AgentRole.MAIN, tool_policy_ref="main_tools@1",
                        capability_ref="dialogue_text@1",
                    ).allowed)

    def _require(self, actor):
        if not self.enabled(actor):
            raise NotFound("workspace snapshots are unavailable")

    async def _target(self, tx, actor, authenticated, cid, binding_id, *, lock):
        self._require(actor)
        conversation = await tx.owned("conversations", cid, actor, lock=lock)
        device = await tx.owned("local_devices", authenticated["id"], actor, lock=lock)
        binding = await tx.owned("workspace_bindings", binding_id, actor, lock=lock)
        now = self.clock()
        if (conversation["archived"] or not _live(conversation, device, binding, now)
                or device["generation"] != authenticated["generation"]):
            raise NotFound("workspace binding is unavailable")
        return conversation, device, binding, now

    async def check(self, actor, authenticated, conversation_id, binding_id, key=None, question_sha256=None):
        async with self.store.transaction() as tx:
            _, device, binding, now = await self._target(tx, actor, authenticated, conversation_id, binding_id, lock=False)
            result = {"conversation_id": conversation_id, "project_id": binding["project_id"], "binding_id": binding_id,
                      "directory_id": binding["directory_id"], "generation": binding["generation"],
                      "expires_at": min(device["expires_at"], binding["expires_at"])}
            if key is not None:
                prior = await self._prior(tx, device, conversation_id, key)
                if prior:
                    self._replay(prior, device, binding, now, question_sha256)
                    result.update(_metadata(prior))
            return result

    @staticmethod
    async def _prior(tx, device, cid, key):
        rows = await tx.rows(SNAPSHOTS, {"device_id": device["id"], "conversation_id": cid, "key_digest": text_digest(key)},
                             limit=1)
        return rows[0] if rows else None

    @staticmethod
    def _replay(row, device, binding, now, question_sha256):
        if row["binding_id"] != binding["id"] or row["question_sha256"] != question_sha256:
            raise IdempotencyConflict("workspace snapshot key is tied to a different question or binding")
        if (row["device_generation"] != device["generation"] or row["binding_generation"] != binding["generation"]
                or row["expires_at"] <= now or row["seal_key"] is None):
            raise NotFound("workspace snapshot is unavailable")

    async def upload(self, actor, authenticated, key, *, conversation_id, binding_id, expected_generation,
                     question_sha256, relative_path, file_sha256, data):
        try:
            text = data.decode("utf-8", "strict")
        except UnicodeDecodeError:
            raise InvalidRequest("workspace snapshot must contain valid UTF-8") from None
        if (not 0 < len(data) <= MAX_SNAPSHOT or not visible_text_path(relative_path)
                or sha256(data).hexdigest() != file_sha256 or DEVICE_CREDENTIAL.search(text)):
            raise InvalidRequest("invalid workspace snapshot path, byte count, hash, or content")
        async with self.store.transaction() as tx:
            conversation, device, binding, now = await self._target(
                tx, actor, authenticated, conversation_id, binding_id, lock=True,
            )
            if expected_generation != binding["generation"]:
                raise IdempotencyConflict("workspace binding generation changed")
            prior = await self._prior(tx, device, conversation_id, key)
            if prior:
                self._replay(prior, device, binding, now, question_sha256)
                if (prior["relative_path"], prior["file_sha256"]) != (relative_path, file_sha256):
                    raise IdempotencyConflict("workspace snapshot key is tied to a different file version")
                return _metadata(prior)
            ref, secret = new_id("snapshot"), token_bytes(32)
            expiry = min(now + DRAFT_TTL, device["expires_at"], binding["expires_at"])
            row = await tx.insert(SNAPSHOTS, {
                "id": ref, "scope_id": actor.scope_id, "actor_id": actor.actor_id, "project_id": conversation["project_id"],
                "conversation_id": conversation_id, "device_id": device["id"], "binding_id": binding_id,
                "device_generation": device["generation"], "binding_generation": binding["generation"],
                "key_digest": text_digest(key), "question_sha256": question_sha256, "relative_path": relative_path,
                "file_sha256": file_sha256, "size": len(data), "claim_by": expiry, "expires_at": expiry,
                "claimed_task_id": None, "seal_key": secret, "payload": _seal(secret, data, ref), "pages": {},
            })
            return _metadata(row)

    async def claim(self, tx, actor, conversation, snapshot_id, key, task):
        self._require(actor)
        hint = await tx.owned(SNAPSHOTS, snapshot_id, actor)
        device = await tx.owned("local_devices", hint["device_id"], actor, lock=True)
        binding = await tx.owned("workspace_bindings", hint["binding_id"], actor, lock=True)
        row = await tx.owned(SNAPSHOTS, snapshot_id, actor, lock=True)
        now = self.clock()
        if (row["conversation_id"] != conversation["id"] or not _live(conversation, device, binding, now)
                or row["claim_by"] <= now or row["seal_key"] is None):
            raise NotFound("workspace snapshot is unavailable")
        self._replay(row, device, binding, now, text_digest(task.goal))
        if row["key_digest"] != text_digest(key) or row["claimed_task_id"] is not None:
            raise IdempotencyConflict("workspace snapshot is tied to a different turn")
        await tx.update(SNAPSHOTS, snapshot_id, {"claimed_task_id": task.id,
                        "expires_at": min(now + SNAPSHOT_TTL, device["expires_at"], binding["expires_at"])})

    async def read(self, actor, conversation, snapshot_id, task_id=None):
        self._require(actor)
        async with self.store.transaction() as tx:
            await tx.owned("projects", conversation["project_id"], actor)
            row = await consumed_snapshot(tx, actor, conversation, snapshot_id, task_id, self.clock())
            return _metadata(row) | {"page_ranges": sorted({tuple(span) for span in row["pages"].values()})}

    async def revision_base(self, task, snapshot_id, binding_id):
        async with self.store.transaction() as tx:
            row = await self._task_row(tx, task, snapshot_id)
            if row["binding_id"] != binding_id:
                raise NotFound("the revision must use the original workspace binding")
        data = _open(row["seal_key"], row["payload"], row["id"])
        if sha256(data).hexdigest() != row["file_sha256"]:
            raise NotFound("workspace snapshot is unavailable")
        return data, row["relative_path"], row["file_sha256"], row["expires_at"]

    async def _task_row(self, tx, task, snapshot_id, *, lock=False):
        actor = Actor(scope_id=task.scope_id, actor_id=task.actor_id)
        self._require(actor)
        conversation = await tx.owned("conversations", task.conversation_id, actor, lock=lock)
        entry = await self._entry(tx, task.id)
        if (not entry or entry["task_id"] != task.id or entry["position"] <= conversation["cleared"]
                or entry["body"].get("workspace_snapshot_id") != snapshot_id):
            raise NotFound("workspace snapshot is unavailable")
        return await consumed_snapshot(tx, actor, conversation, snapshot_id, task.id, self.clock(), lock=lock)

    @staticmethod
    async def _entry(tx, task_id):
        run = await tx.get("runs", task_id)
        return await tx.get("entries", run["entry_id"]) if run else None

    async def authorize_tool(self, task, snapshot_id):
        current = active_snapshot()
        if current is None or current[0] != task.id or current[1] != snapshot_id:
            raise NotFound("workspace snapshot is unavailable")
        async with self.store.transaction() as tx:
            await self._task_row(tx, task, snapshot_id)

    @asynccontextmanager
    async def attempt(self, task):
        ref = None
        if task.request_key.startswith("dialogue:"):
            entry = await self.store.run_entry(task.id)
            ref = entry and entry["body"].get("workspace_snapshot_id")
        token = _ACTIVE.set((task.id, ref, task.scope_id, task.actor_id) if ref else None)
        try:
            yield
        finally:
            _ACTIVE.reset(token)

    async def page(self, task, action_id, snapshot_id, cursor):
        from .tools.connectors.files import utf8_page

        await self.authorize_tool(task, snapshot_id)
        async with self.store.transaction() as tx:
            row = await self._task_row(tx, task, snapshot_id, lock=True)
            if cursor == "start":
                start = 0
            else:
                matched = _CURSOR.fullmatch(cursor)
                if not matched:
                    raise InvalidRequest("invalid workspace page cursor")
                start = int(matched[1])
                if start >= row["size"] or not hmac.compare_digest(matched[2], _sign(row, start)):
                    raise InvalidRequest("workspace page cursor is outside this snapshot")
            if action_id not in row["pages"] and len(row["pages"]) >= MAX_PAGES:
                raise LimitsExceeded("workspace page call limit reached")
            data = _open(row["seal_key"], row["payload"], row["id"])
            if sha256(data).hexdigest() != row["file_sha256"]:
                raise NotFound("workspace snapshot is unavailable")
            text, end = utf8_page(data, start, BYTE_PAGE)
            previous = row["pages"].get(action_id)
            if previous is not None and previous != [start, end]:
                raise IdempotencyConflict("workspace page action is tied to a different cursor")
            if previous is None:
                if sum(hi - lo for lo, hi in row["pages"].values()) + end - start > MAX_TOTAL:
                    raise LimitsExceeded("workspace page byte limit reached")
                await tx.update(SNAPSHOTS, snapshot_id, {"pages": row["pages"] | {action_id: [start, end]}})
            eof = end == len(data)
            return {"relative_path": row["relative_path"], "file_sha256": row["file_sha256"], "start_byte": start,
                    "end_byte": end, "total_bytes": len(data), "eof": eof,
                    "next_cursor": None if eof else f"w1:{end}:{_sign(row, end)}"}, text

    async def put_sealed(self, artifact_id, content, context):
        task_id, snapshot_id, scope_id, actor_id = context
        actor = Actor(scope_id=scope_id, actor_id=actor_id)
        async with self.store.transaction() as tx:
            row = await tx.owned(SNAPSHOTS, snapshot_id, actor, lock=True)
            if row["claimed_task_id"] != task_id or row["seal_key"] is None or row["expires_at"] <= self.clock():
                # Keep the protected write path even if revocation won the race.
                return
            await tx.insert(SEALED_ARTIFACTS, {"id": artifact_id, "snapshot_id": snapshot_id,
                                               "payload": _seal(row["seal_key"], content, artifact_id)})

    async def get_sealed(self, artifact, actor):
        context = active_snapshot()
        async with self.store.transaction() as tx:
            body = await tx.get(SEALED_ARTIFACTS, artifact.id)
            if not body:
                raise NotFound("workspace content is unavailable")
            snapshot = await tx.get(SNAPSHOTS, body["snapshot_id"])
            if not snapshot or snapshot["scope_id"] != actor.scope_id:
                raise NotFound("workspace content is unavailable")
            if context and context[:3] == (snapshot["claimed_task_id"], snapshot["id"], actor.scope_id):
                actor = Actor(scope_id=actor.scope_id, actor_id=context[3])
            elif artifact.name != "reply" or artifact.task_id != snapshot["claimed_task_id"]:
                raise NotFound("workspace trajectory content is private to its running turn")
            self._require(actor)
            conversation = await tx.owned("conversations", snapshot["conversation_id"], actor)
            row = await consumed_snapshot(tx, actor, conversation, snapshot["id"], snapshot["claimed_task_id"], self.clock())
            entry = await self._entry(tx, row["claimed_task_id"])
            if (not entry or entry["task_id"] != row["claimed_task_id"] or entry["position"] <= conversation["cleared"]
                    or entry["body"].get("workspace_snapshot_id") != row["id"]):
                raise NotFound("workspace content is unavailable")
            return _open(row["seal_key"], body["payload"], artifact.id)
