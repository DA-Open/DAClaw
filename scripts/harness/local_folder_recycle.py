"""User-confirmed, resumable small batches of reversible local file recovery."""

import asyncio
from dataclasses import asdict
from datetime import datetime, timedelta
from hashlib import sha256
import json
import os
from typing import Annotated

from fastapi import Header, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from harness.contracts import IdempotencyConflict, InvalidRequest, InvalidTransition, NotFound, canonical_json
from harness.device_workspace import MAX_PATH_BYTES, WorkspaceReadError
from harness.device_workspace_writes import WriteIntent, WriteScope
from scripts.harness.local_folder_tree import _NO_STORE, _relative

_LIMIT = 8
_RECENT = 20
_RECOVERY = timedelta(days=7)
PathText = Annotated[str, Field(min_length=1, max_length=MAX_PATH_BYTES)]


class _Paths(BaseModel):
    model_config = ConfigDict(extra="forbid")
    paths: list[PathText] = Field(min_length=1, max_length=_LIMIT)


class _Item(BaseModel):
    model_config = ConfigDict(extra="forbid")
    path: PathText
    version: str = Field(pattern=r"^[a-f0-9]{64}$")


def _unique_paths(paths):
    normalized = [_relative(path) for path in paths]
    if len({os.path.normcase(path) for path in normalized}) != len(normalized):
        raise InvalidRequest("回收清单不能重复包含同一文件。")
    return normalized


def _child_key(batch, index, kind, key=""):
    return "recycle-" + sha256(canonical_json([batch, index, kind, key]).encode()).hexdigest()


class LocalRecycle:
    def __init__(self, tree, writes):
        self.tree, self.writes = tree, writes
        self.host = tree.session.host_state

    def _records(self, owner, batch=None, files=None, now=None):
        with self.host._connect() as db, db:
            db.execute("CREATE TABLE IF NOT EXISTS recycle_batches (owner TEXT, k TEXT, created TEXT, "
                       "files TEXT, PRIMARY KEY(owner,k))")
            if batch is None:
                rows = db.execute("SELECT k, created, files FROM recycle_batches WHERE owner=? "
                                  "ORDER BY created DESC,k LIMIT ?", (owner, _RECENT)).fetchall()
                return [(key, datetime.fromisoformat(created), json.loads(blob)) for key, created, blob in rows]
            if files is not None:
                db.execute("INSERT OR IGNORE INTO recycle_batches VALUES (?,?,?,?)",
                           (owner, batch, now.isoformat(), canonical_json(files)))
            row = db.execute("SELECT created, files FROM recycle_batches WHERE owner=? AND k=?", (owner, batch)).fetchone()
            if row is None:
                raise NotFound("未找到本项目的回收操作。")
            recorded = json.loads(row[1])
            if files is not None and files != recorded:
                raise IdempotencyConflict("原操作键对应另一份文件或版本清单。")
            return batch, datetime.fromisoformat(row[0]), recorded

    def _restores(self, owner, batch, index, key=None):
        with self.host._connect() as db, db:
            db.execute("CREATE TABLE IF NOT EXISTS recycle_restores (owner TEXT, batch TEXT, item INTEGER, k TEXT, "
                       "PRIMARY KEY(owner,batch,item,k))")
            if key is not None:
                db.execute("INSERT OR IGNORE INTO recycle_restores VALUES (?,?,?,?)", (owner, batch, index, key))
            return [row[0] for row in db.execute(
                "SELECT k FROM recycle_restores WHERE owner=? AND batch=? AND item=? ORDER BY rowid DESC",
                (owner, batch, index),
            )]

    async def _begin(self, project):
        grant, epoch, local = await self.tree._start(project)
        owner = canonical_json([self.tree.session.owner, project, grant.binding_id, grant.binding_generation,
                                grant.device_generation, local.identity])
        return owner, grant, epoch, local

    def _scope(self, grant, local):
        return WriteScope(local.path, local.identity, grant.binding_id, grant.binding_generation)

    async def preview(self, project, paths):
        _, grant, epoch, local = await self._begin(project)
        scope = self._scope(grant, local)

        def probe():
            result = []
            for path in paths:
                try:
                    view = self.writes.writer.inspect(scope, path)
                except WorkspaceReadError:
                    raise InvalidTransition("文件已变化、不可读或超出回收大小限制，请刷新。") from None
                if view.kind != "file":
                    raise InvalidRequest("此入口仅回收普通文件。")
                result.append({"path": path, "version": view.version, "size_bytes": view.size})
            return result

        result = await asyncio.to_thread(probe)
        await self.tree._finish(project, grant, epoch, local)
        return result

    async def _view(self, project, owner, record, *, act=False):
        batch, created, files = record
        items = []
        for index, file in enumerate(files):
            key = _child_key(batch, index, "recycle")
            intent = WriteIntent("recycle", file["path"], expected_version=file["version"]) if act else None
            try:
                result = await self.writes.operation(project, key, intent)
                item = asdict(result)
                if result.reason == "operation_missing" and not act:
                    item["status"] = "pending"
            except (InvalidTransition, NotFound):
                item = {"status": "unknown", "reason": "authorization_changed"}
            restoring = await asyncio.to_thread(self._restores, owner, batch, index)
            for restore_key in restoring:
                restored = await self.writes.operation(project, restore_key)
                if restored.status == "applied":
                    item = {"status": "restored", "reason": None}
                    break
                if restored.status == "unknown":
                    item = {"status": "unknown", "reason": restored.reason}
            items.append({"path": file["path"], "version": file["version"], "index": index,
                          "status": item["status"], "reason": item["reason"]})
        return {"id": batch, "created_at": created.isoformat(), "restore_until": (created + _RECOVERY).isoformat(),
                "items": items}

    async def create(self, project, batch, files):
        owner, grant, epoch, local = await self._begin(project)
        if self.writes._matching_access(project, grant, epoch, local) is None:
            raise InvalidTransition("请先启用本项目的本机写权限。")
        record = await asyncio.to_thread(self._records, owner, batch, files, self.tree.clock())
        result = await self._view(project, owner, record, act=True)
        await self.tree._finish(project, grant, epoch, local)
        return result

    async def status(self, project, batch):
        owner, grant, epoch, local = await self._begin(project)
        result = await self._view(project, owner, await asyncio.to_thread(self._records, owner, batch))
        await self.tree._finish(project, grant, epoch, local)
        return result

    async def list(self, project):
        owner, grant, epoch, local = await self._begin(project)
        rows = await asyncio.to_thread(self._records, owner)
        await self.tree._finish(project, grant, epoch, local)
        return [{"id": batch, "created_at": created.isoformat(), "total": len(files)}
                for batch, created, files in rows]

    async def restore(self, project, batch, index, key):
        owner, grant, epoch, local = await self._begin(project)
        _, created, files = await asyncio.to_thread(self._records, owner, batch)
        if not 0 <= index < len(files):
            raise NotFound("未找到该文件的回收回执。")
        previous = _child_key(batch, index, "recycle")
        restore_key = _child_key(batch, index, "restore", key)
        if created + _RECOVERY <= self.tree.clock():
            # A response can have been lost at the deadline. A post-deadline
            # retry may only read back an operation that already exists.
            result = await self.writes.operation(project, restore_key)
            if result.reason == "operation_missing":
                raise InvalidTransition("网页恢复期限已过。受保护副本仍保存在本机。")
        else:
            await asyncio.to_thread(self._restores, owner, batch, index, restore_key)
            result = await self.writes.operation(project, restore_key, WriteIntent("undo", previous_id=previous))
        await self.tree._finish(project, grant, epoch, local)
        return asdict(result)


def install_folder_recycle(app, tree, writes, authorize):
    if os.environ.get("DARA_ENABLE_LOCAL_FOLDER_RECYCLE") != "1":
        return
    from scripts.harness.local_folder_write_routes import _Confirmation, _confirmed_body, _operation_key

    class Batch(_Confirmation):
        files: list[_Item] = Field(min_length=1, max_length=_LIMIT)

    recycle = LocalRecycle(tree, writes)
    tree.recycle_enabled = True
    base = "/projects/{project_id}/local-folder/recycle"

    @app.get(base + "/batches")
    async def listing(project_id: str, request: Request):
        authorize(request)
        return JSONResponse({"items": await recycle.list(project_id)}, headers=_NO_STORE)

    @app.post(base + "/preview")
    async def preview(project_id: str, data: _Paths, request: Request):
        authorize(request)
        return JSONResponse({"files": await recycle.preview(project_id, _unique_paths(data.paths))}, headers=_NO_STORE)

    @app.post(base + "/batches")
    async def create(project_id: str, request: Request, key: str | None = Header(None, alias="Idempotency-Key")):
        authorize(request)
        key = _operation_key(key)
        data = await _confirmed_body(request, Batch, 8192)
        _unique_paths([file.path for file in data.files])
        record = await recycle.create(project_id, key, [file.model_dump() for file in data.files])
        return JSONResponse(record, headers=_NO_STORE)

    @app.get(base + "/batches/{batch}")
    async def status(project_id: str, batch: str, request: Request):
        authorize(request)
        return JSONResponse(await recycle.status(project_id, _operation_key(batch)), headers=_NO_STORE)

    @app.post(base + "/batches/{batch}/restore/{index}")
    async def restore(project_id: str, batch: str, index: int, request: Request,
                      key: str | None = Header(None, alias="Idempotency-Key")):
        authorize(request)
        await _confirmed_body(request, _Confirmation, 256)
        result = await recycle.restore(project_id, _operation_key(batch), index, _operation_key(key))
        return JSONResponse(result, headers=_NO_STORE)
