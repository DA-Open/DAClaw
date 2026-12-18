"""Open a project from a directory chosen on the trusted local bridge."""

import asyncio
from base64 import urlsafe_b64encode
from dataclasses import dataclass
from datetime import datetime, timedelta
from hmac import compare_digest, digest
import os
from pathlib import Path
import subprocess
from typing import Literal
from urllib.parse import urlsplit

from fastapi import Header, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, SecretStr

from harness import device_cli
from harness.api.errors import ApiError
from harness.api.local_devices import _evidence_key
from harness.contracts import ErrorCode, InvalidTransition, NotFound, canonical_json, new_id
from harness.device_labels import device_label
from harness.device_workspace import WorkspaceReadError, root_identity
from harness.folder_authority import FolderAuthority
from harness.local_devices import WORKSPACE_TTL


_SELECTION_TTL = timedelta(minutes=5)
_MAX_SELECTIONS = 32
_NO_STORE = {"Cache-Control": "no-store"}


class Choose(BaseModel):
    model_config = ConfigDict(extra="forbid")


class OpenFolder(Choose):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    selection_id: str = Field(pattern=r"^selection_[a-f0-9]{32}$")
    name: str = Field(min_length=1, max_length=100)
    permission: Literal["read"]


@dataclass(frozen=True)
class SelectedFolder:
    path: Path
    identity: str
    folder_id: str
    locator_id: str
    alias: str
    epoch: int
    expiry: datetime
    grant_expiry: datetime


def _mac(key, owner, purpose, value):
    payload = canonical_json([owner.scope_id, owner.actor_id, purpose, value]).encode()
    return digest(key, payload, "sha256")


def _credential(installation, owner, folder_id):
    secret = _mac(installation, owner, "device", folder_id)
    return "dara-device-" + urlsafe_b64encode(secret).rstrip(b"=").decode("ascii")


def _identity(path):
    try:
        return root_identity(path)
    except (OSError, ValueError, WorkspaceReadError):
        raise InvalidTransition("文件夹已变化或不支持本机读取，请重新选择。") from None


def bridge_server_matches(saved, current, *, allow_port_change=False):
    if saved == current:
        return True
    if not allow_port_change:
        return False
    for value in (saved, current):
        try:
            port = urlsplit(value).port
        except ValueError:
            return False
        if port is None or not 1 <= port <= 65535 or value != f"http://127.0.0.1:{port}/personal-device":
            return False
    return True


def _local_mapping(path, server, credential, row, selected, *, allow_port_change=False):
    if path.exists():
        state = device_cli._load_state(path)
        if (not bridge_server_matches(state.server, server, allow_port_change=allow_port_change)
                or not compare_digest(state.device_token.get_secret_value(), credential)):
            raise InvalidTransition("本机配对记录已变化，请检查原项目的设备设置。")
    else:
        state = device_cli._State(server=server, device_token=SecretStr(credential), selections=[])
    directory_id = row["directory_id"]
    prior = device_cli._load_root(path, directory_id)
    if prior is not None and prior != selected.identity:
        raise InvalidTransition("本机目录身份已变化，请检查原项目。")
    selection = device_cli._Selection(root=str(selected.path), alias=row["alias"], directory_id=directory_id)
    if prior is None:
        device_cli._remember_root(path, directory_id, selected.identity)
    if device_cli._load_root(path, directory_id) != selected.identity:
        raise InvalidTransition("本机目录身份记录不可用。")
    selections = [item for item in state.selections if item.directory_id != directory_id]
    if state.server != server or state.selections != [*selections, selection] or not path.exists():
        device_cli._save_state(path, state.model_copy(update={"server": server, "selections": [*selections, selection]}))


class FolderProjects:
    def __init__(self, system, owner, session, state_path, *, authority=None):
        self.remote = authority is not None
        self.authority = authority or FolderAuthority(system.local_devices, system.clock, owner)
        self.owner = owner
        self.session = session
        self.state_path = state_path
        self.clock = system.clock
        self.selections = {}

    def _expire(self):
        for choice, folder in tuple(self.selections.items()):
            if folder.epoch != self.session.epoch or folder.expiry <= self.clock():
                del self.selections[choice]

    async def choose(self, path, epoch):
        path = Path(path).absolute()
        identity = await asyncio.to_thread(_identity, path)
        key = await asyncio.to_thread(self.session.host_state.identity_key)
        folder_id = _mac(key, self.owner, "folder", identity).hex()
        locator_id = _mac(key, self.owner, "locator", os.path.normcase(str(path))).hex()
        try:
            alias = device_label(path.name)
        except ValueError:
            alias = "本地文件夹"
        now = self.clock()
        folder = SelectedFolder(path, identity, folder_id, locator_id, alias, epoch,
                                now + _SELECTION_TTL, now + WORKSPACE_TTL)
        existing_project = None
        expires = folder.grant_expiry
        prior = await self.authority.lookup(folder_id, locator_id, _credential(key, self.owner, folder_id))
        if prior:
            existing_project = prior["project"]
            expires = prior["binding"]["expires_at"]
        self._expire()
        if len(self.selections) >= _MAX_SELECTIONS:
            raise InvalidTransition("已有过多未完成的目录选择，请稍后重试。")
        ref = new_id("selection")
        self.selections[ref] = folder
        return {"selection_id": ref, "alias": alias, "permission": "read",
                "expires_at": folder.expiry.isoformat(), "access_expires_at": expires.isoformat(),
                "existing_project": existing_project}

    async def open(self, data, key, epoch):
        self._expire()
        folder = self.selections.get(data.selection_id)
        if folder is None or folder.epoch != epoch:
            raise InvalidTransition("目录选择已失效，请重新选择。")
        installation = await asyncio.to_thread(self.session.host_state.identity_key)
        if await asyncio.to_thread(_identity, folder.path) != folder.identity:
            raise InvalidTransition("文件夹已变化，请重新选择。")
        credential = _credential(installation, self.owner, folder.folder_id)
        receipt_id = _mac(installation, self.owner, "receipt", key).hex()
        fingerprint = _mac(installation, self.owner, "request", [folder.folder_id, data.name, data.permission]).hex()
        view = await self.authority.open(
            folder_id=folder.folder_id, locator_id=folder.locator_id, alias=folder.alias, name=data.name,
            credential=credential, receipt_id=receipt_id, fingerprint=fingerprint,
            selection_expiry=folder.expiry, grant_expiry=folder.grant_expiry,
        )
        project, binding = view["project"], view["binding"]
        try:
            if await asyncio.to_thread(_identity, folder.path) != folder.identity:
                raise InvalidTransition("文件夹已变化，请重新选择。")
            save = asyncio.create_task(asyncio.to_thread(
                _local_mapping, self.state_path(project["id"]), self.session.server, credential, binding, folder,
                allow_port_change=self.remote,
            ))
            try:
                await asyncio.shield(save)
            except asyncio.CancelledError:
                await save
                raise
        except (OSError, device_cli.DeviceError):
            raise ApiError(503, ErrorCode.INTERNAL, "无法保存本机目录记录，请用原操作重试。") from None
        view = await self.authority.grant(project["id"], credential)
        if view is None or view["status"] != "available":
            raise InvalidTransition("原项目的目录授权已失效，请检查原项目的设备设置。")
        binding = view["binding"]
        public = {field: binding[field] for field in ("id", "alias", "device_id", "project_id", "generation",
                                                     "status", "permission")}
        public["expires_at"] = binding["expires_at"].isoformat()
        return {"project": view["project"], "binding": public}


def install_folder_projects(app, *, system, owner, session, state_path, available, chooser, picker_lock, authority=None):
    folders = FolderProjects(system, owner, session, state_path, authority=authority)


    def authorize(request):
        if not available(request):
            raise NotFound("此入口仅限本人版网页。")

    @app.post("/me/local-folder-selections")
    async def choose(request: Request, data: Choose):
        authorize(request)
        async with session.lock:
            epoch = await session.require_live()
        if picker_lock.locked():
            raise InvalidTransition("请先完成当前目录选择。")
        async with picker_lock:
            try:
                selected = await asyncio.to_thread(chooser)
            except subprocess.TimeoutExpired:
                raise ApiError(408, ErrorCode.INVALID_REQUEST, "选择文件夹已超时，请重新选择。") from None
            except (OSError, subprocess.SubprocessError, ValueError):
                raise ApiError(503, ErrorCode.INTERNAL, "无法打开本机文件夹选择器。") from None
            if not selected or await request.is_disconnected():
                return JSONResponse({"selection": None}, headers=_NO_STORE)
            async with session.lock:
                if epoch != await session.require_live():
                    raise InvalidTransition("本机连接已变化，请重新选择。")
                view = await folders.choose(selected, epoch)
        return JSONResponse({"selection": view}, headers=_NO_STORE)

    @app.post("/projects/open-local-folder")
    async def open_local_folder(request: Request, data: OpenFolder, key: str | None = Header(None, alias="Idempotency-Key")):
        authorize(request)
        request_key = _evidence_key(key)
        async with picker_lock, session.lock:
            epoch = await session.require_live()
            if await request.is_disconnected():
                raise InvalidTransition("连接已关闭，请用原操作重试。")
            result = await folders.open(data, request_key, epoch)
        return JSONResponse(result, headers=_NO_STORE)

    app.state.local_folder_projects_available = available
