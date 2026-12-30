"""Main's scope-bound access to confirmed facts and archived analyses."""
from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from pathlib import Path

from pydantic import ValidationError

from ..capabilities.analysis import ANALYSIS_V5, VERSIONED_ANALYSIS, analysis_pack, is_dialogue_analysis
from ..contracts import (
    Actor, AgentRole, CheckResult, FeatureFlags, MemoryKind, MemoryRecord, MemoryStatus, NotFound, Task, TaskStatus,
    RunLane, TriggerType, canonical_hash,
)
from ..storage.memory_store import is_current
from .analysis_types import BaselineBody

MAIN_MEMORY_KINDS = frozenset({MemoryKind.FACT, MemoryKind.ANALYSIS})
PROJECT_RULE = "project-rule:"


def rule_scope(project_id, source_ids):
    # Stable over version replacement, deliberately broken by unbinding or changing tables.
    return PROJECT_RULE + canonical_hash([project_id, sorted(source_ids)])


MEMORY_REF_PATTERN = r"^memory:(mem_[0-9a-f]{32})@([1-9][0-9]{0,18})$"
_MEMORY_REF = re.compile(MEMORY_REF_PATTERN)


def memory_coordinates(ref: str) -> tuple[str, int]:
    match = _MEMORY_REF.fullmatch(ref)
    if match is None:
        raise NotFound("memory not found")
    return match[1], int(match[2])


def verified_memory_refs(checks: Sequence[CheckResult]) -> list[str]:
    return list(dict.fromkeys(
        ref for check in checks if check.id == "analysis_time_evidence"
        for ref in check.memory_refs
    ))


class MainMemoryLookup:
    """Derive data-source identity once from server-validated files, never model tags."""

    def __init__(self, memory, delivery, features: Mapping[str, FeatureFlags]):
        self.memory = memory
        self.delivery = delivery
        self.features = features

    def enabled(self, task: Task) -> bool:
        return analysis_pack(task.capability_ref, task.agent_role,
                             self.features.get(task.scope_id, FeatureFlags())) == ANALYSIS_V5

    async def source_scope(self, scope_id: str, refs: Sequence[str]) -> str | None:
        paths = set()
        for ref in refs:
            if not ref.startswith("file:"):
                continue
            raw = ref.removeprefix("file:").removeprefix("//")
            if not raw:
                return None
            path = Path(raw).expanduser().resolve()
            subject = await self.delivery.repos.subscriptions.version_subject(scope_id, str(path))
            logical = Path(subject).resolve() if subject else path
            if not all(self.delivery.policy.check_path(p, scope_id=scope_id, role=AgentRole.MAIN).allowed
                       for p in (path, logical)):
                return None
            if not subject and not await self.delivery.repos.subscriptions.current_versions(scope_id, [str(logical)]):
                return None
            paths.add(str(logical))
        if not paths:
            return None
        return "dataset-scope:" + canonical_hash(sorted(paths))

    async def visible(self, task: Task, record: MemoryRecord, project: str | None) -> bool:
        if (record.scope_id != task.scope_id or record.kind not in MAIN_MEMORY_KINDS
                or not is_current(record, self.memory.clock())):
            return False
        if record.kind == MemoryKind.FACT:
            if record.status != MemoryStatus.CONFIRMED or not project or record.subject_ref != project:
                return False
        elif not record.source_ref.startswith("task:"):
            return False
        if not await self.delivery.memory_permitted(record, actor=Actor(scope_id=task.scope_id, actor_id=task.actor_id)):
            return False
        if record.kind != MemoryKind.ANALYSIS:
            return True
        try:
            archive = BaselineBody.model_validate_json(await self.contents(task, record))
        except (NotFound, UnicodeError, ValidationError):
            return False
        if record.source_ref != f"task:{archive.task_id}":
            return False
        from ..delivery.service import verified_result
        from ..results.checkers.analysis_artifacts import GRAIN_NOTICE_CHECK, GRAIN_OUTPUT_CHECK, GRAIN_REVIEW_CHECK

        try:
            original = await self.delivery.repos.tasks.get(task.scope_id, archive.task_id)
            proof = await verified_result(self.delivery.repos, original, original.result_ref)
        except NotFound:
            return False
        if proof and any(check.id in {GRAIN_REVIEW_CHECK, GRAIN_OUTPUT_CHECK, GRAIN_NOTICE_CHECK} and check.evidence_refs
                         for check in proof.checks):
            return False
        # A version-store mount may stay authorized after access to the
        # underlying registered dataset was revoked. Recheck both identities.
        return (bool(archive.sources)
                and all(self.delivery.policy.check_path(Path(source.path).resolve(),
                                                        scope_id=task.scope_id, role=AgentRole.MAIN).allowed
                        for source in archive.sources))

    def tool_allowed(self, task: Task, name: str) -> bool:
        if name == "memory.search" and task.request_key.startswith("dialogue:"):
            return False
        return self.enabled(task) and self.delivery.policy.check_tool(
            name, scope_id=task.scope_id, role=task.agent_role, tool_policy_ref="main_tools@1",
            capability_ref=task.capability_ref,
        ).allowed

    async def project_rules(self, task, conversation, body):
        """Snapshot pointers for an ordinary foreground analysis. Never infer persistence from chat."""
        from .recommendations import no_memory

        if (not is_dialogue_analysis(task) or task.trigger_type != TriggerType.USER
                or task.run_lane != RunLane.FOREGROUND or task.agent_role != AgentRole.MAIN or task.subscription_id
                or not self.tool_allowed(task, "memory.read") or no_memory(task.goal)
                or conversation["kind"] != "project" or not conversation["project_id"] or not body["selected"]
                or body["mode"] != "analysis" or any(body.get(k) for k in (
                    "workflow", "workflow_parent", "feishu_inbound_id", "workspace_snapshot_id",
                    "order_refund_origin", "workbook_formula", "reply_to"))):
            return []
        actor = Actor(scope_id=task.scope_id, actor_id=task.actor_id)
        if not (await self.delivery.dialogue.store.profile(actor))["use_memory"]:
            return []
        ids = [pin["id"] for pin in body["selected"]]
        if any(key.startswith("att_") for key in ids):
            return []
        subject = rule_scope(conversation["project_id"], ids)
        records = await self.memory.memories.current(
            task.scope_id, now=self.memory.clock(), kinds=[MemoryKind.FACT], subject_ref=subject)
        return [f"memory:{r.id}@{r.version}" for r in records
                if r.source_ref == f"user:{actor.actor_id}" and await self.visible(task, r, subject)][:4]

    async def dialogue_archive_task(self, task: Task) -> Task:
        """Resolve the exact assistant analysis explicitly quoted by this user."""
        from ..dialogue import message_ids

        dialogue = self.delivery.dialogue
        actor = Actor(scope_id=task.scope_id, actor_id=task.actor_id)
        await dialogue.check_task(actor, task)
        entry = await dialogue.store.run_entry(task.id)
        conversation = await dialogue.store.get("conversations", task.conversation_id, actor)
        reply = entry["body"].get("reply_to")
        if not reply or entry["body"].get("workflow_parent"):
            raise NotFound("no analysis archive was explicitly selected")
        parent = await dialogue.parent(actor, conversation, reply)
        if parent is None or parent["kind"] != "turn" or reply != message_ids(parent)[1]:
            raise NotFound("no analysis archive was explicitly selected")
        prior = await dialogue.tasks.get(actor.scope_id, parent["task_id"])
        if ((prior.scope_id, prior.actor_id, prior.conversation_id) != (task.scope_id, task.actor_id, task.conversation_id)
                or prior.capability_ref not in VERSIONED_ANALYSIS
                or prior.status != TaskStatus.SUCCEEDED):
            raise NotFound("no analysis archive was explicitly selected")
        return prior

    async def dialogue_archive_ref(self, task: Task) -> str | None:
        if not self.tool_allowed(task, "memory.read"):
            return None
        try:
            prior = await self.dialogue_archive_task(task)
            records = await self.memory.memories.list(
                task.scope_id, now=self.memory.clock(), kinds=[MemoryKind.ANALYSIS],
                source_ref=f"task:{prior.id}", limit=1,
            )
            if records and await self.visible(task, records[0], None):
                return f"memory:{records[0].id}@{records[0].version}"
        except NotFound:
            return None
        return None

    async def resolve(self, task: Task, ref: str, *, need_read=True) -> MemoryRecord:
        if not self.enabled(task) or (need_read and not self.tool_allowed(task, "memory.read")):
            raise NotFound("memory not found")
        identity, version = memory_coordinates(ref)
        record = await self.memory.memories.get(task.scope_id, identity)
        project = None
        if task.request_key.startswith("dialogue:") and record.kind == MemoryKind.FACT:
            actor = Actor(scope_id=task.scope_id, actor_id=task.actor_id)
            dialogue = self.delivery.dialogue
            await dialogue.check_task(actor, task, current=True)
            entry, conversation = await dialogue.store.owned_run(actor, task.id)
            body = entry["body"]
            if (ref not in body.get("project_rules", ()) or record.source_ref != f"user:{actor.actor_id}"
                    or not (await dialogue.store.profile(actor))["use_memory"]):
                raise NotFound("memory not found")
            project = rule_scope(conversation["project_id"], [p["id"] for p in body["selected"]])
        elif task.request_key.startswith("dialogue:"):
            prior = await self.dialogue_archive_task(task)
            if record.kind != MemoryKind.ANALYSIS or record.source_ref != f"task:{prior.id}":
                raise NotFound("memory not found")
        elif record.kind == MemoryKind.FACT:
            project = await self.source_scope(task.scope_id, task.input_refs)
        if record.version != version or not await self.visible(task, record, project):
            raise NotFound("memory not found")
        return record

    async def filter_search(self, task: Task, summary: str) -> list[dict]:
        rows = json.loads(summary)
        if not isinstance(rows, list):
            raise ValueError("memory search result is malformed")
        if not self.tool_allowed(task, "memory.search"):
            return []
        visible = []
        for row in rows:
            if not isinstance(row, dict) or not isinstance(row.get("ref"), str):
                raise ValueError("memory search result is malformed")
            try:
                await self.resolve(task, row["ref"], need_read=False)
            except NotFound:
                continue
            visible.append(row)
        return visible

    async def contents(self, task: Task, record: MemoryRecord) -> str:
        content = await self.memory.artifacts.read(
            record.content_ref, Actor(scope_id=task.scope_id, actor_id=task.actor_id)
        )
        return content.content.decode("utf-8")
