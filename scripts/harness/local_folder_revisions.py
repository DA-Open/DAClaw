"""One existing project turn proposes a local, explicitly approved original-file change."""

import asyncio
from base64 import b64decode, b64encode, urlsafe_b64encode
from dataclasses import asdict
from datetime import datetime
from hashlib import sha256
from hmac import compare_digest, digest
import json
import os
from pathlib import PurePosixPath
import re
from uuid import uuid4

from fastapi import Header, Request
from fastapi.responses import JSONResponse
from pydantic import Field

from harness.api.device_exports import PREFIX
from harness.api.workspace_pages import CHECK, UPLOAD
from harness.contracts import IdempotencyConflict, InvalidRequest, InvalidTransition, NotFound, canonical_json
from harness.device_revision import MAX_BASE_BYTES, REVISION_INSTRUCTION, RevisionConflict, apply_revision, validate_revision_base
from harness.device_workspace import WorkspaceReadError, read_selected_text_version, workspace_contains_credential
from harness.device_workspace_writes import WriteIntent
from scripts.harness.local_folder_tree import _NO_STORE, _relative
from scripts.harness.local_folder_write_routes import _Confirmation, _confirmed_body, _operation_key


_APPROVAL_SECONDS = 30
_PROPOSAL_ID = re.compile(r"revision_[a-f0-9]{32}")
_SNAPSHOT_ID = re.compile(r"snapshot_[a-f0-9]{32}")
_REPLY_ID = re.compile(r"msg_[a-f0-9]{32}:assistant")
_SOURCE_FIELDS = (
    "conversation_id", "message_id", "project_id", "binding_id", "directory_id", "binding_generation",
    "device_generation", "task_id", "artifact_id", "snapshot_id", "source_hash", "base_sha256",
    "suggestion_sha256", "sha256", "size_bytes", "deadline",
)


class _Propose(_Confirmation):
    conversation_id: str = Field(pattern=r"^conv_[a-f0-9]{32}$")
    path: str = Field(min_length=1, max_length=512)
    expected_version: str = Field(pattern=r"^[a-f0-9]{64}$")
    instruction: str = Field(min_length=1, max_length=1500)


class _Apply(_Confirmation):
    permit: str = Field(min_length=1, max_length=2048)


def _hash(data):
    return sha256(data).hexdigest()


def _fingerprint(data):
    return _hash(canonical_json(data).encode("utf-8"))


def _read(local, relative, expected, credential):
    try:
        raw, stamp = read_selected_text_version(local.path, relative, expected_root=local.identity, limit=MAX_BASE_BYTES)
        validate_revision_base(raw)
        if workspace_contains_credential(relative, raw.decode("utf-8-sig"), credential):
            raise InvalidRequest("此原稿包含受保护内容，未共享。")
    except (WorkspaceReadError, RevisionConflict, UnicodeError):
        raise InvalidTransition("只可对当前可读取的、换行一致的 UTF-8 文本提出修改。") from None
    digest_value = _hash(raw)
    if _hash(f"{stamp}:{digest_value}".encode()) != expected:
        raise InvalidTransition("原稿版本已变化，请重新核对。")
    return raw, digest_value


class _ProposalStore:
    def __init__(self, session):
        self.host = session.host_state
        self.owner = session.owner

    @staticmethod
    def _table(db):
        db.execute("CREATE TABLE IF NOT EXISTS local_revision_proposals "
                   "(owner TEXT NOT NULL, project TEXT NOT NULL, identifier TEXT NOT NULL, request TEXT NOT NULL, "
                   "data TEXT NOT NULL, receipt TEXT, rejected INTEGER NOT NULL, PRIMARY KEY(owner, project, identifier), "
                   "UNIQUE(owner, project, request))")

    def _get(self, project_id, key, *, by_id):
        field = "identifier" if by_id else "request"
        with self.host._connect() as db, db:
            self._table(db)
            row = db.execute(f"SELECT identifier, data, receipt, rejected FROM local_revision_proposals "
                             f"WHERE owner=? AND project=? AND {field}=?", (self.owner, project_id, key)).fetchone()
        if row is None:
            return None
        identifier, body, receipt, rejected = row
        return json.loads(body) | {"proposal_id": identifier, "rejected": bool(rejected),
                                   "receipt": json.loads(receipt) if receipt else None}

    def stored(self, project_id, key):
        return self._get(project_id, key, by_id=False)

    def proposal(self, project_id, identifier):
        return self._get(project_id, identifier, by_id=True)

    def reserve(self, project_id, key, proposal):
        with self.host._connect() as db, db:
            self._table(db)
            db.execute("INSERT OR IGNORE INTO local_revision_proposals VALUES (?,?,?,?,?,NULL,0)",
                       (self.owner, project_id, "revision_" + uuid4().hex, key, canonical_json(proposal)))
        return self.stored(project_id, key)

    def record(self, project_id, identifier, receipt):
        with self.host._connect() as db, db:
            self._table(db)
            db.execute("UPDATE local_revision_proposals SET receipt=? "
                       "WHERE owner=? AND project=? AND identifier=? AND receipt IS NULL",
                       (canonical_json(receipt), self.owner, project_id, identifier))
        saved = self.proposal(project_id, identifier)
        if saved is None or saved["receipt"] != receipt:
            raise InvalidTransition("原建议的会话回执已变化。")
        return saved["receipt"]

    def reject(self, project_id, identifier):
        with self.host._connect() as db, db:
            self._table(db)
            db.execute("UPDATE local_revision_proposals SET rejected=1 WHERE owner=? AND project=? AND identifier=?",
                       (self.owner, project_id, identifier))


class _LocalRevisions:
    def __init__(self, tree, session, authority, writes):
        self.tree, self.authority, self.writes = tree, authority, writes
        self.secret = session.probe_secret
        self.store = _ProposalStore(session)

    async def enabled(self):
        return (await self.authority.user_api("GET", "/dialogue/skills")).get("device_revision") == 1

    async def _target(self, project_id):
        grant, epoch, local = await self.tree._start(project_id)
        credential = await asyncio.to_thread(self.authority.saved_credential, project_id)
        if not credential:
            raise NotFound("找不到原本机设备。")
        return grant, epoch, local, credential

    @staticmethod
    def _same_scope(proposal, grant, local):
        if proposal["binding"] != [grant.binding_id, grant.binding_generation, grant.device_generation, local.identity]:
            raise NotFound("原建议所属的本机授权已变化。")

    async def create(self, project_id, request_key, model, browser_credential):
        if not await self.enabled():
            raise NotFound("本机原件建议未开启。")
        path = _relative(model.path)
        extension = PurePosixPath(path).suffix.lower()
        if extension not in {".txt", ".md"} or not model.instruction.strip():
            raise InvalidRequest("请为一个 TXT/MD 原稿写明修改要求。")
        if workspace_contains_credential(path, model.instruction, browser_credential):
            raise InvalidRequest("修改要求包含受保护内容，未共享。")
        grant, epoch, local, credential = await self._target(project_id)
        question = REVISION_INSTRUCTION + model.instruction.strip()
        question_sha256 = _hash(question.encode("utf-8"))
        key = "local-revision-" + _fingerprint([project_id, request_key])
        request_hash = _fingerprint([model.conversation_id, path, model.expected_version, question_sha256])
        proposal = await asyncio.to_thread(self.store.stored, project_id, key)
        if proposal is None:
            _, base = await asyncio.to_thread(_read, local, path, model.expected_version, browser_credential)
            proposal = await asyncio.to_thread(self.store.reserve, project_id, key, {
                "request_hash": request_hash, "conversation_id": model.conversation_id, "path": path,
                "version": model.expected_version, "base_sha256": base,
                "binding": [grant.binding_id, grant.binding_generation, grant.device_generation, local.identity],
            })
        self._same_scope(proposal, grant, local)
        if proposal["request_hash"] != request_hash:
            raise IdempotencyConflict("此请求键已绑定另一份原件或建议。")
        if proposal["receipt"]:
            await self.tree._finish(project_id, grant, epoch, local)
            return proposal["receipt"]
        target = {"conversation_id": model.conversation_id, "binding_id": grant.binding_id,
                  "question_sha256": question_sha256}
        checked = await self.authority.device_api(CHECK, credential, target, key=key)
        if any(checked.get(name) != value for name, value in {
            "conversation_id": model.conversation_id, "project_id": project_id, "binding_id": grant.binding_id,
            "directory_id": grant.directory_id, "generation": grant.binding_generation,
        }.items()):
            raise NotFound("原会话与本机授权不匹配。")
        remote_name = "已选原稿" + extension
        snapshot = checked
        if not checked.get("snapshot_id"):
            raw, base = await asyncio.to_thread(_read, local, path, model.expected_version, browser_credential)
            if proposal["base_sha256"] != base:
                raise InvalidTransition("原稿版本已变化，请重新核对。")
            await self.tree._finish(project_id, grant, epoch, local)
            snapshot = await self.authority.device_api(UPLOAD, credential, target | {
                "expected_generation": grant.binding_generation, "relative_path": remote_name,
                "file_sha256": base, "content_base64": b64encode(raw).decode("ascii"),
            }, key=key, expected=(201,))
        snapshot_id = snapshot.get("snapshot_id", "")
        if (not _SNAPSHOT_ID.fullmatch(snapshot_id) or snapshot.get("relative_path") != remote_name
                or snapshot.get("file_sha256") != proposal["base_sha256"]):
            raise InvalidTransition("快照回执与所选原件不一致。")
        await self.tree._finish(project_id, grant, epoch, local)
        accepted = await self.authority.user_api("POST", f"/conversations/{model.conversation_id}/messages", key=key,
                                                 data={"text": question, "mode": "text", "workspace_snapshot_id": snapshot_id},
                                                 expected=(202,))
        if not _REPLY_ID.fullmatch(accepted.get("reply_id", "")) or not accepted.get("task_id"):
            raise InvalidTransition("原会话尚无可核验的建议回执。")
        receipt = {"proposal_id": proposal["proposal_id"], "conversation_id": model.conversation_id,
                   "snapshot_id": snapshot_id, "reply_id": accepted["reply_id"], "task_id": accepted["task_id"],
                   "message_id": accepted["message_id"]}
        return await asyncio.to_thread(self.store.record, project_id, proposal["proposal_id"], receipt)

    async def _selection(self, project_id, identifier, *, include_rejected=False):
        if not _PROPOSAL_ID.fullmatch(identifier):
            raise NotFound("找不到本机建议。")
        grant, epoch, local, credential = await self._target(project_id)
        proposal = await asyncio.to_thread(self.store.proposal, project_id, identifier)
        if not proposal or not proposal["receipt"]:
            raise NotFound("找不到已提交的本机建议。")
        self._same_scope(proposal, grant, local)
        if proposal["rejected"] and not include_rejected:
            raise InvalidTransition("该建议已拒绝。可在原会话发起新的建议。")
        return proposal, grant, epoch, local, credential

    async def reject(self, project_id, identifier):
        _, grant, epoch, local, _ = await self._selection(project_id, identifier, include_rejected=True)
        await self.tree._finish(project_id, grant, epoch, local)
        await asyncio.to_thread(self.store.reject, project_id, identifier)

    async def _evidence(self, proposal, grant, credential):
        receipt = proposal["receipt"]
        source = await self.authority.device_api(PREFIX + "/revision-preview", credential, {
            "conversation_id": proposal["conversation_id"], "message_id": receipt["reply_id"],
            "binding_id": grant.binding_id, "base_sha256": proposal["base_sha256"],
        })
        expected = {
            "project_id": grant.project_id, "conversation_id": proposal["conversation_id"],
            "message_id": receipt["reply_id"], "binding_id": grant.binding_id, "directory_id": grant.directory_id,
            "binding_generation": grant.binding_generation, "device_generation": grant.device_generation,
            "task_id": receipt["task_id"], "snapshot_id": receipt["snapshot_id"], "base_sha256": proposal["base_sha256"],
        }
        if any(source.get(name) != value for name, value in expected.items()):
            raise InvalidTransition("建议的来源与原会话或本机授权不一致。")
        patch = source.get("proposal")
        if not isinstance(patch, str) or _hash(patch.encode("utf-8")) != source.get("suggestion_sha256"):
            raise InvalidTransition("建议内容无法核验。")
        return {name: source[name] for name in _SOURCE_FIELDS}, patch

    async def _revision(self, proposal, grant, epoch, local, credential, browser_credential):
        raw, _ = await asyncio.to_thread(_read, local, proposal["path"], proposal["version"], browser_credential)
        source, patch = await self._evidence(proposal, grant, credential)
        try:
            revision, comparison = await asyncio.to_thread(apply_revision, raw, patch)
        except RevisionConflict:
            raise InvalidTransition("建议和当前原稿不匹配。") from None
        if (_hash(revision) != source["sha256"] or len(revision) != source["size_bytes"]
                or workspace_contains_credential(proposal["path"], revision.decode("utf-8-sig"), browser_credential)):
            raise InvalidTransition("复算与已核验建议不一致。")
        await self.tree._finish(grant.project_id, grant, epoch, local)
        return source, revision, comparison

    def _permit(self, approval):
        value = urlsafe_b64encode(canonical_json(approval).encode("utf-8"))
        signature = digest(self.secret, value, "sha256").hex()
        return value.decode("ascii") + "." + signature

    def _open_permit(self, permit):
        try:
            value, signature = permit.encode("ascii").split(b".")
            if not compare_digest(digest(self.secret, value, "sha256").hex().encode(), signature):
                raise ValueError
            approval = json.loads(b64decode(value, altchars=b"-_", validate=True))
            if approval["expires"] <= self.tree.clock().timestamp():
                raise ValueError
            return approval
        except (ValueError, KeyError, TypeError):
            raise InvalidTransition("确认已失效，请重新核对建议差异。") from None

    async def preview(self, project_id, identifier, browser_credential):
        proposal, grant, epoch, local, credential = await self._selection(project_id, identifier)
        source, _, comparison = await self._revision(proposal, grant, epoch, local, credential, browser_credential)
        expires = min(self.tree.clock().timestamp() + _APPROVAL_SECONDS,
                      datetime.fromisoformat(source["deadline"]).timestamp())
        if expires <= self.tree.clock().timestamp():
            raise InvalidTransition("建议的来源已到期。")
        approval = {"id": identifier, "project": project_id, "epoch": epoch, "expires": expires,
                    "version": proposal["version"], "evidence": _fingerprint(source), "key": "revision-" + uuid4().hex}
        return {
            "path": proposal["path"], "expected_version": proposal["version"], "diff": comparison,
            "base_sha256": source["base_sha256"], "result_sha256": source["sha256"],
            "reply_id": source["message_id"], "artifact_id": source["artifact_id"], "snapshot_id": source["snapshot_id"],
            "expires_at": expires, "operation_key": approval["key"], "permit": self._permit(approval),
        }

    async def apply(self, project_id, identifier, key, permit, browser_credential):
        approval = self._open_permit(permit)
        if (approval["id"], approval["project"], approval["key"]) != (identifier, project_id, key):
            raise InvalidTransition("确认属于另一份建议或操作。")
        previous = await self.writes.operation(project_id, key)
        if previous.reason != "operation_missing":
            return previous
        proposal, grant, epoch, local, credential = await self._selection(project_id, identifier)
        source, revision, _ = await self._revision(proposal, grant, epoch, local, credential, browser_credential)
        if ((approval["version"], approval["epoch"]) != (proposal["version"], epoch)
                or approval["evidence"] != _fingerprint(source)):
            raise InvalidTransition("确认后来源或建议已变化，请重新核对差异。")

        async def verify():
            saved = await asyncio.to_thread(self.store.proposal, project_id, identifier)
            current, _ = await self._evidence(proposal, grant, credential)
            if (not saved or saved["rejected"] or approval["expires"] <= self.tree.clock().timestamp()
                    or epoch != self.tree.session.epoch
                    or approval["evidence"] != _fingerprint(current)):
                raise InvalidTransition("原件写入前的确认或建议已失效。")

        command = WriteIntent("replace_text", proposal["path"], proposal["version"], content=revision)
        return await self.writes.operation(project_id, key, command, verify=verify)


def install_local_revisions(app, *, tree, session, authority, available, writes):
    if writes is None or os.environ.get("DARA_ENABLE_LOCAL_FOLDER_REVISIONS") != "1":
        return
    tree.revisions_enabled = True
    revisions = _LocalRevisions(tree, session, authority, writes)
    base = "/projects/{project_id}/local-folder/revisions"

    def authorize(request):
        if not available(request):
            raise NotFound("此入口仅限受信的本机网页。")
        return request.headers.get("authorization", "").removeprefix("Bearer ")

    @app.get(base)
    async def supported(project_id: str, request: Request):
        authorize(request)
        await tree._start(project_id)
        return JSONResponse({"available": await revisions.enabled(), "max_bytes": MAX_BASE_BYTES}, headers=_NO_STORE)

    @app.post(base)
    async def create(project_id: str, request: Request, key: str | None = Header(None, alias="Idempotency-Key")):
        credential = authorize(request)
        model = await _confirmed_body(request, _Propose, 16 * 1024)
        result = await revisions.create(project_id, _operation_key(key), model, credential)
        return JSONResponse(result, headers=_NO_STORE)

    @app.get(base + "/{identifier}/preview")
    async def preview(project_id: str, identifier: str, request: Request):
        credential = authorize(request)
        return JSONResponse(await revisions.preview(project_id, identifier, credential), headers=_NO_STORE)

    @app.delete(base + "/{identifier}")
    async def reject(project_id: str, identifier: str, request: Request):
        authorize(request)
        await revisions.reject(project_id, identifier)
        return JSONResponse({"rejected": True}, headers=_NO_STORE)

    @app.post(base + "/{identifier}/apply")
    async def apply(project_id: str, identifier: str, request: Request,
                    key: str | None = Header(None, alias="Idempotency-Key")):
        credential = authorize(request)
        model = await _confirmed_body(request, _Apply, 4096)
        result = await revisions.apply(project_id, identifier, _operation_key(key), model.permit, credential)
        return JSONResponse(asdict(result), headers=_NO_STORE)
