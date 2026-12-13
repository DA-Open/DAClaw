"""Plan and resume the exact bounded local input from the browser bridge."""
import asyncio
from hashlib import sha256
from pathlib import PurePosixPath
from typing import Literal

from fastapi import Header, Request
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StrictBool

from harness.api.local_devices import WAIT_DETAIL, WAIT_SUBMIT, _evidence_key
from harness.api.errors import ApiError
from harness.contracts import IdempotencyConflict, InvalidRequest, InvalidTransition, NotFound, canonical_json
from harness.device_workspace import WorkspaceReadError, read_selected_text_version, workspace_contains_credential
from harness.storage.scheduled_tasks import local_plan_id
from scripts.harness.local_folder_tree import _relative

_LIMIT = 4096
_SCHEDULES = "/me/scheduled-tasks"


class CreatePlan(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    conversation_id: str = Field(min_length=1, max_length=100)
    name: str = Field(min_length=1, max_length=120)
    instruction: str = Field(min_length=1, max_length=1500)
    path: str = Field(min_length=1, max_length=512)
    version: str = Field(pattern=r"^[0-9a-f]{64}$")
    at: AwareDatetime
    confirm: StrictBool


class ContinuePlan(BaseModel):
    model_config = ConfigDict(extra="forbid")
    confirm: Literal[True]


def _snapshot(root, path, identity):
    path = _relative(path)
    if PurePosixPath(path).suffix.lower() not in {".txt", ".md"}:
        raise InvalidRequest("仅支持最多 4096 字节的 TXT/MD 计划文件。")
    try:
        raw, stamp = read_selected_text_version(root, path, expected_root=identity, limit=_LIMIT)
        text = raw.decode("utf-8-sig")
    except (OSError, ValueError, WorkspaceReadError):
        raise InvalidTransition("无法读取原计划文件，请检查当前目录及文件版本。") from None
    if (not text.strip() or workspace_contains_credential(path, text, "")
            or any(not char.isprintable() and char not in "\t\r\n" for char in text)):
        raise InvalidRequest("本机计划需要可读取的非空文本。")
    digest = sha256(raw).hexdigest()
    version = sha256(f"{stamp}:{digest}".encode()).hexdigest()
    return text, version, digest


def _plan_path(session, plan_id, project_id):
    host = session.host_state
    with host._connect() as db, db:
        _prepare(db)
        found = db.execute("SELECT path FROM local_plan_intents WHERE owner=? AND rule=? AND project=?",
                           (session.owner, plan_id, project_id)).fetchone()
        if found:
            return found[0]
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='local_plan_paths'").fetchone():
            legacy = db.execute("SELECT path FROM local_plan_paths WHERE owner=? AND plan=? AND project=?",
                                (session.owner, plan_id, project_id)).fetchone()
            if legacy:
                return legacy[0]
        return None


def _prepare(db):
    db.execute("CREATE TABLE IF NOT EXISTS local_plan_intents (owner TEXT, k TEXT, project TEXT, fingerprint TEXT, "
               "path TEXT, rule TEXT, PRIMARY KEY(owner,k))")


def _intent(session, key, project, fingerprint, path=None, rule=None):
    with session.host_state._connect() as db, db:
        _prepare(db)
        if path is not None:
            db.execute("INSERT OR IGNORE INTO local_plan_intents VALUES (?,?,?,?,?,NULL)",
                       (session.owner, key, project, fingerprint, path))
        prior = db.execute("SELECT k,project,fingerprint,rule FROM local_plan_intents WHERE owner=? AND k=?",
                           (session.owner, key)).fetchone()
        if prior is None:
            prior = db.execute(
                "SELECT k,project,fingerprint,rule FROM local_plan_intents "
                "WHERE owner=? AND project=? AND fingerprint=? AND rule IS NULL ORDER BY rowid DESC LIMIT 1",
                (session.owner, project, fingerprint),
            ).fetchone()
        if prior and (prior[1], prior[2]) != (project, fingerprint):
            raise IdempotencyConflict("原操作键已用于其他文件或计划。")
        if prior and rule is not None:
            if prior[3] is not None and prior[3] != rule:
                raise IdempotencyConflict("本机已有不同的计划回执。")
            db.execute("UPDATE local_plan_intents SET rule=? WHERE owner=? AND k=?",
                       (rule, session.owner, prior[0]))
        return (prior[0], prior[3]) if prior else None


def _pending_receipt(session, owner, project, rule):
    with session.host_state._connect() as db, db:
        _prepare(db)
        rows = db.execute(
            "SELECT k, fingerprint FROM local_plan_intents WHERE owner=? AND project=? AND rule IS NULL",
            (session.owner, project),
        )
        return next(((key, fingerprint) for key, fingerprint in rows if local_plan_id(owner, key) == rule), None)


async def _reconnect_plan_path(session, authority, grant, detail):
    project = grant.project_id
    rule = detail["receipt"]["workspace_wait"]["planned"]["id"]
    path = await asyncio.to_thread(_plan_path, session, rule, project)
    if path is not None:
        return path
    pending = await asyncio.to_thread(_pending_receipt, session, authority.owner, project, rule)
    if pending is None:
        return None
    key, fingerprint = pending
    receipt = await authority.user_api("POST", _SCHEDULES + "/local-receipt", key=key)
    expected = {"conversation_id": detail["conversation_id"], "binding_id": grant.binding_id,
                "binding_generation": grant.binding_generation, "device_generation": grant.device_generation,
                **detail["expected_file"]}
    if (receipt.get("id") != rule or receipt.get("kind") != "local_workspace"
            or receipt.get("source", {}).get("workspace") != expected):
        raise InvalidTransition("原计划回执与当前会话、授权或文件版本不一致。")
    await asyncio.to_thread(_intent, session, key, project, fingerprint, rule=rule)
    return await asyncio.to_thread(_plan_path, session, rule, project)


def install_local_plans(app, *, tree, session, authority, available):
    async def enabled(request):
        if not available(request):
            raise NotFound("此入口仅限受信的本机网页。")
        offered = (await authority.user_api("GET", _SCHEDULES)).get("can_schedule_local_workspace")
        if offered is None:
            raise NotFound("本机计划未开启。")
        if not offered:
            raise InvalidTransition("当前账号的后台任务不可用。计划尚未提交。")

    @app.get("/projects/{project_id}/local-folder/plans")
    async def supported(project_id: str, request: Request):
        await enabled(request)
        _, grant, status = await tree._grant(project_id)
        return {"available": grant is not None and status == "available", "max_bytes": _LIMIT}

    @app.post("/projects/{project_id}/local-folder/plans")
    async def create(project_id: str, request: Request, data: CreatePlan,
                     key: str | None = Header(None, alias="Idempotency-Key")):
        if not available(request):
            raise NotFound("此入口仅限受信的本机网页。")
        if not data.confirm:
            raise InvalidTransition("请明确确认本机计划和输入版本。")
        key = _evidence_key(key)
        grant, epoch, local = await tree._start(project_id)
        fingerprint = sha256(canonical_json([project_id, data.model_dump(mode="json")]).encode()).hexdigest()
        prior = await asyncio.to_thread(_intent, session, key, project_id, fingerprint)
        if prior:
            key = prior[0]
            try:
                result = await authority.user_api("POST", _SCHEDULES + "/local-receipt", key=key)
            except ApiError as exc:
                if exc.status != 404 or prior[1] is not None:
                    raise
            else:
                await tree._finish(project_id, grant, epoch, local)
                await asyncio.to_thread(_intent, session, key, project_id, fingerprint, rule=result["id"])
                return {"id": result["id"], "next_run_at": result["next_run_at"]}
        await enabled(request)
        _, version, digest = await asyncio.to_thread(_snapshot, local.path, data.path, local.identity)
        if version != data.version:
            raise InvalidTransition("文件版本已变化，请刷新预览后重新确认。")
        await tree._finish(project_id, grant, epoch, local)
        payload = {"kind": "local_workspace", "name": data.name, "instruction": data.instruction,
                   "source": {"workspace": {"conversation_id": data.conversation_id, "binding_id": grant.binding_id,
                                            "device_generation": grant.device_generation,
                                            "binding_generation": grant.binding_generation,
                                            "version": version, "sha256": digest}},
                   "schedule": {"kind": "once", "at": data.at.isoformat(), "timezone": "UTC"}}
        await asyncio.to_thread(_intent, session, key, project_id, fingerprint, path=data.path)
        result = await authority.user_api("POST", _SCHEDULES, data=payload, key=key)
        await asyncio.to_thread(_intent, session, key, project_id, fingerprint, rule=result["id"])
        await tree._finish(project_id, grant, epoch, local)
        return {"id": result["id"], "next_run_at": result["next_run_at"]}

    @app.post("/projects/{project_id}/local-folder/plans/{wait_id}/resume")
    async def resume(project_id: str, wait_id: str, request: Request, data: ContinuePlan):
        await enabled(request)
        grant, epoch, local = await tree._start(project_id)
        credential = await asyncio.to_thread(authority.saved_credential, project_id)
        if not credential:
            raise InvalidTransition("原设备授权不可用。")
        detail = await authority.device_api(WAIT_DETAIL, credential, {"wait_id": wait_id})
        receipt = detail["receipt"]
        wait = receipt["workspace_wait"]
        if (detail["project_id"] != project_id or detail["binding_id"] != grant.binding_id
                or detail["directory_id"] != grant.directory_id or not wait.get("planned")):
            raise NotFound("原计划与本机文件夹不匹配。")
        if wait["status"] == "submitted":
            await tree._finish(project_id, grant, epoch, local)
            return receipt
        path = await _reconnect_plan_path(session, authority, grant, detail)
        if path is None:
            raise InvalidTransition("请在创建计划的原设备继续。")
        text, version, digest = await asyncio.to_thread(_snapshot, local.path, path, local.identity)
        if detail["expected_file"] != {"version": version, "sha256": digest}:
            raise InvalidTransition("原文件版本或内容已变化。请保留当前文件，取消此任务或按当前版本重新安排。")
        await tree._finish(project_id, grant, epoch, local)
        return await authority.device_api(WAIT_SUBMIT, credential, {
            "wait_id": wait_id, "observed_version": version,
            "fragments": [{"path": "已确认计划文件.md", "file_sha256": digest,
                           "start_line": 1, "end_line": max(1, len(text.splitlines())), "text": text}],
        })
