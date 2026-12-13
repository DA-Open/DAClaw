"""Review and create a new verified report inside the local project folder."""
import asyncio
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from hashlib import sha256
import os
from pathlib import PurePosixPath
import re
from uuid import uuid4

from fastapi import Header, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, StrictBool

from harness.api.device_exports import PREFIX
from harness.contracts import InvalidRequest, InvalidTransition, NotFound
from harness.device_export_workspace import OUTPUT_DIRECTORY, valid_export_name
from harness.device_workspace_writes import WriteIntent
from scripts.harness.local_folder_tree import _NO_STORE


class _Preview(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    conversation_id: str = Field(pattern=r"^conv_[a-f0-9]{32}$")
    message_id: str = Field(pattern=r"^msg_[a-f0-9]{32}:assistant$")
    artifact_id: str = Field(pattern=r"^art_[a-f0-9]{32}$")
    filename: str = Field(min_length=1, max_length=160)


class _Apply(BaseModel):
    model_config = ConfigDict(extra="forbid")
    confirm: StrictBool


@dataclass(frozen=True)
class _Approval:
    target: _Preview
    grant: object
    epoch: int
    root_identity: str
    sha256: str
    expires_at: datetime


class _LocalReports:
    def __init__(self, tree, writes, authority):
        self.tree, self.writes, self.authority = tree, writes, authority
        self.approvals = {}

    async def _read(self, data, grant):
        credential = await asyncio.to_thread(self.authority.saved_credential, grant.project_id)
        if credential is None:
            raise NotFound("找不到原设备的有效记录。")
        source = await self.authority.device_api(PREFIX + "/report-copy", credential, {
            **data.model_dump(exclude={"filename"}), "binding_id": grant.binding_id,
        })
        expected = {"project_id": grant.project_id, "binding_id": grant.binding_id,
                    "directory_id": grant.directory_id, "device_generation": grant.device_generation,
                    "binding_generation": grant.binding_generation, "conversation_id": data.conversation_id,
                    "message_id": data.message_id, "artifact_id": data.artifact_id}
        raw = source["text"].encode("utf-8")
        if (any(source.get(field) != value for field, value in expected.items())
                or sha256(raw).hexdigest() != source["sha256"] or len(raw) != source["size_bytes"]):
            raise InvalidTransition("核验报告与当前会话或本机授权不一致。")
        return source, raw

    @staticmethod
    def _path(data):
        return OUTPUT_DIRECTORY + "/" + data.filename

    async def preview(self, project, data):
        if not valid_export_name(data.filename) or PurePosixPath(data.filename).suffix.lower() not in {".md", ".txt"}:
            raise InvalidRequest("请输入一个 TXT 或 Markdown 新文件名。")
        grant, epoch, local = await self.tree._start(project)
        source, _ = await self._read(data, grant)
        await self.tree._finish(project, grant, epoch, local)
        now = self.tree.clock()
        self.approvals = {key: row for key, row in self.approvals.items() if row.expires_at > now}
        if len(self.approvals) >= 32:
            raise InvalidTransition("已有过多待确认报告，请稍后再试。")
        key = "report-" + uuid4().hex
        self.approvals[key] = _Approval(data, grant, epoch, local.identity, source["sha256"], now + timedelta(minutes=5))
        return {"operation_key": key, "path": self._path(data), "text": source["text"],
                "sha256": source["sha256"], "size_bytes": source["size_bytes"]}

    async def apply(self, project, key):
        approval = self.approvals.get(key)
        if approval is None or approval.grant.project_id != project:
            raise InvalidTransition("确认已失效。请先查询原回执，再重新核对报告。")
        grant, epoch, local = await self.tree._start(project)
        if (grant, epoch, local.identity) != (approval.grant, approval.epoch, approval.root_identity):
            raise InvalidTransition("本机连接或授权已改变，请重新核对。")

        async def verify():
            source, _ = await self._read(approval.target, grant)
            if approval.expires_at <= self.tree.clock() or source["sha256"] != approval.sha256:
                raise InvalidTransition("报告或确认期限已变化。")

        source, raw = await self._read(approval.target, grant)
        if approval.expires_at <= self.tree.clock() or source["sha256"] != approval.sha256:
            raise InvalidTransition("报告或确认期限已变化。")
        # The one explicit approval covers the dedicated directory if missing
        # and a new report. Both operations retain independent F3 receipts.
        folder = await self.writes.operation(project, key + "-directory", WriteIntent("mkdir", OUTPUT_DIRECTORY), verify=verify)
        if folder.status != "applied" and folder.reason != "target_exists":
            raise InvalidTransition("无法安全建立报告目录。请检查本机权限和回执。")
        return await self.writes.operation(project, key, WriteIntent("create_text", self._path(approval.target), content=raw),
                                           verify=verify)


def install_local_reports(app, *, tree, writes, authority, available):
    if writes is None or os.environ.get("DARA_ENABLE_LOCAL_FOLDER_REPORT_EXPORTS") != "1":
        return
    from scripts.harness.local_folder_write_routes import _operation_key

    reports = _LocalReports(tree, writes, authority)
    base = "/projects/{project_id}/local-folder/reports"

    def authorize(request):
        if not available(request):
            raise NotFound("本机报告仅限当前设备账号。")

    @app.get(base)
    async def status(project_id: str, request: Request):
        authorize(request)
        return JSONResponse(await writes.view(project_id), headers=_NO_STORE)

    @app.post(base + "/preview")
    async def preview(project_id: str, data: _Preview, request: Request):
        authorize(request)
        return JSONResponse(await reports.preview(project_id, data), headers=_NO_STORE)

    @app.post(base + "/apply")
    async def apply(project_id: str, data: _Apply, request: Request,
                    key: str | None = Header(None, alias="Idempotency-Key")):
        authorize(request)
        key = _operation_key(key)
        if not data.confirm or not re.fullmatch(r"report-[a-f0-9]{32}", key):
            raise InvalidRequest("另存报告需要原操作键及明确确认。")
        return JSONResponse(asdict(await reports.apply(project_id, key)), headers=_NO_STORE)
