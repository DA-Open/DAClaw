"""Continue an original project conversation from the trusted local folder bridge."""

import asyncio
from hashlib import sha256
from hmac import compare_digest
from typing import Annotated

from fastapi import Header, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, StrictBool

from harness import device_cli
from harness.api.errors import ApiError
from harness.api.local_devices import WAIT_DETAIL, WAIT_SUBMIT, _evidence_body, _evidence_key
from harness.api.workspace_pages import CHECK_MANY, UPLOAD_MANY
from harness.contracts import ErrorCode, InvalidRequest, InvalidTransition, NotFound
from harness.device_workspace import (
    MAX_FRAGMENT_BYTES, MAX_PATH_BYTES, WorkspaceReadError, find_workspace_sources, read_selected_text,
    required_workspace_pages, workspace_contains_credential,
)
from harness.workspace_pages import BYTE_PAGE, MAX_PAGES, MAX_SNAPSHOT, MAX_SOURCES, MAX_TOTAL, visible_text_path
from scripts.harness.local_folder_projects import _mac
from scripts.harness.local_folder_tree import _NO_STORE


_Conversation = Annotated[str, Field(pattern=r"^conv_[a-f0-9]{32}$")]
_Hash = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]
_Wait = Annotated[str, Field(pattern=r"^msg_[a-f0-9]{32}$")]
_RelativePath = Annotated[str, Field(min_length=1, max_length=MAX_PATH_BYTES)]


class _WaitTarget(BaseModel):
    model_config = ConfigDict(extra="forbid")
    conversation_id: _Conversation


class _Question(_WaitTarget):
    question: str = Field(min_length=1, max_length=8000)


class _Preview(_Question):
    requested_paths: list[_RelativePath] | None = Field(default=None, min_length=1, max_length=MAX_SOURCES)


class _Selection(BaseModel):
    model_config = ConfigDict(extra="forbid")
    relative_path: str = Field(min_length=1, max_length=MAX_PATH_BYTES)
    file_sha256: _Hash
    approval: _Hash


class _Submit(_Question):
    confirm: StrictBool
    sources: list[_Selection] = Field(min_length=1, max_length=MAX_SOURCES)


class _WaitSubmit(_WaitTarget):
    confirm: StrictBool
    approval: _Hash


def _approval(tree, grant, epoch, local, *fields):
    claims = [grant.project_id, grant.binding_id, grant.binding_generation, grant.device_id,
              grant.device_generation, epoch, local.identity, *fields]
    return _mac(tree.session.probe_secret, tree.owner, "workspace-evidence", claims).hex()


def _question(value, actor):
    value = value.strip()
    if not value or "\0" in value or workspace_contains_credential("", value, actor):
        raise InvalidRequest("请输入不含凭据的有效问题。")
    return value


def _unverified():
    return ApiError(502, ErrorCode.INTERNAL, "常驻服务未返回可核对的回执，请使用原操作重试。", retryable=True)


def _snapshot_receipt(response, actor):
    try:
        return device_cli._workspace_many_receipt(response, actor, {})
    except (AttributeError, TypeError, device_cli.DeviceError):
        raise _unverified() from None


def _exact_sources(local, paths, actor):
    if len(set(paths)) != len(paths) or any(
        not visible_text_path(path) or workspace_contains_credential(path, "", actor) for path in paths
    ):
        raise InvalidRequest("请选择互不重复的项目相对 TXT/MD 路径。")
    results = []
    total_bytes = total_pages = 0
    for path in paths:
        try:
            raw = read_selected_text(local.path, path, expected_root=local.identity, limit=MAX_SNAPSHOT)
            text = raw.decode("utf-8-sig", "strict")
        except (OSError, UnicodeError, WorkspaceReadError):
            continue
        if not text.strip() or "\0" in text or workspace_contains_credential(path, text, actor):
            continue
        pages = required_workspace_pages(raw, BYTE_PAGE)
        total_bytes += len(raw)
        total_pages += pages
        if total_bytes > MAX_TOTAL or total_pages > MAX_PAGES:
            raise InvalidTransition("所选资料超过本次快照的总字节数或页数，请减少文件。")
        snippets = []
        for number, line in enumerate(text.splitlines(), 1):
            if line.strip():
                snippets.append({"line": number, "text": line.encode()[:MAX_FRAGMENT_BYTES].decode("utf-8", "ignore")})
            if len(snippets) == 2:
                break
        results.append({"relative_path": path, "file_sha256": sha256(raw).hexdigest(),
                        "total_bytes": len(raw), "required_pages": pages, "preview": snippets, "eligible": True})
    return results


def install_local_evidence(app, *, tree, authority, available, browser_token):
    def authorized(request):
        if not available(request) or not (actor := browser_token()):
            raise NotFound("此入口仅限受信的本机网页。")
        return actor

    async def start(project_id):
        grant, epoch, local = await tree._start(project_id)
        token = await asyncio.to_thread(authority.saved_credential, project_id)
        if not token:
            raise NotFound("原项目设备授权不可用。")
        return grant, epoch, local, token

    async def device_check(path, token, target, *, key=None):
        try:
            return await authority.device_api(path, token, target, key=key)
        except ApiError as problem:
            if problem.status == 401:
                raise NotFound("此项目的本机资料入口未开启，或设备授权已失效。") from None
            raise

    async def check_snapshot(grant, token, conversation, key=None, question_hash=None):
        target = {"conversation_id": conversation, "binding_id": grant.binding_id}
        if key is not None:
            target["question_sha256"] = question_hash
        reply = await device_check(CHECK_MANY, token, target, key=key)
        if any(reply.get(field) != value for field, value in {
            "project_id": grant.project_id, "conversation_id": conversation, "binding_id": grant.binding_id,
            "directory_id": grant.directory_id, "generation": grant.binding_generation,
        }.items()):
            raise NotFound("对话和已授权本机目录不匹配。")
        return target, reply

    @app.post("/projects/{project_id}/local-folder/evidence/preview")
    async def preview(project_id: str, request: Request):
        actor = authorized(request)
        data = await _evidence_body(request, _Preview, 64 * 1024)
        question = _question(data.question, actor)
        grant, epoch, local, token = await start(project_id)
        await check_snapshot(grant, token, data.conversation_id)
        if data.requested_paths:
            items = await asyncio.to_thread(_exact_sources, local, data.requested_paths, actor)
        else:
            try:
                items = await asyncio.to_thread(
                    find_workspace_sources, local.path, question, expected_root=local.identity,
                    user_token=actor, max_source_bytes=MAX_SNAPSHOT, page_size=BYTE_PAGE,
                )
            except (OSError, WorkspaceReadError):
                raise InvalidTransition("无法完成本机搜索，可能已达到搜索限制，或目录已变化。未发送资料。") from None
        await tree._finish(project_id, grant, epoch, local)
        for item in items:
            if item["eligible"]:
                item["approval"] = _approval(tree, grant, epoch, local, data.conversation_id, question,
                                             item["relative_path"], item["file_sha256"])
        return JSONResponse({"items": items, "max_sources": MAX_SOURCES, "max_bytes_per_source": MAX_SNAPSHOT,
                             "max_total_bytes": MAX_TOTAL, "max_total_pages": MAX_PAGES}, headers=_NO_STORE)

    @app.post("/projects/{project_id}/local-folder/evidence/submit")
    async def submit(project_id: str, request: Request, key: str | None = Header(None, alias="Idempotency-Key")):
        actor = authorized(request)
        data = await _evidence_body(request, _Submit, 64 * 1024)
        if not data.confirm:
            raise InvalidRequest("请确认要共享的完整文件及版本。")
        key = _evidence_key(key)
        if not device_cli._REQUEST_KEY.fullmatch(key) or workspace_contains_credential("", key, actor):
            raise InvalidRequest("需要有效的原操作标识。")
        question = _question(data.question, actor)
        selected = {item.relative_path: item.file_sha256 for item in data.sources}
        if len(selected) != len(data.sources) or any(
            not visible_text_path(path) or workspace_contains_credential(path, "", actor) for path in selected
        ):
            raise InvalidRequest("请选择互不重复的项目相对 TXT/MD 路径。")
        grant, epoch, local, token = await start(project_id)
        target, snapshot = await check_snapshot(grant, token, data.conversation_id, key, sha256(question.encode()).hexdigest())
        if "snapshot_id" not in snapshot:
            for item in data.sources:
                permitted = _approval(tree, grant, epoch, local, data.conversation_id, question,
                                      item.relative_path, item.file_sha256)
                if not compare_digest(item.approval, permitted):
                    raise InvalidTransition("预览和批准已变化，请重新预览后确认。")
            try:
                sources = await asyncio.to_thread(device_cli._workspace_many_payload, local.path, local.identity, selected, actor)
            except (OSError, UnicodeError, WorkspaceReadError, device_cli.DeviceError):
                raise InvalidTransition("文件版本、内容或大小已变化，请重新预览；未发送资料。") from None
            await tree._finish(project_id, grant, epoch, local)
            snapshot = await authority.device_api(UPLOAD_MANY, token, target | {
                "expected_generation": grant.binding_generation, "sources": sources,
            }, key=key, expected=(201,))
        snapshot_id, recorded = _snapshot_receipt(snapshot, actor)
        if recorded != selected:
            raise InvalidTransition("此操作已关联其他文件或版本，请核对原操作。")
        await tree._finish(project_id, grant, epoch, local)
        accepted = await authority.user_api("POST", f"/conversations/{data.conversation_id}/messages",
                                            data={"mode": "text", "text": question, "workspace_snapshot_id": snapshot_id},
                                            key=key, expected=(202,))
        try:
            receipt = device_cli._receipt(accepted, actor)
        except device_cli.DeviceError:
            raise _unverified() from None
        return JSONResponse(receipt, status_code=202, headers=_NO_STORE)

    async def wait_detail(grant, token, data, wait_id, actor):
        detail = await device_check(WAIT_DETAIL, token, {"wait_id": wait_id})
        if any(detail.get(field) != value for field, value in {
            "project_id": grant.project_id, "conversation_id": data.conversation_id,
            "binding_id": grant.binding_id, "directory_id": grant.directory_id,
        }.items()) or "expected_file" in detail:
            raise NotFound("原留题与本机文件夹不匹配。")
        try:
            receipt = device_cli._wait_receipt(detail.get("receipt"), wait_id, actor, pending=True)
        except device_cli.DeviceError:
            raise _unverified() from None
        if "task_id" not in receipt:
            return _question(detail["question"], actor), None
        return None, receipt

    async def wait_fragments(local, question, actor):
        try:
            return await asyncio.to_thread(device_cli._local_fragments, local.path, local.identity, question, actor)
        except (OSError, WorkspaceReadError, device_cli.DeviceError):
            raise InvalidTransition("无法从原目录取得匹配且可用的摘录。留题仍可查询或取消。") from None

    @app.post("/projects/{project_id}/local-folder/evidence/waits/{wait_id}/preview")
    async def preview_wait(project_id: str, wait_id: _Wait, request: Request):
        actor = authorized(request)
        data = await _evidence_body(request, _WaitTarget, 2048)
        grant, epoch, local, token = await start(project_id)
        question, receipt = await wait_detail(grant, token, data, wait_id, actor)
        if receipt is not None:
            await tree._finish(project_id, grant, epoch, local)
            return JSONResponse({"receipt": receipt}, headers=_NO_STORE)
        fragments = await wait_fragments(local, question, actor)
        await tree._finish(project_id, grant, epoch, local)
        approval = _approval(tree, grant, epoch, local, wait_id, question, fragments)
        return JSONResponse({"question": question, "fragments": fragments, "approval": approval}, headers=_NO_STORE)

    @app.post("/projects/{project_id}/local-folder/evidence/waits/{wait_id}/submit")
    async def submit_wait(project_id: str, wait_id: _Wait, request: Request):
        actor = authorized(request)
        data = await _evidence_body(request, _WaitSubmit, 2048)
        if not data.confirm:
            raise InvalidRequest("请确认仅向原会话共享这些摘录。")
        grant, epoch, local, token = await start(project_id)
        question, receipt = await wait_detail(grant, token, data, wait_id, actor)
        if receipt is not None:
            await tree._finish(project_id, grant, epoch, local)
            return JSONResponse(receipt, headers=_NO_STORE)
        fragments = await wait_fragments(local, question, actor)
        if not compare_digest(data.approval, _approval(tree, grant, epoch, local, wait_id, question, fragments)):
            raise InvalidTransition("原资料或本机连接已变化，请重新核对摘录后确认。")
        await tree._finish(project_id, grant, epoch, local)
        accepted = await authority.device_api(WAIT_SUBMIT, token, {"wait_id": wait_id, "fragments": fragments})
        try:
            receipt = device_cli._wait_receipt(accepted, wait_id, actor)
        except device_cli.DeviceError:
            raise _unverified() from None
        return JSONResponse(receipt, headers=_NO_STORE)
