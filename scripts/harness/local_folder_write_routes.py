"""Opt-in project writes for the same-origin Windows loopback bridge."""

from __future__ import annotations

import asyncio
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
import os
from pathlib import Path
import re
from typing import Literal

from fastapi import Header, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, StrictBool, ValidationError

from harness.contracts import InvalidRequest, InvalidTransition, NotFound
from harness.device_workspace import MAX_PATH_BYTES, WorkspaceReadError
from harness.device_workspace_writes import MAX_TEXT_BYTES, WorkspaceWrites, WriteIntent, WriteScope
from scripts.harness.local_folder_tree import _NO_STORE, _relative

_KEY = re.compile(r"[A-Za-z0-9_-]{1,128}")
_LEASE = timedelta(minutes=10)
_AUTH_TIMEOUT = 8
_BODY_LIMIT = MAX_TEXT_BYTES * 6 + 4096


class _Confirmation(BaseModel):
    model_config = ConfigDict(extra="forbid")
    confirm: StrictBool


class _Mutation(_Confirmation):
    kind: Literal["create_text", "replace_text", "mkdir", "undo"]
    path: str = Field(default="", max_length=MAX_PATH_BYTES)
    expected_version: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    text: str | None = Field(default=None, max_length=MAX_TEXT_BYTES)
    previous_id: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_-]{1,128}$")

    def intent(self):
        if self.kind != "undo":
            _relative(self.path)
        try:
            content = self.text.encode("utf-8") if self.text is not None else None
        except UnicodeEncodeError:
            raise InvalidRequest("文本需要使用有效的 UTF-8。") from None
        if content is not None and len(content) > MAX_TEXT_BYTES:
            raise InvalidRequest("文本超过 64 KiB 的本机保存限制。")
        return WriteIntent(self.kind, self.path, expected_version=self.expected_version,
                           content=content, previous_id=self.previous_id)


class _Recover(_Confirmation):
    previous_id: str = Field(pattern=r"^[A-Za-z0-9_-]{1,128}$")


async def _confirmed_body(request, model, limit):
    body = bytearray()
    async for block in request.stream():
        if len(body) + len(block) > limit:
            raise InvalidRequest("本机操作超过请求大小限制。")
        body.extend(block)
    try:
        result = model.model_validate_json(body)
    except ValidationError:
        raise InvalidRequest("本机操作参数无效。") from None
    if not result.confirm:
        raise InvalidRequest("本次操作需要明确确认。")
    return result


def _operation_key(key):
    if key is None or not _KEY.fullmatch(key):
        raise InvalidRequest("本机操作需要有效的 Idempotency-Key。")
    return key


def _public_operation_key(key):
    key = _operation_key(key)
    if key.startswith(("revision-", "report-", "recycle-")):
        raise InvalidRequest("请使用当前操作生成的新键。")
    return key


@dataclass(frozen=True)
class _WriteAccess:
    grant: object
    epoch: int
    root_identity: str
    expires: datetime


class _FolderWrites:
    def __init__(self, tree, state_directory, *, enabled):
        self.tree = tree
        self.writer = WorkspaceWrites(state_directory, enabled=enabled)
        self.access = {}

    def _matching_access(self, project_id, grant, epoch, local):
        access = self.access.get(project_id)
        if (access and access.expires > self.tree.clock() and access.grant == grant
                and access.epoch == epoch and access.root_identity == local.identity):
            return access
        return None

    def _permission(self, access):
        return {
            "enabled": True,
            "permission": "writable" if access else "read_only",
            "expires_at": access.expires.isoformat() if access else None,
        }

    async def view(self, project_id):
        target = await self.tree._start(project_id)
        return self._permission(self._matching_access(project_id, *target))

    async def allow(self, project_id):
        grant, epoch, local = await self.tree._start(project_id)
        scope = WriteScope(local.path, local.identity, grant.binding_id, grant.binding_generation)
        try:
            await asyncio.to_thread(self.writer.prepare, scope)
        except WorkspaceReadError as exc:
            reason = str(exc)
            if reason == "root_changed":
                raise InvalidTransition("原文件夹已变化，请刷新项目后重新核对。") from None
            if reason == "unsupported_volume":
                raise InvalidTransition("此磁盘无法安全写入。请选择本机 NTFS 磁盘中的项目文件夹。") from None
            raise InvalidTransition(
                "无法在项目所在磁盘建立仅当前 Windows 账号可访问的写入状态。"
                "请改用可写的本机 NTFS 磁盘，或联系磁盘管理员。现有文件仍可预览。"
            ) from None
        await self.tree._finish(project_id, grant, epoch, local)
        now = self.tree.clock()
        self.access = {project: access for project, access in self.access.items() if access.expires > now}
        access = _WriteAccess(grant, epoch, local.identity, now + _LEASE)
        self.access[project_id] = access
        return self._permission(access)

    def disallow(self, project_id):
        self.access.pop(project_id, None)
        return self._permission(None)

    async def operation(self, project_id, key, intent=None, *, verify=None, generation=None):
        grant, epoch, local = await self.tree._start(project_id)
        access = self._matching_access(project_id, grant, epoch, local)
        requires_write_access = intent is not None and intent.kind != "recover"
        if requires_write_access and access is None:
            raise InvalidTransition("请先确认启用当前项目的本机写权限。")
        scope = WriteScope(local.path, local.identity, grant.binding_id, grant.binding_generation)
        loop = asyncio.get_running_loop()

        async def current():
            await self.tree._finish(project_id, grant, epoch, local)
            if verify is not None:
                await verify()
            return not requires_write_access or self._matching_access(project_id, grant, epoch, local) is access

        def authorize():
            check = asyncio.run_coroutine_threadsafe(current(), loop)
            try:
                return check.result(timeout=_AUTH_TIMEOUT)
            except Exception:
                check.cancel()
                return False

        if intent is None:
            return await asyncio.to_thread(self.writer.status, scope, key, authorize=authorize, generation=generation)
        return await asyncio.to_thread(self.writer.execute, scope, key, intent, authorize=authorize)

    def records(self, grant, local):
        scope = WriteScope(local.path, local.identity, grant.binding_id, grant.binding_generation)
        return self.writer.recent(scope, authorize=lambda: True)

    async def history(self, project_id):
        grant, epoch, local = await self.tree._start(project_id)
        try:
            records = await asyncio.to_thread(self.records, grant, local)
        except WorkspaceReadError:
            raise InvalidTransition("暂时无法核对本机历史，请确认原文件夹可用。") from None
        await self.tree._finish(project_id, grant, epoch, local)
        return [asdict(item) for item in records]


def install_folder_writes(app, tree, folder: Path, available, *, enabled=None):
    if os.name != "nt":
        return
    active = os.environ.get("DARA_ENABLE_LOCAL_FOLDER_WRITES") == "1" if enabled is None else enabled
    tree.writes_enabled = active
    writes = _FolderWrites(tree, folder / "original-file-operations", enabled=active)
    tree.write_history = writes.records
    base = "/projects/{project_id}/local-folder/writes"

    def authorize(request):
        if not available(request):
            raise NotFound("本机写入仅限本人版网页。")

    def authorize_write(request):
        authorize(request)
        if not active:
            raise NotFound("本机写入未开启。")

    from scripts.harness.local_folder_moves import install_folder_moves

    if active:
        install_folder_moves(app, tree, writes, authorize)

    @app.get(base)
    async def permission(project_id: str, request: Request):
        authorize_write(request)
        return JSONResponse(await writes.view(project_id), headers=_NO_STORE)

    @app.post(base + "/access")
    async def allow(project_id: str, request: Request):
        authorize_write(request)
        await _confirmed_body(request, _Confirmation, 256)
        return JSONResponse(await writes.allow(project_id), headers=_NO_STORE)

    @app.delete(base + "/access")
    async def disallow(project_id: str, request: Request):
        authorize_write(request)
        return JSONResponse(writes.disallow(project_id), headers=_NO_STORE)

    @app.post(base + "/operations")
    async def operation(project_id: str, request: Request, key: str | None = Header(None, alias="Idempotency-Key")):
        authorize_write(request)
        key = _public_operation_key(key)
        submitted = await _confirmed_body(request, _Mutation, _BODY_LIMIT)
        result = await writes.operation(project_id, key, submitted.intent())
        return JSONResponse(asdict(result), headers=_NO_STORE)

    @app.get(base + "/operations/{key}")
    async def status(project_id: str, key: str, request: Request, generation: int | None = Query(None, ge=1)):
        authorize(request)
        result = await writes.operation(project_id, _operation_key(key), generation=generation)
        return JSONResponse(asdict(result), headers=_NO_STORE)

    @app.get(base + "/operations")
    async def history(project_id: str, request: Request):
        authorize(request)
        return JSONResponse({"items": await writes.history(project_id)}, headers=_NO_STORE)

    @app.post(base + "/recover")
    async def recover(project_id: str, request: Request, key: str | None = Header(None, alias="Idempotency-Key")):
        authorize(request)
        key = _public_operation_key(key)
        submitted = await _confirmed_body(request, _Recover, 4096)
        command = WriteIntent("recover", previous_id=submitted.previous_id)
        result = await writes.operation(project_id, key, command)
        return JSONResponse(asdict(result), headers=_NO_STORE)

    if not active:
        return

    from scripts.harness.local_folder_recycle import install_folder_recycle

    install_folder_recycle(app, tree, writes, authorize)
    return writes
