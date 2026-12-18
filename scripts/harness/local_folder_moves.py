"""Move one authorized regular file on its original NTFS volume."""

import asyncio
from dataclasses import asdict
import os
from pathlib import Path

from fastapi import Header, Query, Request
from fastapi.responses import JSONResponse
from pydantic import Field

from harness import device_cli
from harness.contracts import InvalidRequest, InvalidTransition
from harness.device_workspace import MAX_PATH_BYTES, WorkspaceReadError
from harness.device_workspace_writes import EntryVersion, WriteIntent, WriteScope
from scripts.harness.local_folder_tree import _NO_STORE, _relative
from scripts.harness.local_folder_write_routes import _Confirmation, _confirmed_body, _public_operation_key


_MAX_LOCAL_RECORDS = 128
_TABLES = {".csv", ".xlsx"}


class _Move(_Confirmation):
    path: str = Field(min_length=1, max_length=MAX_PATH_BYTES)
    target: str = Field(min_length=1, max_length=MAX_PATH_BYTES)
    expected_version: str = Field(pattern=r"^[a-f0-9]{64}$")


def _recorded_table(state_path, local, grant, relative):
    target = local.path.joinpath(*relative.split("/"))
    if target.suffix.lower() not in _TABLES:
        return "not_table"
    directory = state_path.with_name(state_path.name + ".table-sync")
    try:
        from harness._device_workspace_winwrite import private_tree

        with private_tree(directory), os.scandir(directory) as entries:
            for index, entry in enumerate(entries):
                if index >= _MAX_LOCAL_RECORDS:
                    break
                if not entry.name.endswith(".json") or not device_cli._SOURCE_ID.fullmatch(Path(entry.name).stem):
                    continue
                attrs = entry.stat(follow_symlinks=False).st_file_attributes
                if attrs & 0x400:
                    continue
                row = device_cli._saved_table(Path(entry.path))
                if (row and row.source == Path(entry.name).stem and row.sync_id and device_cli._SYNC_ID.fullmatch(row.sync_id)
                        and row.project == grant.project_id and row.workspace == grant.binding_id
                        and row.directory_id == grant.directory_id and Path(row.filename) == target):
                    return "local_record"
    except (OSError, device_cli.DeviceError):
        pass
    return "unknown"


def install_folder_moves(app, tree, writes, authorize):
    if os.environ.get("DARA_ENABLE_LOCAL_FOLDER_MOVES") != "1":
        return
    tree.moves_enabled = True
    base = "/projects/{project_id}/local-folder/writes/move"

    @app.get(base)
    async def move_source(project_id: str, request: Request, path: str = Query(..., max_length=MAX_PATH_BYTES)):
        authorize(request)
        path = _relative(path)
        grant, epoch, local = await tree._start(project_id)
        scope = WriteScope(local.path, local.identity, grant.binding_id, grant.binding_generation)
        try:
            observed: EntryVersion = await asyncio.to_thread(writes.writer.inspect, scope, path)
        except WorkspaceReadError as exc:
            if str(exc) == "unsupported_file_metadata":
                raise InvalidTransition("此文件有无法安全保留的 Windows 文件属性或数据流，仅可预览。") from None
            if str(exc) in {"unsupported_volume", "private_state_unavailable", "private_state_requires_same_volume"}:
                raise InvalidTransition("此卷无法建立安全的本机写入记录，文件仍可预览。") from None
            raise InvalidTransition("无法核对文件，可能已被外部移动、占用或超出限制。") from None
        except OSError:
            raise InvalidTransition("无法核对文件，可能已被外部移动、占用或超出限制。") from None
        hint = await asyncio.to_thread(_recorded_table, tree.state_path(project_id), local, grant, path)
        await tree._finish(project_id, grant, epoch, local)
        return JSONResponse({"path": path, "kind": observed.kind, "expected_version": observed.version,
                             "table_binding": hint}, headers=_NO_STORE)

    @app.post(base)
    async def move(project_id: str, request: Request, key: str | None = Header(None, alias="Idempotency-Key")):
        authorize(request)
        key = _public_operation_key(key)
        payload = await _confirmed_body(request, _Move, 8192)
        source, target = _relative(payload.path), _relative(payload.target)
        command = WriteIntent("move", source, payload.expected_version, target=target)
        result = await writes.operation(project_id, key, command)
        return JSONResponse(asdict(result), headers=_NO_STORE)
