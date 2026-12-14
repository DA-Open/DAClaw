"""Owner-only, bounded local project metadata and text preview."""

import asyncio
from dataclasses import dataclass
from hashlib import sha256
from hmac import compare_digest, digest
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys

from fastapi import Query, Request
from fastapi.responses import JSONResponse

from harness import device_cli
from harness.contracts import InvalidRequest, InvalidTransition, NotFound, canonical_json
from harness.device_workspace import (
    MAX_PATH_BYTES, WorkspaceDirectoryChanged, WorkspaceReadError, _visible_name,
    list_workspace_directory as list_directory, read_selected_text_version, reveal_workspace_directory, root_identity,
    workspace_contains_credential,
)
from harness.local_devices import DeviceAuthenticationError, _binding_view, _device_view, _digest
from scripts.harness.local_folder_discovery import install_folder_discovery
from scripts.harness.local_folder_projects import Choose, _mac, bridge_server_matches


PAGE_SIZE = 100
TEXT_LIMIT = 64 * 1024
_RECENT_LIMIT = 8
_CURSOR = re.compile(r"f2:([1-9][0-9]{0,3}):([a-f0-9]{64}):([a-f0-9]{64})")
_NO_STORE = {"Cache-Control": "no-store"}


@dataclass(frozen=True)
class Grant:
    folder_id: str
    project_id: str
    binding_id: str
    binding_generation: int
    device_id: str
    device_generation: int
    credential_digest: str
    directory_id: str
    alias: str


@dataclass(frozen=True)
class LocalRoot:
    path: Path
    identity: str


def _relative(path, *, allow_root=False):
    if allow_root and not path:
        return path
    if (len(path.encode("utf-8")) > MAX_PATH_BYTES or not all(_visible_name(part) for part in path.split("/"))
            or workspace_contains_credential(path, "", "")):
        raise InvalidRequest("请选择授权根目录内的可见相对路径。")
    return path


def read_preview(root, path, *, expected_root):
    if not path.casefold().endswith((".txt", ".md")):
        raise InvalidRequest("预览仅支持不超过 64 KiB 的 UTF-8 文本。")
    raw, version = read_selected_text_version(root, path, expected_root=expected_root, limit=TEXT_LIMIT, allow_empty=True)
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise InvalidRequest("该文件无法作为 UTF-8 文本预览。") from None
    if "\0" in text or workspace_contains_credential(path, text, ""):
        raise InvalidRequest("该文件包含二进制数据或受保护内容，无法预览。")
    content_hash = sha256(raw).hexdigest()
    return {"path": path, "text": text, "version": sha256(f"{version}:{content_hash}".encode()).hexdigest(),
            "sha256": content_hash, "size_bytes": len(raw)}


def _windows_open_folder(path):
    os.startfile(path, "explore")


def _mac_open_folder(path):
    subprocess.run(["/usr/bin/open", "-R", str(path)], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                   stderr=subprocess.DEVNULL, check=True, timeout=5)


class FolderTree:
    def __init__(self, system, owner, session, state_path, opener, *, grant=None):
        self.store = system.dialogue.store if grant is None else None
        self.clock = system.clock
        self.owner = owner
        self.session = session
        self.state_path = state_path
        self.opener = opener
        self.remote_grant = grant
        self.writes_enabled = False
        self.write_history = None
        self.moves_enabled = False
        self.recycle_enabled = False
        self.revisions_enabled = False

    async def _grant(self, project_id):
        if self.remote_grant is not None:
            return await self.remote_grant(project_id)
        async with self.store.transaction() as tx:
            project = await tx.owned("projects", project_id, self.owner)
            rows = await tx.rows("local_folder_projects", {"project_id": project_id}, limit=1)
            if not rows:
                return project, None, "unbound"
            link = await tx.owned("local_folder_projects", rows[0]["id"], self.owner)
            device = await tx.owned("local_devices", link["device_id"], self.owner)
            binding = await tx.owned("workspace_bindings", link["binding_id"], self.owner)
        if (binding["project_id"] != project_id or device["project_id"] != project_id
                or binding["device_id"] != device["id"]):
            raise NotFound("此项目的本机目录不可用。")
        grant = Grant(link["id"], project_id, binding["id"], binding["generation"], device["id"],
                      device["generation"], device["credential_digest"], binding["directory_id"], binding["alias"])
        now = self.clock()
        states = (_device_view(device, now)["status"], _binding_view(binding, now)["status"])
        if "revoked" in states or "pending" in states:
            status = "revoked"
        elif "expired" in states:
            status = "expired"
        else:
            status = "available"
        return project, grant, status

    def _local_root(self, grant):
        try:
            path = self.state_path(grant.project_id)
            state = device_cli._State.model_validate_json(device_cli._read_private_state(path))
            credential = _digest(state.device_token.get_secret_value(), "dara-device-")
            if (not bridge_server_matches(state.server, self.session.server, allow_port_change=self.remote_grant is not None)
                    or not compare_digest(credential, grant.credential_digest)):
                return None, "root_unavailable"
            selection = next((item for item in state.selections if item.directory_id == grant.directory_id), None)
            expected = device_cli._load_root(path, grant.directory_id)
            if not selection or not expected:
                return None, "root_unavailable"
            installation = self.session.host_state.existing_identity_key()
            if installation is None:
                return None, "root_unavailable"
            if not compare_digest(_mac(installation, self.owner, "folder", expected).hex(), grant.folder_id):
                return None, "root_changed"
            root = Path(selection.root)
            if root_identity(root) != expected:
                return None, "root_changed"
        except (OSError, ValueError, WorkspaceReadError, device_cli.DeviceError, sqlite3.Error,
                DeviceAuthenticationError, InvalidTransition):
            return None, "root_unavailable"
        return LocalRoot(root, expected), "available"

    async def _connection_epoch(self):
        async with self.session.lock:
            return await self.session.require_live()

    async def status(self, project_id):
        _, grant, status = await self._grant(project_id)
        local = None
        if status == "available":
            try:
                epoch = await self._connection_epoch()
            except InvalidTransition:
                status = "disconnected"
            else:
                local, status = await asyncio.to_thread(self._local_root, grant)
                _, checked, latest = await self._grant(project_id)
                if latest != "available":
                    status = latest
                elif epoch != self.session.epoch or checked != grant:
                    status = "disconnected"
        view = {"status": status, "alias": grant.alias if grant else None}
        if status == "available":
            view["can_reveal"] = self.opener is not None
        if self.remote_grant is not None:
            view["remote_project"] = True
            if status == "expired":
                view["can_request_renewal"] = True
        if self.writes_enabled and status == "available":
            view["can_request_write"] = True
        if self.write_history is not None and local is not None and status == "available":
            try:
                if await asyncio.to_thread(self.write_history, grant, local):
                    await self._finish(project_id, grant, epoch, local)
                    view["can_review_writes"] = True
            except WorkspaceReadError:
                pass
            except (InvalidTransition, NotFound):
                return {"status": "disconnected", "alias": None}
        if self.moves_enabled and status == "available":
            view["can_request_move"] = True
        if self.recycle_enabled and status == "available":
            view["can_request_recycle"] = True
        if self.revisions_enabled and status == "available":
            view["can_request_revision"] = True
        return view

    async def _start(self, project_id):
        _, grant, status = await self._grant(project_id)
        if status != "available":
            raise InvalidTransition("此项目的本机文件夹授权当前不可用。")
        epoch = await self._connection_epoch()
        local, _ = await asyncio.to_thread(self._local_root, grant)
        if local is None:
            raise InvalidTransition("本机目录已变化或不可达，请检查原文件夹。")
        return grant, epoch, local

    async def _finish(self, project_id, grant, epoch, local):
        try:
            current_root = await asyncio.to_thread(root_identity, local.path)
        except WorkspaceReadError:
            current_root = None
        if current_root != local.identity:
            raise InvalidTransition("本机目录已变化或不可达，请刷新文件区。")
        if await self._connection_epoch() != epoch:
            raise InvalidTransition("本机连接已变化，请刷新文件区。")
        _, current, status = await self._grant(project_id)
        if status != "available" or current != grant or epoch != self.session.epoch:
            raise InvalidTransition("项目文件夹授权已变化，请刷新文件区。")

    def _page_mac(self, grant, epoch, path, offset, revision):
        payload = canonical_json(["f2", grant.project_id, grant.binding_id, grant.binding_generation, grant.device_id,
                                  grant.device_generation, epoch, path, offset, revision]).encode()
        return digest(self.session.probe_secret, payload, "sha256").hex()

    async def entries(self, project_id, path, cursor):
        path = _relative(path, allow_root=True)
        grant, epoch, local = await self._start(project_id)
        try:
            entries, revision, skipped, limited = await asyncio.to_thread(
                list_directory, local.path, path, expected_root=local.identity, text_limit=TEXT_LIMIT,
            )
        except WorkspaceDirectoryChanged:
            raise InvalidTransition("目录在读取中有变化，请从第一页重试。") from None
        except WorkspaceReadError:
            raise NotFound("此目录已移动或无法读取。") from None
        offset = 0
        if cursor:
            match = _CURSOR.fullmatch(cursor)
            if not match:
                raise InvalidTransition("目录页已失效，请从第一页重新读取。")
            offset = int(match[1])
            if (match[2] != revision or offset % PAGE_SIZE or offset >= len(entries)
                    or not compare_digest(match[3], self._page_mac(grant, epoch, path, offset, revision))):
                raise InvalidTransition("目录页已失效，请从第一页重新读取。")
        end = offset + PAGE_SIZE
        next_cursor = (f"f2:{end}:{revision}:{self._page_mac(grant, epoch, path, end, revision)}"
                       if end < len(entries) else None)
        await asyncio.to_thread(self._remember_opened, project_id)
        await self._finish(project_id, grant, epoch, local)
        return {"path": path, "entries": entries[offset:end], "next_cursor": next_cursor,
                "skipped": skipped, "limited": limited}

    async def preview(self, project_id, path):
        path = _relative(path)
        grant, epoch, local = await self._start(project_id)
        try:
            result = await asyncio.to_thread(read_preview, local.path, path, expected_root=local.identity)
        except WorkspaceReadError:
            raise NotFound("文件已移动、不可读或超出 64 KiB 的预览限制。") from None
        await self._finish(project_id, grant, epoch, local)
        return result

    async def reveal(self, project_id):
        if self.opener is None:
            raise InvalidTransition("当前平台不提供本机文件夹定位。")
        grant, epoch, local = await self._start(project_id)
        async with self.session.lock:
            if epoch != await self.session.require_live():
                raise InvalidTransition("本机连接已变化，请刷新文件区。")
            _, current, status = await self._grant(project_id)
            if status != "available" or current != grant:
                raise InvalidTransition("项目文件夹授权已变化，请刷新文件区。")
            try:
                await asyncio.to_thread(reveal_workspace_directory, local.path, expected_root=local.identity, opener=self.opener)
            except (OSError, subprocess.SubprocessError, WorkspaceReadError):
                raise InvalidTransition("找不到或无法打开已授权的本机目录。") from None
        return {"opened": True}

    def _recent_db(self, db):
        db.execute("CREATE TABLE IF NOT EXISTS recent_folders (owner TEXT, project TEXT, opened TEXT NOT NULL, "
                   "PRIMARY KEY(owner, project))")

    def _remember_opened(self, project_id):
        with self.session.host_state._connect() as db, db:
            self._recent_db(db)
            owner = self.session.owner
            db.execute("INSERT OR REPLACE INTO recent_folders VALUES (?,?,?)",
                       (owner, project_id, self.clock().isoformat()))
            db.execute("DELETE FROM recent_folders WHERE owner=? AND project NOT IN "
                       "(SELECT project FROM recent_folders WHERE owner=? ORDER BY opened DESC, project LIMIT ?)",
                       (owner, owner, _RECENT_LIMIT))

    def _recents(self):
        if not self.session.host_state.path.exists():
            return []
        with self.session.host_state._connect(read_only=True) as db:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE name='recent_folders' AND type='table'").fetchone():
                return []
            return db.execute("SELECT project, opened FROM recent_folders WHERE owner=? "
                              "ORDER BY opened DESC, project LIMIT ?", (self.session.owner, _RECENT_LIMIT)).fetchall()

    async def recent(self):
        items = []
        for project_id, opened in await asyncio.to_thread(self._recents):
            try:
                project, grant, _ = await self._grant(project_id)
            except NotFound:
                continue
            if grant:
                items.append({"id": project_id, "name": project["name"], "alias": grant.alias, "opened_at": opened})
        return {"items": items}


def install_folder_tree(app, *, system, owner, session, state_path, available, reveal, grant=None):
    opener = reveal
    if opener is None:
        if os.name == "nt":
            opener = _windows_open_folder
        elif sys.platform == "darwin":
            opener = _mac_open_folder
    tree = FolderTree(system, owner, session, state_path, opener, grant=grant)

    def authorize(request):
        if not available(request):
            raise NotFound("此入口仅限本人版网页。")

    @app.get("/projects/{project_id}/local-folder")
    async def status(project_id: str, request: Request):
        authorize(request)
        return JSONResponse(await tree.status(project_id), headers=_NO_STORE)

    @app.get("/projects/{project_id}/local-folder/entries")
    async def entries(project_id: str, request: Request, path: str = Query("", max_length=MAX_PATH_BYTES),
                      cursor: str | None = Query(None, max_length=150)):
        authorize(request)
        return JSONResponse(await tree.entries(project_id, path, cursor), headers=_NO_STORE)

    @app.get("/projects/{project_id}/local-folder/preview")
    async def preview(project_id: str, request: Request, path: str = Query(..., max_length=MAX_PATH_BYTES)):
        authorize(request)
        return JSONResponse(await tree.preview(project_id, path), headers=_NO_STORE)

    @app.post("/projects/{project_id}/local-folder/reveal")
    async def show_root(project_id: str, request: Request, data: Choose):
        authorize(request)
        return JSONResponse(await tree.reveal(project_id), headers=_NO_STORE)

    @app.get("/me/local-folder-projects/recent")
    async def recent(request: Request):
        authorize(request)
        return JSONResponse(await tree.recent(), headers=_NO_STORE)

    app.state.local_folder_tree_available = available
    install_folder_discovery(app, tree, authorize, available, _relative)
    return tree
