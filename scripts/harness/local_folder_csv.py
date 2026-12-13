"""Review a verified CSV and hand off one authorized write to the device exporter."""

import asyncio
from argparse import ArgumentParser
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from types import SimpleNamespace
from urllib.parse import urlsplit

from fastapi import Header, Request
from fastapi.responses import JSONResponse
from pydantic import Field

from harness import device_cli
from harness.api.device_exports import PREFIX
from harness.contracts import InvalidRequest, InvalidTransition, NotFound
from harness.device_export_workspace import MAX_EXPORT_BYTES, OUTPUT_DIRECTORY, export_directory, valid_export_name
from harness.device_workspace import WorkspaceReadError
from harness.device_workspace_writes import WriteIntent
from scripts.harness.local_folder_reports import _Apply, _Preview as _ReportPreview
from scripts.harness.local_folder_tree import _NO_STORE
from scripts.harness.local_folder_write_routes import _operation_key


class _Preview(_ReportPreview):
    sha256: str = Field(pattern=r"^[a-f0-9]{64}$")


def _directory_identity(root):
    with export_directory(root.path, root.identity) as folder:
        return folder.identity


def _read_journal(state, export_id, grant, local):
    if not re.fullmatch(r"export_[a-f0-9]{32}", export_id):
        raise NotFound("找不到这条 CSV 操作。")
    try:
        with device_cli._private_operation(state, ".exports", export_id) as file:
            journal = device_cli._ExportJournal.model_validate_json(device_cli._read_private_state(file))
    except (ValueError, OSError, device_cli.DeviceError):
        raise NotFound("找不到这条 CSV 操作。") from None
    if (journal.export_id != export_id or journal.format != "csv" or journal.revision
            or journal.directory_id != grant.directory_id or journal.root_identity != local.identity):
        raise NotFound("找不到这条 CSV 操作。")
    return journal


def _save_journal(state, grant, local, selection, folder_id, operation):
    journal = device_cli._ExportJournal(
        export_id=operation["export_id"], request_hash=operation["request_hash"],
        directory_id=grant.directory_id, directory_identity=folder_id, root_identity=local.identity,
        filename=selection.filename, destination_digest=operation["destination_digest"],
        format="csv", sha256=selection.sha256, size_bytes=operation["size_bytes"],
    )
    with device_cli._private_operation(state, ".exports", journal.export_id) as file:
        if file.exists():
            previous = device_cli._ExportJournal.model_validate_json(device_cli._read_private_state(file))
            if (previous.intent() != journal.intent() or previous.filename != journal.filename
                    or previous.root_identity != journal.root_identity
                    or previous.directory_identity != journal.directory_identity):
                raise InvalidTransition("原导出记录的目标已经变化。")
        else:
            device_cli._save_export(file, journal)
    return journal


def _device_operation(state, upstream, actor, action, journal):
    # Run the existing fixed export command privately. Its terminal diagnostics
    # can contain a local path and are intentionally kept out of service logs.
    env_keys = {"systemroot", "windir", "path", "temp", "tmp", "home", "userprofile", "localappdata", "appdata", "pythonpath"}
    env = {key: value for key, value in os.environ.items() if key.lower() in env_keys}
    env["DARA_DEVICE_USER_TOKEN"] = actor
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONNOUSERSITE"] = "1"
    args = [sys.executable, "-B", "-s", "-m", "scripts.harness.local_folder_csv",
            str(state), upstream, action, journal.export_id]
    try:
        result = subprocess.run(args, env=env, input=b"", capture_output=True, timeout=38, check=False,
                                creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
        if result.returncode == 0:
            value = json.loads(result.stdout)
            if (value.get("export_id") == journal.export_id and value.get("request_hash") == journal.request_hash
                    and value.get("sha256") == journal.sha256):
                receipt = value.get("receipt")
                return {"export_id": journal.export_id, "status": value["status"],
                        "reason": "confirmation_not_started" if value.get("bridge_preflight_refused") is True else None,
                        "sha256": journal.sha256, "path": OUTPUT_DIRECTORY + "/" + journal.filename,
                        "receipt": {name: receipt.get(name) for name in ("outcome", "sha256")} if receipt else None}
    except (subprocess.TimeoutExpired, OSError, ValueError, AttributeError, KeyError):
        pass
    return {"export_id": journal.export_id, "status": "unknown", "receipt": None}


def install_local_csv(app, *, tree, writes, authority, available, browser_token):
    if writes is None or os.environ.get("DARA_ENABLE_LOCAL_FOLDER_REPORT_EXPORTS") != "1":
        return False
    base = "/projects/{project_id}/local-folder/csv-export"

    async def authorized(request, project):
        if not available(request):
            raise NotFound("此操作需要原项目设备账号。")
        if (await authority.user_api("GET", "/dialogue/skills")).get("device_export") != 1:
            raise NotFound("当前账号未启用设备导出。")
        return await tree._start(project)

    async def prepare(request, project, data, operation_key):
        if not valid_export_name(data.filename) or Path(data.filename).suffix.lower() != ".csv":
            raise InvalidRequest("请输入当前项目中一个新的 .csv 文件名。")
        grant, epoch, local = await authorized(request, project)
        try:
            folder_id = await asyncio.to_thread(_directory_identity, local)
        except (OSError, WorkspaceReadError):
            raise InvalidTransition("请先核对并建立项目的 DaraExports 文件夹。") from None
        credential = await asyncio.to_thread(authority.saved_credential, project)
        if credential is None:
            raise NotFound("找不到原设备的有效记录。")
        destination = device_cli._export_destination(grant.binding_id, grant.directory_id, local.identity, folder_id, data.filename)
        view = await authority.device_api(PREFIX + "/prepare", credential, {
            "conversation_id": data.conversation_id, "message_id": data.message_id, "artifact_id": data.artifact_id,
            "binding_id": grant.binding_id, "destination_digest": destination,
        }, key=operation_key, expected=(201,))
        expected = {
            "project_id": project, "conversation_id": data.conversation_id, "message_id": data.message_id,
            "artifact_id": data.artifact_id, "binding_id": grant.binding_id, "directory_id": grant.directory_id,
            "destination_digest": destination, "format": "csv", "sha256": data.sha256,
        }
        if (any(view.get(name) != value for name, value in expected.items())
                or not re.fullmatch(r"export_[a-f0-9]{32}", str(view.get("export_id", "")))
                or not re.fullmatch(r"[a-f0-9]{64}", str(view.get("request_hash", "")))
                or type(view.get("size_bytes")) is not int or not 0 < view["size_bytes"] <= MAX_EXPORT_BYTES):
            raise InvalidTransition("核验结果或授权与本次选择不同，请刷新原结果。")
        await tree._finish(project, grant, epoch, local)
        current_folder = await asyncio.to_thread(_directory_identity, local)
        if folder_id != current_folder:
            raise InvalidTransition("另存目录已变化，请重新核对。")
        journal = await asyncio.to_thread(_save_journal, tree.state_path(project), grant, local, data, folder_id, view)
        row_count = view.get("row_count")
        return {"export_id": journal.export_id, "status": view["status"], "sha256": journal.sha256,
                "size_bytes": journal.size_bytes, "path": OUTPUT_DIRECTORY + "/" + data.filename,
                "preview": view.get("preview", ""),
                "row_count": row_count if type(row_count) is int and row_count >= 0 else None}

    async def perform(project, export_id, request, action):
        grant, epoch, local = await authorized(request, project)
        if action == "run" and (await writes.view(project))["permission"] != "writable":
            raise InvalidTransition("请先在此项目显式开启本机写权限。")
        file = tree.state_path(project)
        journal = await asyncio.to_thread(_read_journal, file, export_id, grant, local)
        token = browser_token()
        if not token:
            raise NotFound("此操作需要原项目用户认证。")
        await tree._finish(project, grant, epoch, local)
        return JSONResponse(await asyncio.to_thread(_device_operation, file, str(authority.upstream), token, action, journal),
                            headers=_NO_STORE)

    @app.get(base)
    async def access(project_id: str, request: Request):
        grant, epoch, local = await authorized(request, project_id)
        try:
            await asyncio.to_thread(_directory_identity, local)
            ready = True
        except (OSError, WorkspaceReadError):
            ready = False
        await tree._finish(project_id, grant, epoch, local)
        return JSONResponse(await writes.view(project_id) | {"directory_ready": ready}, headers=_NO_STORE)

    @app.post(base + "/initialize")
    async def initialize(project_id: str, data: _Apply, request: Request,
                         key: str | None = Header(None, alias="Idempotency-Key")):
        if not data.confirm:
            raise InvalidRequest("请明确确认建立 DaraExports 文件夹。")
        grant, epoch, local = await authorized(request, project_id)
        # Both the F4 directory receipt and the native directory handle must agree.
        result = await writes.operation(project_id, "csv-dir-" + _operation_key(key),
                                        WriteIntent("mkdir", OUTPUT_DIRECTORY))
        if result.status != "applied" and result.reason != "target_exists":
            if result.reason in {"private_state_requires_same_volume", "private_state_unavailable"}:
                raise InvalidTransition("此卷无法建立当前用户专有的操作目录。请核对 NTFS 和本机权限。")
            raise InvalidTransition("未能建立导出目录，请核对本机写权限。")
        try:
            await asyncio.to_thread(_directory_identity, local)
        except (OSError, WorkspaceReadError):
            raise InvalidTransition("现有同名对象不是可用的导出目录。") from None
        await tree._finish(project_id, grant, epoch, local)
        return JSONResponse({"directory_ready": True}, headers=_NO_STORE)

    @app.post(base + "/preview")
    async def preview(project_id: str, data: _Preview, request: Request,
                      key: str | None = Header(None, alias="Idempotency-Key")):
        return JSONResponse(await prepare(request, project_id, data, _operation_key(key)), headers=_NO_STORE)

    @app.post(base + "/{export_id}/apply")
    async def apply(project_id: str, export_id: str, data: _Apply, request: Request):
        if not data.confirm:
            raise InvalidRequest("请确认另存本次已核验的 CSV。")
        return await perform(project_id, export_id, request, "run")

    @app.get(base + "/{export_id}")
    async def status(project_id: str, export_id: str, request: Request):
        return await perform(project_id, export_id, request, "status")

    @app.delete(base + "/{export_id}")
    async def cancel(project_id: str, export_id: str, request: Request):
        return await perform(project_id, export_id, request, "cancel")

    return True


def _device_child():
    parser = ArgumentParser(description="Private bridge handoff for one confirmed CSV.")
    parser.add_argument("state", type=Path)
    parser.add_argument("upstream")
    parser.add_argument("action", choices=("run", "status", "cancel"))
    parser.add_argument("operation")
    args = parser.parse_args()
    upstream = urlsplit(args.upstream)
    if (not upstream.hostname or upstream.username or upstream.password or upstream.query or upstream.fragment
            or upstream.path.rstrip("/") or not (
                upstream.scheme == "https" or upstream.scheme == "http" and upstream.hostname == "127.0.0.1"
            ) or not re.fullmatch(r"export_[a-f0-9]{32}", args.operation)):
        raise ValueError("Invalid private export target.")
    actor = device_cli._user_token()
    # F1 keeps a bridge-local probe URL in the device record. The already
    # validated direct authority is used only for this child and never persisted.
    saved = device_cli._load_state(args.state)
    device = saved.model_copy(update={"server": args.upstream.rstrip("/")})
    with device_cli._private_operation(args.state, ".exports", args.operation) as journal_path:
        journal = device_cli._ExportJournal.model_validate_json(device_cli._read_private_state(journal_path))
        if journal.format != "csv" or journal.revision:
            raise ValueError("Invalid private CSV journal.")
        command = SimpleNamespace(export=args.operation, export_command=args.action, confirm=True)
        try:
            result = device_cli._perform_export(args.state, journal_path, device, actor, command, journal)
        except (device_cli.DeviceError, WorkspaceReadError, OSError, RuntimeError):
            # Separate an authoritative no-permit state from a possibly
            # materialized write. Looking up status cannot begin a new export.
            result = device_cli._export_call(device, actor, "status", journal.intent())
            if result.get("status") in {"prepared", "approved"}:
                result["bridge_preflight_refused"] = True
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    _device_child()
