"""Proactive's read-only memory tools; every lookup uses AuthorizedCall.scope_id."""
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from ...contracts import Actor, AgentRole, ErrorCode, MemoryKind, NotFound, ToolResult, ToolSpec, ToolStatus, canonical_json
from ...personal.analysis_types import BaselineBody
from ...personal.memory import ALL_RECORDS
from ...storage.memory_store import is_current
from ...capabilities.analysis import ANALYSIS_V5
from ...personal.memory_lookup import MAIN_MEMORY_KINDS, PROJECT_RULE, MainMemoryLookup
from ...results.checkers.analysis_evidence import ARCHIVE_QUERY_ERRORS, AnalysisEvidence
from .files import _Base, _failed


class SearchArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    query: str = Field(min_length=1, max_length=200)
    kinds: list[Literal["preference", "fact", "analysis", "episode"]] | None = None
    limit: int = Field(5, ge=1, le=10)


class MainSearchArgs(SearchArgs):
    kinds: list[MemoryKind] | None = None


class ReadArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    ref: str = Field(pattern=r"^memory:mem_[0-9a-f]{32}@[1-9]\d*$")


class MainReadArgs(ReadArgs):
    query_ref: str | None = Field(None, min_length=1, max_length=256)


def _view(record):
    return dict(ref=f"memory:{record.id}@{record.version}", kind=record.kind, status=record.status,
                summary=record.summary, tags=record.tags)


class MemorySearchConnector(_Base):
    spec = ToolSpec(name="memory.search", description=(
        "输入 1–3 个用空格分开的短关键词，例如 `班车 时刻`，不要输入完整句子。返回当前记忆的摘要和引用。"),
        input_schema=SearchArgs.model_json_schema(), read_only=True, side_effects=False, idempotent=True)

    main_execution_spec = spec.model_copy(update={"input_schema": MainSearchArgs.model_json_schema()})
    main_spec = spec.model_copy(update={
        "description": "搜索已确认的业务口径与历史分析，返回有权读取的摘要和版本化引用。",
        "input_schema": spec.input_schema | {"properties": spec.input_schema["properties"] | {
            "kinds": {"type": "array", "items": {"enum": ["fact", "analysis"], "type": "string"}},
        }},
    })

    def __init__(self, memory, delivery, main: MainMemoryLookup | None = None):
        self.memory = memory
        self.delivery = delivery
        self.main = main

    async def execute(self, call):
        try:
            if call.agent_role == AgentRole.MAIN and self.main:
                task = await self.delivery.repos.tasks.get(call.scope_id, call.task_id)
                if task.capability_ref == ANALYSIS_V5:
                    return await self._main_search(task, MainSearchArgs.model_validate(call.args))
            args = SearchArgs.model_validate(call.args)
            kinds = args.kinds
            if call.agent_role != AgentRole.PROACTIVE:
                requested = MemoryKind if kinds is None else kinds
                kinds = [kind for kind in requested if kind != MemoryKind.EPISODE]
            records = await self.memory.memories.search(call.scope_id, args.query, now=self.memory.clock(),
                                                        kinds=kinds, limit=ALL_RECORDS)
        except ValueError as exc:
            return _failed(ErrorCode.INVALID_REQUEST, str(exc))
        items = []
        for record in records:
            if record.observations or (record.subject_ref or "").startswith(PROJECT_RULE):
                continue
            if await self.delivery.memory_permitted(record, actor=Actor(scope_id=call.scope_id, actor_id=call.actor_id) if call.actor_id else None):
                items.append({**_view(record), "updated_at": record.updated_at.isoformat()})
                if len(items) == args.limit:
                    break
        return ToolResult(status=ToolStatus.SUCCEEDED, summary=canonical_json(items))

    async def _main_search(self, task, args):
        if not self.main.tool_allowed(task, "memory.search"):
            return _failed(ErrorCode.FORBIDDEN, "memory search is not granted")
        kinds = MAIN_MEMORY_KINDS if args.kinds is None else MAIN_MEMORY_KINDS.intersection(args.kinds)
        if not kinds:
            return ToolResult(status=ToolStatus.SUCCEEDED, summary="[]")
        project = await self.main.source_scope(task.scope_id, task.input_refs) if MemoryKind.FACT in kinds else None
        records = await self.memory.memories.search(task.scope_id, args.query, now=self.memory.clock(),
                                                    kinds=kinds, limit=ALL_RECORDS)
        items = []
        for record in records:
            if await self.main.visible(task, record, project):
                items.append({**_view(record), "updated_at": record.updated_at.isoformat()})
                if len(items) == args.limit:
                    break
        return ToolResult(status=ToolStatus.SUCCEEDED, summary=canonical_json(items))


class MemoryReadConnector(_Base):
    spec = ToolSpec(name="memory.read", description="按 memory:<id>@<version> 引用读取当前有效记忆的正文。",
        input_schema=ReadArgs.model_json_schema(), read_only=True, side_effects=False, idempotent=True)

    main_spec = spec.model_copy(update={
        "description": "读取当前获授权的已确认口径或历史分析。历史分析返回每条查询的锁定版本。可指定 query_ref 只取该查询的版本。",
        "input_schema": MainReadArgs.model_json_schema(),
    })

    def __init__(self, memory, delivery, main: MainMemoryLookup | None = None):
        self.memory = memory
        self.delivery = delivery
        self.main = main

    async def execute(self, call):
        try:
            if call.agent_role == AgentRole.MAIN and self.main:
                task = await self.delivery.repos.tasks.get(call.scope_id, call.task_id)
                if task.capability_ref == ANALYSIS_V5:
                    return await self._main_read(task, MainReadArgs.model_validate(call.args))
            args = ReadArgs.model_validate(call.args)
            memory_id, version = args.ref.removeprefix("memory:").split("@")
            record = await self.memory.memories.get(call.scope_id, memory_id)
            if (record.observations or (record.subject_ref or "").startswith(PROJECT_RULE)
                    or not is_current(record, self.memory.clock()) or record.version != int(version)
                    or not await self.delivery.memory_permitted(record, actor=Actor(scope_id=call.scope_id, actor_id=call.actor_id) if call.actor_id else None)):
                raise NotFound("memory is not current or visible")
            _, text = await self.memory.read(call.scope_id, "harness", memory_id,
                                             include_episode=call.agent_role == AgentRole.PROACTIVE)
        except NotFound:
            return _failed(ErrorCode.NOT_FOUND, "memory not found")
        data = {**_view(record), "text": text[:4000]}
        return ToolResult(status=ToolStatus.SUCCEEDED, summary=canonical_json(data), data=data)

    async def _main_read(self, task, args: MainReadArgs) -> ToolResult:
        record = await self.main.resolve(task, args.ref)
        text = await self.main.contents(task, record)
        data = {**_view(record), "archived_at": record.created_at.isoformat()}
        if args.query_ref is None:
            data["text"] = text[:8000]
        elif record.kind is not MemoryKind.ANALYSIS:
            return _failed(ErrorCode.INVALID_REQUEST, "query_ref requires an analysis archive")
        if record.kind == MemoryKind.FACT and task.request_key.startswith("dialogue:"):
            actor = Actor(scope_id=task.scope_id, actor_id=task.actor_id)
            await self.delivery.dialogue.store.remember_context_refs(
                actor, task, [args.ref], field="project_evidence")
        if record.kind is MemoryKind.ANALYSIS:
            try:
                data["query_source_versions"] = await self._query_versions(record, text, args.query_ref)
            except ValueError as exc:
                return _failed(ErrorCode.INVALID_REQUEST, str(exc))
        return ToolResult(status=ToolStatus.SUCCEEDED, summary=canonical_json(data), data=data)

    async def _query_versions(self, record, text, query_ref):
        archive = BaselineBody.model_validate_json(text)
        refs = [query.query_ref for query in archive.archived_queries if query_ref is None or query.query_ref == query_ref]
        if query_ref is not None and not refs:
            raise ValueError("query_ref is not recorded in the analysis archive")
        versions: dict[str, list[str] | None] = dict.fromkeys(refs)
        try:
            evidence = await AnalysisEvidence.for_archive(self.delivery.repos, self.memory.artifacts, record)
        except ARCHIVE_QUERY_ERRORS:
            return versions

        for ref in versions:
            try:
                table = await evidence.table(ref)
            except ARCHIVE_QUERY_ERRORS:
                continue
            digests = sorted(set(table.record.source_versions.values()))
            prefixes = [digest[:12] for digest in digests]
            versions[ref] = prefixes if len(set(prefixes)) == len(digests) else digests
        return versions
