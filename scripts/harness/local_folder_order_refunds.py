"""Explicit bridge-side intake of one folder source at a time."""

import asyncio
from base64 import b64encode
from hashlib import sha256
from pathlib import PurePosixPath

from fastapi import Header, Request
from pydantic import BaseModel, ConfigDict, Field

from harness.api.local_devices import _evidence_key
from harness.api.workspace_pages import UPLOAD
from harness.contracts import InvalidRequest, NotFound, VersionConflict
from harness.device_workspace import _Budget, _tree, read_selected_text_version, workspace_contains_credential
from harness.order_refunds_recipe import Confirmation, GOAL, MAX_INPUT_BYTES
from harness.workspace_pages import MAX_SNAPSHOT
from scripts.harness.local_folder_tree import _relative
from scripts.harness.local_report_input_updates import record_local_source


class ApprovedIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    path: str = Field(min_length=1, max_length=512)
    version: str = Field(pattern=r"^[0-9a-f]{64}$")
    confirm: Confirmation


class PolicyIn(ApprovedIn):
    conversation_id: str = Field(pattern=r"^conv_[a-f0-9]{32}$")


def _csv(local, path, expected_version):
    from harness.device_workspace import WorkspaceReadError

    try:
        with _tree(local.path) as tree:
            if tree.identity != local.identity:
                raise WorkspaceReadError("root changed")
            read = tree.read(tuple(path.split("/")), _Budget(MAX_INPUT_BYTES), max_bytes=MAX_INPUT_BYTES, with_version=True)
            tree.verify_root()
        if not read or not read[0] or read[1] != expected_version:
            raise WorkspaceReadError("file changed")
        raw = read[0]
        text = raw.decode("utf-8-sig")
    except (OSError, WorkspaceReadError, UnicodeDecodeError):
        raise VersionConflict("所选 CSV 已变化、超出 4 MiB 或不能作为 UTF-8 读取，请重新核对。") from None
    if "\0" in text or workspace_contains_credential(path, text, ""):
        raise InvalidRequest("所选 CSV 包含未获准共享的内容。")
    return raw


def _policy(local, path, expected_version):
    from harness.device_workspace import WorkspaceReadError

    try:
        raw, stamp = read_selected_text_version(local.path, path, expected_root=local.identity, limit=MAX_SNAPSHOT)
    except (OSError, WorkspaceReadError):
        raise VersionConflict("口径文件已变化、超限或不可读取，请重新预览。") from None
    digest = sha256(raw).hexdigest()
    if sha256(f"{stamp}:{digest}".encode()).hexdigest() != expected_version:
        raise VersionConflict("口径文件已变化，请预览并重新确认。")
    return raw, digest


def install_order_refunds_bridge(app, *, tree, authority, available):
    async def require(request):
        if not available(request):
            raise NotFound("项目订单和退款核算尚未启用。")
        capabilities = await authority.user_api("GET", "/dialogue/skills")
        if capabilities.get("order_refund_reconciliation") != 1:
            raise NotFound("项目订单和退款核算尚未启用。")
        return capabilities

    @app.post("/projects/{project_id}/local-folder/order-refunds/table")
    async def publish(project_id: str, request: Request, data: ApprovedIn,
                      key: str | None = Header(None, alias="Idempotency-Key")):
        capabilities = await require(request)
        path = _relative(data.path)
        filename = PurePosixPath(path).name
        if not filename.lower().endswith(".csv"):
            raise InvalidRequest("只允许明确确认的 CSV。")
        key = _evidence_key(key)
        grant, epoch, local = await tree._start(project_id)
        raw = await asyncio.to_thread(_csv, local, path, data.version)
        await tree._finish(project_id, grant, epoch, local)
        receipt = await authority.foreground_upload(project_id, filename, raw, key)
        if capabilities.get("project_report_updates") == 1:
            await asyncio.to_thread(record_local_source, tree.session, grant, path, data.version,
                                    receipt["source_id"], receipt["revision"])
        return receipt

    @app.post("/projects/{project_id}/local-folder/order-refunds/policy")
    async def policy(project_id: str, request: Request, data: PolicyIn,
                     key: str | None = Header(None, alias="Idempotency-Key")):
        await require(request)
        path = _relative(data.path)
        key = _evidence_key(key)
        grant, epoch, local = await tree._start(project_id)
        credential = await asyncio.to_thread(authority.saved_credential, project_id)
        if not credential:
            raise NotFound("原设备授权不可用。")
        raw, digest = await asyncio.to_thread(_policy, local, path, data.version)
        await tree._finish(project_id, grant, epoch, local)
        return await authority.device_api(UPLOAD, credential, {
            "conversation_id": data.conversation_id, "binding_id": grant.binding_id,
            "expected_generation": grant.binding_generation, "question_sha256": sha256(GOAL.encode()).hexdigest(),
            "relative_path": path, "file_sha256": digest, "content_base64": b64encode(raw).decode(),
        }, key=key, expected=(201,))
