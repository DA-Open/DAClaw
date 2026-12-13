"""Browser approvals for one foreground table sync and the fixed CSV recipe."""

import asyncio
from contextlib import contextmanager
from hashlib import sha256
from hmac import compare_digest
from pathlib import Path
from typing import Literal
from uuid import uuid4

from fastapi import Header, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter

from harness import device_cli
from harness.api import errors, fixed_jobs, table_sync
from harness.api.local_devices import _evidence_key
from harness.contracts import InvalidRequest, InvalidTransition, NotFound, VersionConflict
from harness.device_labels import DEVICE_CREDENTIAL
from harness.device_workspace import WorkspaceReadError, read_selected_table, workspace_contains_credential
from harness.dialogue_attachments import TABLE_LIMIT
from harness.fixed_job_recipe import MAX_INPUT_BYTES, RECIPE, ColumnName, _records, count_csv
from harness.local_devices import _digest
from scripts.harness.local_folder_projects import _mac
from scripts.harness.local_folder_tree import _relative


_ROUTES = "/projects/{project_id}/local-folder/table-operations"
_HASH = r"^[0-9a-f]{64}$"
_COLUMN = TypeAdapter(ColumnName)


class _PrivateJSON(JSONResponse):
    def __init__(self, *args, headers=None, **kwargs):
        super().__init__(*args, headers={**(headers or {}), "Cache-Control": "no-store"}, **kwargs)


class FileInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    path: str = Field(min_length=1, max_length=512)


class TableInput(FileInput):
    source_id: str = Field(pattern=r"^source_[a-f0-9]{32}$")


class Preparation(TableInput):
    operation: Literal["bind", "sync", "job"]
    conversation_id: str | None = Field(default=None, pattern=r"^conv_[a-f0-9]{32}$")
    column: ColumnName | None = None


class Approval(Preparation):
    confirm: Literal[True]
    sha256: str = Field(pattern=_HASH)
    revision: int = Field(gt=0, le=10**19 - 1, strict=True)
    approval: str = Field(pattern=_HASH)
    sequence: int | None = Field(default=None, ge=0, le=10**18 - 1, strict=True)


def _read(local, path, *, parent=None, limit=TABLE_LIMIT):
    try:
        raw, parent = read_selected_table(
            local.path, local.path.joinpath(*path.split("/")), expected_root=local.identity,
            expected_parent=parent, limit=limit,
        )
    except (OSError, WorkspaceReadError):
        raise VersionConflict("本机 CSV 已改变、超出大小限制或暂不可读，请重新核对。") from None
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise InvalidRequest("请选择 UTF-8 CSV。") from None
    if "\0" in text or workspace_contains_credential(path, text, ""):
        raise InvalidRequest("此文件包含不可共享的内容。")
    return raw, sha256(raw).hexdigest(), parent


def _columns(raw):
    try:
        columns = [_COLUMN.validate_python(name) for name in next(_records(raw.decode("utf-8-sig")), [])]
    except ValueError:
        raise InvalidRequest("CSV 列名不可用，请检查首行。") from None
    if not columns or len(set(columns)) != len(columns):
        raise InvalidRequest("CSV 首行需要唯一的列名。")
    return columns


def _counts(raw, column):
    try:
        result = count_csv(raw, column)
    except (ValueError, RecursionError):
        raise InvalidRequest("此列不能用于频数统计。请核对列名、CSV 格式、行数和分组上限。") from None
    if DEVICE_CREDENTIAL.search(column) or any(
        group["value"] is not None and DEVICE_CREDENTIAL.search(group["value"]) for group in result["groups"]
    ):
        raise InvalidRequest("此列包含不可提交的内容。")
    return result


@contextmanager
def _sync_file(state_path, source):
    try:
        with device_cli._sync_state(state_path, source) as file:
            yield file
    except (OSError, device_cli.DeviceError):
        raise InvalidTransition("本机同步状态暂不可用。请检查目录或退出占用此来源的同步进程。") from None


def _matches(binding, grant, local, source, path):
    return binding is not None and (
        binding.project, binding.workspace, binding.directory_id, binding.source, Path(binding.filename)
    ) == (grant.project_id, grant.binding_id, grant.directory_id, source, local.path.joinpath(*path.split("/")))


def _binding_view(view, binding):
    try:
        return device_cli._verify_table_view(view, binding)
    except (KeyError, TypeError, device_cli.DeviceError):
        raise InvalidTransition("项目返回的同步信息与原本机选择不一致。") from None


def _receipt(file, binding, view):
    try:
        return device_cli._accept_table_receipt(file, binding, view)
    except (KeyError, TypeError, device_cli.DeviceError):
        raise InvalidTransition("项目返回的上传回执与原操作不一致。") from None


def install_local_fixed_jobs(app, *, tree, authority, available):
    async def _begin(project, request, data):
        if not available(request):
            raise NotFound("此入口仅限已连接的本机网页。")
        caps = await authority.user_api("GET", "/dialogue/skills")
        if caps.get("table_sync") != 1 or (getattr(data, "operation", None) == "job" and not caps.get("device_fixed_jobs")):
            raise NotFound("当前账号未启用该设备操作。")
        path = _relative(data.path)
        if not path.lower().endswith(".csv"):
            raise InvalidRequest("请选择当前项目文件夹中的 UTF-8 CSV。")
        grant, epoch, local = await tree._start(project)
        credential = await asyncio.to_thread(authority.saved_credential, project)
        if not credential or not compare_digest(_digest(credential, "dara-device-"), grant.credential_digest):
            raise NotFound("原设备授权不可用。")
        return path, grant, epoch, local, credential, caps

    async def _check(credential, binding, *, retire=False):
        body = {"sync_id": binding.sync_id}
        if binding.pending:
            body.update(pending_sequence=binding.pending.sequence, retire_uncommitted=retire)
        return _binding_view(await authority.device_api(table_sync.CHECK, credential, body), binding)

    async def _reconcile(file, credential, binding, *, retire=False):
        view = await _check(credential, binding, retire=retire)
        receipt = None
        if binding.pending:
            if view.get("pending_receipt") is not None:
                receipt = await asyncio.to_thread(_receipt, file, binding, view["pending_receipt"])
            elif view["sequence"] == binding.pending.sequence:
                binding.sequence, binding.pending = binding.pending.sequence, None
                await asyncio.to_thread(device_cli._save_table, file, binding)
        if (view["sequence"], view["revision"], view["sha256"]) != (binding.sequence, binding.revision, binding.sha256):
            raise VersionConflict("同步记录已由另一个进程更新，请核对项目数据后重新打开。")
        return view, receipt

    def _active(view):
        if view["status"] != "active":
            raise VersionConflict("项目表版本已由其他入口更新。请保留本机文件，核对后撤销旧同步并重新绑定。")

    async def _table(project, source):
        rows = await authority.user_api("GET", f"/projects/{project}/sources")
        for item in rows["items"]:
            if (item["id"] == source and item.get("available") and type(item.get("revision")) is int
                    and (item.get("name") or "").lower().endswith(".csv")):
                return item
        raise NotFound("请选择此项目中可用的已发布 CSV。")

    async def _signature(data, grant, revision, digest, parent, sequence, key):
        installation = await asyncio.to_thread(tree.session.host_state.existing_identity_key)
        if installation is None:
            raise NotFound("本机连接不可用。")
        facts = [grant.folder_id, grant.project_id, grant.binding_id, grant.binding_generation, grant.device_id,
                 grant.device_generation, grant.directory_id, data.path, data.source_id, data.operation,
                 data.conversation_id, data.column, revision, digest, sequence, key]
        return _mac(installation, tree.owner, "table-operation", facts + [parent]).hex()

    async def _approved(data, grant, parent, key):
        signature = await _signature(data, grant, data.revision, data.sha256, parent, data.sequence, _evidence_key(key))
        if not compare_digest(signature, data.approval):
            raise InvalidTransition("请重新核对文件、版本、项目或授权后确认。")

    async def _loaded(project, grant, local, source, path):
        binding = await asyncio.to_thread(device_cli._fixed_job_binding, tree.state_path(project), source)
        if not _matches(binding, grant, local, source, path):
            raise NotFound("此 CSV 尚未绑定到所选项目数据。")
        return binding

    async def _target(credential, project, binding, data):
        # The existing service verifies the same project, owned conversation,
        # current synchronized source, and exact version before queuing.
        target = {"conversation_id": data.conversation_id, "sync_id": binding.sync_id}
        checked = await authority.device_api(fixed_jobs.PREFIX + "/check", credential, target)
        if (checked.get("project_id"), checked.get("source_id"), checked.get("recipe")) != (project, data.source_id, RECIPE):
            raise NotFound("该会话不属于当前 CSV 所在项目。")
        return target, checked

    @app.post(_ROUTES + "/file", response_class=_PrivateJSON)
    async def inspect(project_id: str, request: Request, data: FileInput):
        path, grant, epoch, local, _, caps = await _begin(project_id, request, data)
        raw, digest, _ = await asyncio.to_thread(_read, local, path)
        can_count = caps.get("device_fixed_jobs") == 1 and len(raw) <= MAX_INPUT_BYTES
        columns = []
        if can_count:
            try:
                columns = await asyncio.to_thread(_columns, raw)
            except InvalidRequest:
                pass
        await tree._finish(project_id, grant, epoch, local)
        return {"sha256": digest, "size_bytes": len(raw), "columns": columns}

    @app.post(_ROUTES + "/prepare", response_class=_PrivateJSON)
    async def prepare(project_id: str, request: Request, data: Preparation,
                      key: str | None = Header(None, alias="Idempotency-Key")):
        key = _evidence_key(key)
        if data.operation == "job":
            if data.conversation_id is None or data.column is None:
                raise InvalidRequest("统计必须选定原会话和一列。")
        elif data.conversation_id is not None or data.column is not None:
            raise InvalidRequest("同步与绑定不需要选定会话和列。")
        path, grant, epoch, local, credential, _ = await _begin(project_id, request, data)
        binding = sequence = None
        if data.operation == "bind":
            version = (await _table(project_id, data.source_id))["revision"]
        else:
            try:
                binding = await _loaded(project_id, grant, local, data.source_id, path)
            except device_cli.DeviceError:
                raise NotFound("此 CSV 尚未绑定到所选项目数据。") from None
            if data.operation == "sync":
                checked = await _check(credential, binding)
                _active(checked)
                version, sequence = checked["revision"], checked["sequence"]
            else:
                _, checked = await _target(credential, project_id, binding, data)
                version = checked["revision"]
        raw, digest, parent = await asyncio.to_thread(
            _read, local, path, parent=binding.parent_identity if binding else None,
            limit=MAX_INPUT_BYTES if data.operation == "job" else TABLE_LIMIT,
        )
        summary = {}
        if data.operation == "job":
            if digest != checked["sha256"]:
                raise VersionConflict("本机 CSV 与项目已同步版本不同，请先单次同步。")
            result = await asyncio.to_thread(_counts, raw, data.column)
            summary = {"total_rows": result["total_rows"], "group_count": len(result["groups"])}
        await tree._finish(project_id, grant, epoch, local)
        return {"revision": version, "sha256": digest, "size_bytes": len(raw),
                "sequence": sequence, "approval": await _signature(data, grant, version, digest, parent, sequence, key)} | summary

    @app.post(_ROUTES + "/bind", response_class=_PrivateJSON)
    async def bind(project_id: str, request: Request, data: Approval,
                   key: str | None = Header(None, alias="Idempotency-Key")):
        if data.operation != "bind":
            raise InvalidRequest("请先核对绑定操作。")
        path, grant, epoch, local, credential, _ = await _begin(project_id, request, data)
        with _sync_file(tree.state_path(project_id), data.source_id) as file:
            existing = await asyncio.to_thread(device_cli._saved_table, file)
            pending = file.with_suffix(".pending.json")
            proposal = await asyncio.to_thread(device_cli._saved_table, pending)
            listings = await authority.user_api("GET", f"/projects/{project_id}/table-syncs") if (existing or proposal) else {}
            active = [item for item in listings.get("items", []) if item["status"] in {"active", "conflict"}]
            if existing is not None and any(item["id"] == existing.sync_id for item in active):
                if not _matches(existing, grant, local, data.source_id, path):
                    raise InvalidTransition("该来源已绑定另一份文件。请先撤销旧同步授权。")
                await _approved(data, grant, existing.parent_identity, key)
                view = await _check(credential, existing)
                await tree._finish(project_id, grant, epoch, local)
                return {"sync_id": view["id"], "revision": view["revision"], "status": view["status"]}

            view = None
            if proposal is not None:
                if not _matches(proposal, grant, local, data.source_id, path) or proposal.initial_revision != data.revision:
                    raise InvalidTransition("该来源有未确认的绑定。请用原文件重试，或在项目数据中撤销原授权。")
                await _approved(data, grant, proposal.parent_identity, key)
                # A committed register may have lost its reply. The owner
                # listing locates only the original opaque selection. Device
                # check revalidates its authorization before accepting it.
                prior = next((item for item in active if item["selection_id"] == proposal.selection_id), None)
                if prior is not None:
                    proposal.sync_id = _binding_view(prior, proposal)["id"]
                    view = await _check(credential, proposal)

            if view is None:
                _, digest, parent = await asyncio.to_thread(_read, local, path)
                await _approved(data, grant, parent, key)
                if digest != data.sha256:
                    raise VersionConflict("本机 CSV 版本已变化。请重新核对。")
                if proposal is None:
                    proposal = device_cli._TableBinding(
                        project=project_id, source=data.source_id, workspace=grant.binding_id, directory_id=grant.directory_id,
                        selection_id="selection_" + uuid4().hex, filename=str(local.path.joinpath(*path.split("/"))),
                        parent_identity=parent, initial_revision=data.revision,
                    )
                    await asyncio.to_thread(device_cli._save_table, pending, proposal)
                await tree._finish(project_id, grant, epoch, local)
                try:
                    view = await authority.device_api(table_sync.REGISTER, credential, {
                        "project_id": project_id, "source_id": proposal.source, "workspace_binding_id": proposal.workspace,
                        "directory_id": proposal.directory_id, "selection_id": proposal.selection_id, "format": "csv",
                        "expected_revision": proposal.initial_revision,
                    }, expected=(201,))
                except errors.ApiError as failure:
                    if failure.status in {400, 401, 403, 404, 409, 422}:
                        await asyncio.to_thread(pending.unlink, missing_ok=True)
                    raise
                view = _binding_view(view, proposal)
            if view["sequence"] != 0 or view["revision"] != proposal.initial_revision:
                raise VersionConflict("项目原同步记录已更新，请在项目数据中核对。")
            await tree._finish(project_id, grant, epoch, local)
            proposal.sync_id, proposal.revision, proposal.sha256 = view["id"], view["revision"], view["sha256"]
            await asyncio.to_thread(device_cli._save_table, file, proposal)
            await asyncio.to_thread(pending.unlink, missing_ok=True)
            return {"sync_id": view["id"], "revision": view["revision"], "status": view["status"]}

    @app.post(_ROUTES + "/sync", response_class=_PrivateJSON)
    async def sync(project_id: str, request: Request, data: Approval,
                   key: str | None = Header(None, alias="Idempotency-Key")):
        if data.operation != "sync":
            raise InvalidRequest("请先核对同步操作。")
        path, grant, epoch, local, credential, _ = await _begin(project_id, request, data)
        with _sync_file(tree.state_path(project_id), data.source_id) as file:
            binding = await asyncio.to_thread(device_cli._saved_table, file)
            if not _matches(binding, grant, local, data.source_id, path) or not binding.sync_id:
                raise NotFound("此 CSV 尚未绑定到所选项目数据。")
            await _approved(data, grant, binding.parent_identity, key)
            if data.sequence is None:
                raise InvalidRequest("请重新核对同步版本。")
            view, prior = await _reconcile(file, credential, binding)
            expected_sequence = data.sequence + 1
            # Recover exactly the acknowledged operation, even if this bridge
            # already wrote its local receipt before the browser lost the reply.
            if binding.sequence == expected_sequence and binding.sha256 == data.sha256:
                if prior is None:
                    checked = await authority.device_api(table_sync.CHECK, credential, {
                        "sync_id": binding.sync_id, "pending_sequence": expected_sequence,
                    })
                    prior = _binding_view(checked, binding).get("pending_receipt")
                if prior and prior["sha256"] == data.sha256 and prior["revision"] == binding.revision:
                    await tree._finish(project_id, grant, epoch, local)
                    return prior
            _active(view)
            if (binding.revision, binding.sequence) != (data.revision, data.sequence):
                raise VersionConflict("项目表版本已变化，请重新核对。")
            raw, digest, _ = await asyncio.to_thread(_read, local, path, parent=binding.parent_identity)
            if digest != data.sha256:
                raise VersionConflict("本机 CSV 版本已变化。请重新核对。")
            await tree._finish(project_id, grant, epoch, local)
            if binding.sha256 == data.sha256 and binding.pending is None:
                return {"outcome": "no_change", "source_id": binding.source,
                        "revision": binding.revision, "sha256": binding.sha256}
            if binding.pending and binding.pending.sha256 != digest:
                await _reconcile(file, credential, binding, retire=True)
                raise VersionConflict("上一笔同步已核对。请重新核对项目版本后再确认。")
            if binding.pending is None:
                binding.pending = device_cli._PendingTable(
                    sequence=binding.sequence + 1, revision=binding.revision, sha256=digest,
                )
                await asyncio.to_thread(device_cli._save_table, file, binding)
            await tree._finish(project_id, grant, epoch, local)
            receipt = await authority._request("PUT", table_sync.VERSIONS, content=raw, prefix="", headers={
                "Authorization": "Bearer " + credential, "X-Dara-User-Authorization": request.headers["authorization"],
                "X-Dara-Sync-ID": binding.sync_id, "Idempotency-Key": str(binding.pending.sequence),
                "Expected-Revision": str(binding.pending.revision), "Content-Type": "application/octet-stream",
            }, expected=(202,))
            return await asyncio.to_thread(_receipt, file, binding, receipt)

    async def _fixed(project, request, data, key, *, submit):
        if data.operation != "job" or data.conversation_id is None or data.column is None:
            raise InvalidRequest("请选择原会话和要统计的一列。")
        key = _evidence_key(key)
        path, grant, epoch, local, credential, _ = await _begin(project, request, data)
        try:
            binding = await _loaded(project, grant, local, data.source_id, path)
        except device_cli.DeviceError:
            raise NotFound("此 CSV 尚未绑定到所选项目数据。") from None
        await _approved(data, grant, binding.parent_identity, key)
        await _check(credential, binding)
        target = {"conversation_id": data.conversation_id, "sync_id": binding.sync_id}
        try:
            view = await authority.device_api(fixed_jobs.PREFIX + "/status", credential, target, key=key)
        except errors.ApiError as failure:
            if not submit or failure.status != 404:
                raise
            _, checked = await _target(credential, project, binding, data)
            raw, digest, _ = await asyncio.to_thread(_read, local, path, parent=binding.parent_identity, limit=MAX_INPUT_BYTES)
            if data.revision != checked["revision"] or digest != data.sha256 or digest != checked["sha256"]:
                raise VersionConflict("本机或已同步版本已变化。请重新核对。")
            result = await asyncio.to_thread(_counts, raw, data.column)
            await tree._finish(project, grant, epoch, local)
            view = await authority.device_api(fixed_jobs.PREFIX + "/submit", credential, target | {
                "recipe": RECIPE, "revision": data.revision, "sha256": digest, "column": data.column, "result": result,
            }, key=key, expected=(202,))
        if (view.get("recipe"), view.get("source_id"), view.get("conversation_id"), view.get("column"),
                view.get("revision"), view.get("sha256")) != (
                    RECIPE, data.source_id, data.conversation_id, data.column, data.revision, data.sha256,
                ):
            raise VersionConflict("收到的作业回执与本次确认不同。")
        await tree._finish(project, grant, epoch, local)
        return view

    @app.post(_ROUTES + "/submit", status_code=202, response_class=_PrivateJSON)
    async def submit(project_id: str, request: Request, data: Approval, key: str | None = Header(None, alias="Idempotency-Key")):
        return await _fixed(project_id, request, data, key, submit=True)

    @app.post(_ROUTES + "/status", response_class=_PrivateJSON)
    async def status(project_id: str, request: Request, data: Approval, key: str | None = Header(None, alias="Idempotency-Key")):
        return await _fixed(project_id, request, data, key, submit=False)

