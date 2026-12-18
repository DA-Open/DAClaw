"""Owner-authorized project spreadsheet formula turns and read-only downloads."""
import asyncio
import base64
from hashlib import sha256
import os
from pathlib import Path
import re
import sys

from .contracts import ErrorCode, IdempotencyConflict, InvalidRequest, InvalidTransition, NotFound, TaskStatus, VersionConflict
from .context.builder import task_brief
from .dialogue import check_expected_revisions, digest, message_ids
from .tools.formula_workbook import MAX_WORKBOOK_BYTES
from .tools.local_process import run_local_module
from .tools.parse_client import parser_image
from .api.errors import ApiError

_BUSY = asyncio.Lock()
_REPLY_LIMIT = 16_000
_XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
_FENCED_JSON = re.compile(r"```(?:json)?[ \t]*\r?\n(.*?)\r?\n```", re.DOTALL | re.IGNORECASE)


def enabled(dialogue):
    # Never route a configured daemon-isolated deployment through a local child.
    return (dialogue.transform.versions is not None and sys.platform in {"win32", "linux", "darwin"}
            and not parser_image() and not os.environ.get("DARAOS_HARNESS_TRANSFORM_SOCKET"))


async def _pin(dialogue, actor, project_id, cid, source_id, expected_revision):
    if not enabled(dialogue):
        raise ApiError(503, ErrorCode.TOOL_ERROR, "当前部署未提供公式副本解析。")
    conversation = await dialogue.store.get("conversations", cid, actor)
    if conversation["kind"] != "project" or conversation["project_id"] != project_id:
        raise NotFound("会话不在指定的项目中。")
    await dialogue.store.get("projects", project_id, actor)
    pin, = await dialogue.source_pins(actor, conversation, [source_id])
    check_expected_revisions([pin], {source_id: expected_revision})
    event = await dialogue.repos.subscriptions.event(actor.scope_id, pin["event"])
    if Path(pin["physical"]).suffix.lower() != ".xlsx" or not 0 < event.payload["size_bytes"] <= MAX_WORKBOOK_BYTES:
        raise InvalidRequest("请选择不超过 2 MiB 的已登记 XLSX 原件。")
    return conversation, pin


async def _process(pin, operation, text):
    if _BUSY.locked():
        raise ApiError(503, ErrorCode.TOOL_ERROR, "公式副本解析器正在处理另一份工作簿。", retryable=True)
    async with _BUSY:
        try:
            result = await run_local_module(
                "harness.tools.formula_workbook_process",
                {"path": pin["physical"], "sha256": pin["sha256"], "operation": operation, "text": text},
                timeout=12, prefix="daraos-formula-workbook-",
            )
        except (TimeoutError, OSError, ValueError, NotImplementedError) as exc:
            raise ApiError(503, ErrorCode.TOOL_ERROR, "公式副本解析暂时不可用。", retryable=True) from exc
    if result.get("unavailable"):
        raise ApiError(503, ErrorCode.TOOL_ERROR, "公式副本解析暂时不可用。", retryable=True)
    if "invalid" in result:
        raise InvalidRequest(result["invalid"])
    return result


def _identity(pin):
    return {"source_id": pin["id"], "revision": pin["revision"], "version_event": pin["event"]}


def _prompt_sha(prompt):
    return sha256(prompt.encode("utf-8")).hexdigest()


def model_context(task, base):
    # Version references are retained for authorization and the task record.
    # The model receives only the projection reviewed in the preview.
    tools = [spec for spec in base.tool_specs if spec.name == "submit_result"]
    if base.checkpoint is not None:
        return base.model_copy(update={"tool_specs": tools, "memory_refs": []})
    safe = task.model_copy(update={"input_refs": []})
    user = base.messages[1] | {"content": task_brief(safe, ())}
    return base.model_copy(update={"messages": [base.messages[0], user], "tool_specs": tools, "memory_refs": []})


async def preview(dialogue, actor, project_id, cid, source_id, revision, instruction):
    _, pin = await _pin(dialogue, actor, project_id, cid, source_id, revision)
    prompt = (await _process(pin, "prompt", instruction))["prompt"]
    await _pin(dialogue, actor, project_id, cid, source_id, revision)
    return _identity(pin) | {"prompt": prompt, "prompt_sha256": _prompt_sha(prompt)}


async def submit(dialogue, actor, project_id, cid, source_id, revision, instruction, prompt_sha256, key):
    conversation, pin = await _pin(dialogue, actor, project_id, cid, source_id, revision)
    marker = _identity(pin) | {"prompt_sha256": prompt_sha256}
    entry_key = "workbook-formulas:" + digest(key)
    fingerprint = digest([project_id, marker, instruction])
    async with dialogue.store.transaction() as tx:
        existing = await tx.message_by_key(cid, entry_key)
    if existing:
        if existing["body"]["request_hash"] != fingerprint:
            raise IdempotencyConflict("此操作已用于其他公式请求。")
        await dialogue.parent(actor, conversation, message_ids(existing)[0])
        return existing
    prompt = (await _process(pin, "prompt", instruction))["prompt"]
    if _prompt_sha(prompt) != prompt_sha256:
        raise VersionConflict("公式提示已变化，请重新预览。")
    await _pin(dialogue, actor, project_id, cid, source_id, revision)
    body = {"text": prompt, "reuse_text": instruction, "mode": "text", "reply_to": None, "skills": [],
            "sources": [pin], "selected": [pin], "notices": [], "request_hash": fingerprint,
            "workbook_formula": marker}
    task = await dialogue.prepare(actor, conversation, "dialogue:" + digest([cid, entry_key]), body)
    return await dialogue.store.accept(actor, cid, entry_key, body, task,
                                       workspace_waits=dialogue.workspace_waits, check_versions=True)


async def _answer(dialogue, actor, conversation, pin, mid):
    entry = await dialogue.parent(actor, conversation, mid)
    if (entry["kind"] != "turn" or mid != message_ids(entry)[1]
            or not entry["task_id"]
            or not all(entry["body"].get("workbook_formula", {}).get(key) == value
                       for key, value in _identity(pin).items())):
        raise NotFound("该回复未关联到这份工作簿版本。")
    task = await dialogue.tasks.get(actor.scope_id, entry["task_id"])
    if task.status != TaskStatus.SUCCEEDED or not task.result_ref:
        raise InvalidTransition("请等待本次公式回复成功。")
    await dialogue.check_task(actor, task, current=True)
    artifact = await dialogue.repos.artifacts.get(actor.scope_id, task.result_ref)
    if artifact.size_bytes > _REPLY_LIMIT:
        raise InvalidRequest("公式回复超过容量限制。")
    reply = await dialogue.answer(task)
    if reply is None:
        raise InvalidRequest("回复未包含可用的文本公式。")
    reply = reply.strip()
    fence = _FENCED_JSON.fullmatch(reply)
    return task.id, fence[1] if fence else reply


async def copy(dialogue, actor, project_id, cid, source_id, revision, mid):
    conversation, pin = await _pin(dialogue, actor, project_id, cid, source_id, revision)
    task_id, reply = await _answer(dialogue, actor, conversation, pin, mid)
    result = await _process(pin, "copy", reply)
    fresh, current_pin = await _pin(dialogue, actor, project_id, cid, source_id, revision)
    current_task, _ = await _answer(dialogue, actor, fresh, current_pin, mid)
    if current_task != task_id:
        raise VersionConflict("公式回复已更新，请重新选择。")
    return base64.b64decode(result["xlsx"], validate=True)
