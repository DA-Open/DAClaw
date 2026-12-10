"""Account-owned, immutable snapshots of actual research synthesis runs."""
from asyncio import to_thread
from datetime import timedelta
from hashlib import sha256
import json
import re
from typing import Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .contracts import Actor, InvalidRequest, InvalidTransition, NotFound, TaskStatus, canonical_json
from .dialogue import ANALYSIS, CHAT, message_ids
from .research_export import export_bytes


Format = Literal["jsonl", "csv", "xlsx", "parquet"]
Style = Literal["text2sql", "qa", "instruction", "s3eval"]
_FIELDS = {"text2sql": ("question", "sql", "difficulty"), "qa": ("question", "answer"),
           "instruction": ("instruction", "input", "output")}
_MODES = {"table": "科研表格", "s3eval": "SQL 执行评测", "text2sql": "Text-to-SQL",
          "qa": "问答训练数据", "instruction": "指令微调数据"}
_RUNS = "research_runs"
_EXPORTS = "research_run_exports"
_MAX_RUNS = 50
_MAX_ACCOUNT_BYTES = 80 * 1024 * 1024
_MAX_PREVIEW_BYTES = 64000
_SOURCE_UNAVAILABLE = "原合成消息或授权来源已不可访问。"


class RunInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    producer: Literal["sql_exec", "dialogue"]
    mode: Literal["training", "table"]
    style: Style | None = None
    count: int = Field(ge=1, le=100, strict=True)
    formats: list[Format] = Field(min_length=1, max_length=4)
    difficulty: Literal["easy", "medium", "hard"] | None = None
    conversation_id: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_-]{1,96}$")
    prompt: str | None = Field(default=None, min_length=1, max_length=8000)
    source_id: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_-]{1,96}$")

    @model_validator(mode="after")
    def correct_producer(self):
        if len(set(self.formats)) != len(self.formats):
            raise ValueError("请选择不同的导出格式。")
        if self.producer == "sql_exec":
            if (self.mode != "training" or self.style != "s3eval" or self.conversation_id or self.prompt or self.source_id):
                raise ValueError("SQL 执行评测使用独立的合成来源。")
        elif (not self.conversation_id or not self.prompt or self.difficulty or
              (self.mode == "training" and self.style not in _FIELDS) or
              (self.mode == "table" and (self.style is not None or self.source_id))):
            raise ValueError("请提供科研合成说明和对应的对话。")
        return self


def _owner(actor):
    return {"scope_id": actor.scope_id, "actor_id": actor.actor_id}


def _run_identity(actor, key):
    return "research_" + sha256(canonical_json([actor.scope_id, actor.actor_id, key]).encode()).hexdigest()[:40]


def _parse_research_rows(text, definition):
    text = re.sub(r"<!--\s*da-ref\s*:.*?-->\s*$", "", text.strip(), flags=re.S).strip()
    text = re.sub(r"^\x60{3}(?:json)?\s*|\s*\x60{3}$", "", text, flags=re.I).strip()
    try:
        rows = json.loads(text)
    except (ValueError, RecursionError):
        raise InvalidRequest("模型回复未形成有效 JSON，可以打开原对话检查。") from None
    required = _FIELDS.get(definition["style"], ())
    if (not isinstance(rows, list) or len(rows) != definition["count"] or
            any(not isinstance(row, dict) or not row or not set(required) <= row.keys() for row in rows)):
        raise InvalidRequest("模型输出的行数或字段与合成要求不符，可以打开原对话检查。")
    return rows


def _prepare_files(rows, formats):
    if not rows:
        raise InvalidRequest("这次合成没有生成数据行。")
    try:
        size = len(json.dumps(rows, ensure_ascii=False, allow_nan=False).encode())
    except (ValueError, TypeError, RecursionError):
        raise InvalidRequest("合成数据含无法保存的 JSON 值。") from None
    columns = list(dict.fromkeys(name for row in rows for name in row))
    if size > 2_000_000 or not 1 <= len(columns) <= 256:
        raise InvalidRequest("历史归档仅支持 1–256 列且不超过 2 MB 的合成数据。")
    preview, preview_size = [], 0
    for row in rows[:20]:
        preview_size += len(json.dumps(row, ensure_ascii=False).encode())
        if preview_size > _MAX_PREVIEW_BYTES:
            break
        preview.append(row)
    files, errors, metadata = {}, {}, []
    for format in formats:
        try:
            content = export_bytes(rows, format)
        except InvalidRequest as exc:
            errors[format] = str(exc)
            continue
        except (ImportError, OverflowError, ValueError):
            errors[format] = "当前部署无法为这份数据生成此格式。"
            continue
        digest = sha256(content).hexdigest()
        files[format] = content, digest
        metadata.append({"file": "research." + format, "format": format, "n_rows": len(rows), "sha256": digest})
    return {"n_rows": len(rows), "columns": columns, "preview": preview, "preview_limited": len(preview) < min(20, len(rows)),
            "files": metadata, "export_errors": errors}, files


def _view(row, *, include_preview=False):
    definition, result = row["definition"], row["result"]
    view = {"id": row["id"], "created_at": row["created_at"].isoformat(), "status": row["status"],
            "label": _MODES[definition["style"] or "table"], "producer": definition["producer"],
            "mode": definition["mode"], "style": definition["style"],
            "n_rows": result.get("n_rows"), "error": row["problem"]}
    if definition.get("message_id"):
        view["origin"] = {"conversation_id": definition["conversation_id"], "message_id": definition["message_id"]}
    if include_preview:
        view.update(result)
    return view


class ResearchArchive:
    def __init__(self, dialogue):
        self.dialogue = dialogue
        self.store, self.clock = dialogue.store, dialogue.clock

    async def _source(self, actor, definition, *, task_id):
        conv = await self.store.get("conversations", definition["conversation_id"], actor)
        entry = await self.dialogue.parent(actor, conv, definition["message_id"])
        if entry["kind"] != "turn" or definition["message_id"] != message_ids(entry)[1]:
            raise NotFound(_SOURCE_UNAVAILABLE)
        if entry["task_id"] != task_id:
            raise NotFound(_SOURCE_UNAVAILABLE)
        task = await self.dialogue.tasks.get(actor.scope_id, entry["task_id"])
        if task.capability_ref not in {CHAT, ANALYSIS}:
            raise NotFound(_SOURCE_UNAVAILABLE)
        await self.dialogue.check_task(actor, task)
        return conv, task

    async def _validate_launch(self, actor, definition):
        conv = await self.store.get("conversations", definition["conversation_id"], actor)
        prefix = "生成虚构的科研表格。用户的列与数据要求：" if definition["mode"] == "table" else (
            "生成训练样本，输出字段为 " + ", ".join(_FIELDS[definition["style"]]) + "。参考 SQL：")
        suffix = f"\n输出 {definition['count']} 行。请仅返回由 JSON 对象组成的 JSON 数组，不要写说明。"
        text = definition["prompt"]
        if conv["kind"] == "dara" or not text.startswith(prefix) or not text.endswith(suffix):
            raise InvalidRequest("这条消息不对应这次科研合成。")
        if definition["source_id"]:
            await self.dialogue.source_pins(actor, conv, [definition["source_id"]])

    async def _owned(self, actor, run_id):
        async with self.store.transaction() as tx:
            return await tx.owned(_RUNS, run_id, actor)

    async def create(self, actor, payload, key):
        run_id = _run_identity(actor, key)
        definition = payload.model_dump(mode="json")
        request_hash = sha256(canonical_json(definition).encode()).hexdigest()
        try:
            existing = await self._owned(actor, run_id)
        except NotFound:
            existing = None
        if existing is None:
            if payload.producer == "dialogue":
                await self._validate_launch(actor, definition)
            now = self.clock()
            async with self.store.transaction() as tx:
                await tx.lock_scope(actor.scope_id)
                existing = await tx.get(_RUNS, run_id)
                if existing is None:
                    existing = await tx.insert(_RUNS, await self._new_row(tx, actor, run_id, definition, request_hash, now))
        if existing["deleted_at"] or existing["request_hash"] != request_hash:
            raise InvalidTransition("这个生成请求已使用，请开启一次新的合成。")
        # The worker handles model-backed replies even if the browser closes.
        return await self.finalize(actor, run_id)

    async def _new_row(self, tx, actor, run_id, definition, request_hash, now):
        active = await tx.rows(_RUNS, {**_owner(actor), "deleted_at": None}, limit=_MAX_RUNS)
        if len(active) == _MAX_RUNS:
            raise InvalidTransition("科研历史已达到 50 条，请移除无用记录后再试。")
        return {"id": run_id, **_owner(actor), "definition": definition, "request_hash": request_hash, "status": "pending",
                "created_at": now, "updated_at": now, "deleted_at": None, "origin_task_id": None,
                "origin_ref": None, "result": {}, "problem": None, "lease_until": now, "lease_token": None, "bytes_stored": 0}

    async def _authorize(self, actor, row):
        if row["origin_task_id"]:
            _, task = await self._source(actor, row["definition"], task_id=row["origin_task_id"])
            if row["origin_ref"] and task.result_ref != row["origin_ref"]:
                raise NotFound(_SOURCE_UNAVAILABLE)
        elif row["definition"]["producer"] == "dialogue":
            await self.store.get("conversations", row["definition"]["conversation_id"], actor)

    async def list(self, actor, *, before=None, limit=30):
        async with self.store.transaction() as tx:
            rows = await tx.rows(_RUNS, {**_owner(actor), "deleted_at": None}, limit=_MAX_RUNS)
        ordered = sorted(rows, key=lambda row: (row["created_at"], row["id"]), reverse=True)
        if before is not None:
            index = next((index for index, row in enumerate(ordered) if row["id"] == before), None)
            if index is None:
                raise NotFound("科研历史记录已移除，可以重新加载。")
            ordered = ordered[index + 1:]
        views = []
        for row in ordered[:limit]:
            try:
                await self._authorize(actor, row)
            except NotFound:
                views.append(_view(row | {"status": "unavailable", "result": {}, "problem": _SOURCE_UNAVAILABLE}) | {"origin": None})
            else:
                views.append(_view(row))
        return {"items": views, "next_before": ordered[limit - 1]["id"] if len(ordered) > limit else None}

    async def get(self, actor, run_id):
        row = await self._owned(actor, run_id)
        await self._authorize(actor, row)
        return _view(row, include_preview=True)

    async def file(self, actor, run_id, format):
        row = await self._owned(actor, run_id)
        await self._authorize(actor, row)
        async with self.store.transaction() as tx:
            await tx.owned(_RUNS, run_id, actor)
            file = await tx.get(_EXPORTS, run_id + ":" + format)
        if not file:
            raise NotFound("该历史记录没有保存此格式。")
        if sha256(file["content"]).hexdigest() != file["sha256"]:
            raise InvalidTransition("历史文件校验失败，暂时无法下载。")
        await self._authorize(actor, row)
        return file["content"], file["sha256"]

    async def delete(self, actor, run_id):
        async with self.store.transaction() as tx:
            row = await tx.owned(_RUNS, run_id, actor, lock=True, include_deleted=True)
            if not row["deleted_at"]:
                await tx.remove_research_exports(run_id)
                await tx.update(_RUNS, run_id, {"deleted_at": self.clock(), "status": "deleted", "result": {},
                                               "definition": {}, "bytes_stored": 0, "origin_task_id": None,
                                               "origin_ref": None, "problem": None, "lease_token": None})

    async def _claim(self, actor, run_id):
        async with self.store.transaction() as tx:
            row = await tx.owned(_RUNS, run_id, actor, lock=True)
            now = self.clock()
            if row["status"] != "pending" or row["lease_until"] > now:
                return None
            return await tx.update(_RUNS, run_id, {"lease_token": uuid4().hex, "lease_until": now + timedelta(seconds=90)})

    async def _material(self, actor, row):
        definition = row["definition"]
        if definition["producer"] == "sql_exec":
            from agent.data_agent.synth import synth_s3eval
            rows = await to_thread(synth_s3eval, count=definition["count"], difficulty=definition["difficulty"] or "medium")
            return rows, None
        conv, task = await self._source(actor, definition, task_id=row["origin_task_id"])
        if not task.status.terminal:
            return None, None
        if task.status != TaskStatus.SUCCEEDED or not task.result_ref:
            raise InvalidRequest("原会话的合成任务未成功完成，可以打开该对话检查。")
        text, _ = await self.dialogue.artifact_view(actor, conv, definition["message_id"], task.result_ref)
        return _parse_research_rows(text, definition), task.result_ref

    async def _launch_dialogue(self, actor, claim):
        definition = claim["definition"]
        source = definition["source_id"]
        entry = await self.dialogue.submit(actor, definition["conversation_id"], claim["id"], definition["prompt"],
                                           "analysis" if source else "text", [source] if source else [], None)
        origin = {name: value for name, value in definition.items() if name != "prompt"}
        origin["message_id"] = message_ids(entry)[1]
        async with self.store.transaction() as tx:
            row = await tx.owned(_RUNS, claim["id"], actor, lock=True, include_deleted=True)
            if row["status"] == "pending" and row["lease_token"] == claim["lease_token"] and not row["deleted_at"]:
                await tx.update(_RUNS, row["id"], {"definition": origin, "origin_task_id": entry["task_id"],
                                                 "lease_token": None, "lease_until": self.clock()})

    async def _store_result(self, actor, claim, result=None, files=None, error=None, origin_ref=None):
        async with self.store.transaction() as tx:
            row = await tx.owned(_RUNS, claim["id"], actor, lock=True, include_deleted=True)
            if row["status"] != "pending" or row["lease_token"] != claim["lease_token"] or row["deleted_at"]:
                return
            now = self.clock()
            if result is None and error is None:
                await tx.update(_RUNS, row["id"], {"lease_token": None, "lease_until": now + timedelta(seconds=5)})
                return
            stored_size = sum(len(content) for content, _ in (files or {}).values())
            await tx.lock_scope(actor.scope_id)
            total = sum(run["bytes_stored"] for run in await tx.rows(_RUNS, {**_owner(actor), "deleted_at": None}))
            if total + stored_size > _MAX_ACCOUNT_BYTES:
                error = "科研历史文件已达到存储上限，请移除无用记录后重新合成。"
            if error is None:
                for format, (content, digest) in files.items():
                    await tx.insert(_EXPORTS, {"id": row["id"] + ":" + format, "run_id": row["id"],
                                              "format": format, "content": content, "sha256": digest})
            await tx.update(_RUNS, row["id"], {"status": "failed" if error else "ready", "updated_at": now, "problem": error,
                                              "result": {} if error else result, "bytes_stored": 0 if error else stored_size,
                                              "origin_ref": origin_ref, "lease_token": None, "lease_until": now})

    async def finalize(self, actor, run_id):
        row = await self._claim(actor, run_id)
        if row:
            try:
                if row["definition"]["producer"] == "dialogue" and not row["origin_task_id"]:
                    await self._launch_dialogue(actor, row)
                    return await self.get(actor, run_id)
                material, origin_ref = await self._material(actor, row)
                if material is None:
                    await self._store_result(actor, row)
                else:
                    result, files = await to_thread(_prepare_files, material, row["definition"]["formats"])
                    await self._authorize(actor, row)
                    await self._store_result(actor, row, result, files, origin_ref=origin_ref)
            except NotFound:
                await self._store_result(actor, row, error=_SOURCE_UNAVAILABLE)
            except InvalidRequest as exc:
                await self._store_result(actor, row, error=str(exc))
        return await self.get(actor, run_id)

    async def tick(self):
        async with self.store.transaction() as tx:
            rows = await tx.rows(_RUNS, {"status": "pending"}, lt={"lease_until": self.clock() + timedelta(microseconds=1)},
                                 order="lease_until", limit=4)
        for row in rows:
            try:
                await self.finalize(Actor(scope_id=row["scope_id"], actor_id=row["actor_id"]), row["id"])
            except NotFound:
                continue
