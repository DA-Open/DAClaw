"""Turn a finished data-analysis task into an ANALYSIS baseline.

Everything here is read from what the task already produced: the verification
record names the queries, the artifacts hold their SQL and values, the connect
actions hold the bytes that were read. No model call and no SQL runs, so the
answer has already reached the user before this starts.
"""
from __future__ import annotations

import csv
import io
import json
import logging
from collections.abc import Callable
from datetime import datetime
from hashlib import sha256
from pathlib import Path

from ..config import PilotClock
from ..contracts import (
    ActionStatus,
    Actor,
    AgentRole,
    HarnessError,
    MemoryKind,
    MemoryStatus,
    Task,
    TaskOutcome,
    TaskStatus,
    TriggerType,
    VerificationStatus,
    utcnow,
)
from ..interfaces import ArtifactStore
from ..results.checkers.analysis_artifacts import markdown_answer
from ..results.verifier import _norm, markdown_headings
from ..storage.repositories import Repositories
from ..capabilities.analysis import VERSIONED_ANALYSIS
from .analysis_types import ANSWER_CHARS
from .memory_lookup import verified_memory_refs

log = logging.getLogger(__name__)

INLINE_VALUES = 20
SUMMARY_CHARS = 300


def _watch_columns(evidence):
    grain = evidence.get("join_grain") or {}
    warnings = [item for item in (evidence.get("data_quality") or {}).get("identity", [])
                if item.get("status") == "ambiguous"]
    if grain.get("status") == "suspected":
        warnings.extend(grain.get("findings", []))
    blocked = {name for item in warnings for name in item.get("output_columns", [])}
    # The scalar list is deliberately empty for series. Retain verified
    # measures for an explicitly selected breakdown without making any row
    # a single-value watch candidate.
    series = evidence.get("row_count", 0) > 1
    numeric = evidence.get("series_numeric_columns" if series else "numeric_columns")
    if not blocked:
        return numeric
    return [name for name in (numeric if numeric is not None else evidence["columns"]) if name not in blocked]


class BaselineWriter:
    """AfterCommit hook: write one ANALYSIS memory per successful analysis task."""

    def __init__(self, repos: Repositories, memories, artifacts: ArtifactStore, *,
                 clock: Callable[[], datetime] = utcnow, pilot_clock: PilotClock | None = None) -> None:
        self._repos = repos
        self._memories = memories
        self._artifacts = artifacts
        self._clock = clock
        self._pilot_clock = pilot_clock

    async def __call__(self, task: Task, outcome: TaskOutcome) -> None:
        try:
            await self.write(task, outcome)
        except (HarnessError, OSError, ValueError) as exc:
            log.warning("baseline for task %s skipped: %s", task.id, exc)

    async def recover(self, scopes) -> None:
        """Replay committed analysis tasks whose post-commit memory write was interrupted."""
        for task, verification_ref in await self._repos.tasks.recoverable_baselines(tuple(scopes)):
            outcome = TaskOutcome(status=TaskStatus.SUCCEEDED, result_ref=task.result_ref,
                                  verification_ref=verification_ref)
            try:
                await self.write(task, outcome, created_at=task.created_at)
            except (HarnessError, OSError, ValueError) as exc:
                log.warning("baseline repair for task %s failed: %s", task.id, exc)

    async def write(self, task: Task, outcome: TaskOutcome, *, created_at: datetime | None = None) -> None:
        if not task.capability_ref.startswith("data_analysis@") or task.agent_role is not AgentRole.MAIN:
            return
        if outcome.status is not TaskStatus.SUCCEEDED or outcome.verification_ref is None:
            return
        verification = await self._repos.verifications.get(outcome.verification_ref)
        if (verification.task_id != task.id or verification.result_ref != outcome.result_ref
                or verification.status is not VerificationStatus.PASSED):
            return
        check = next((c for c in verification.checks if c.id in {"query_evidence", "analysis_time_evidence"}), None)
        queries, science_outputs = await self._queries(task, check.evidence_refs if check else [])
        if not queries and not science_outputs:
            return
        sources = await self._sources(task)
        if not sources:
            return
        archive = {
            "task_id": task.id,
            "actor_id": task.actor_id,
            "conversation_id": task.conversation_id,
            "question": task.goal,
            "sources": sources,
            "queries": queries,
            "answer": await self._answer(task, outcome),
        }
        if science_outputs:
            archive["science_outputs"] = science_outputs
        if task.capability_ref in VERSIONED_ANALYSIS:
            checked = {result.id: result.evidence_refs for result in verification.checks}
            memory_refs = verified_memory_refs(verification.checks)
            if memory_refs:
                archive["memory_refs"] = memory_refs
            archive["chart_refs"] = checked["chart_provenance"]
            archive["report_ref"] = None
            for ref in checked["report_numbers"]:
                if not ref.startswith("art_"):
                    continue
                attachment = await self._repos.artifacts.get(task.scope_id, ref)
                if attachment.media_type == "text/html" and (attachment.name or "").startswith("report/"):
                    archive["report_ref"] = ref
                    break
        body = json.dumps(archive, ensure_ascii=False, sort_keys=True)
        tables = [label for source in sources for label in source["tables"]]
        tags = list(dict.fromkeys([*tables, *[Path(source["path"]).stem for source in sources]]))
        pilot = self._pilot_clock
        if pilot and task.trigger_type is TriggerType.USER and pilot.matches(task.scope_id, task.actor_id):
            created_at = task.created_at
        created_at = created_at or self._clock()
        await self._memories.remember(
            task.scope_id,
            "harness",
            MemoryKind.ANALYSIS,
            body,
            status=MemoryStatus.CONFIRMED,
            summary=task.goal[:SUMMARY_CHARS],
            tags=tags[:16],
            source_ref=f"task:{task.id}",
            subject_ref=sources[0]["path"],
            expires_at=None,
            created_at=created_at,
        )

    async def _queries(self, task: Task, refs: list[str]) -> tuple[list[dict], list[dict]]:
        queries, science_outputs = [], []
        for ref in refs:
            if not ref.startswith("art_"):
                continue
            evidence = json.loads((await self._artifacts.read(ref, self._actor(task))).content)
            content = (await self._artifacts.read(evidence["csv_ref"], self._actor(task))).content
            reader = csv.reader(io.StringIO(content.decode("utf-8")))
            if next(reader, None) != evidence["columns"]:
                raise ValueError("archived CSV does not match the verified columns")
            rows = [row for _, row in zip(range(INLINE_VALUES), reader)]
            preview = {
                "query_ref": ref,
                "columns": evidence["columns"],
                "row_count": evidence["row_count"],
                "row_count_capped": evidence.get("row_count_capped", False),
                "values": rows,
            }
            if "science" in evidence:
                audit = evidence["science"]
                if (not audit or not evidence.get("source_versions") or preview["row_count_capped"]
                        or audit.get("output_sha256") != sha256(content).hexdigest()):
                    raise ValueError("science output or its locked versions are unavailable")
                science_outputs.append(dict(preview, method=audit["spec"]["method"],
                                            source_versions=sorted(set(evidence["source_versions"].values())),
                                            numeric_columns=evidence.get("numeric_columns")))
            else:
                queries.append(dict(preview, sql=evidence["sql"], numeric_columns=_watch_columns(evidence)))
        return queries, science_outputs

    async def _sources(self, task: Task) -> list[dict] | None:
        sources = []
        for action in await self._repos.actions.list_for_task(task.id):
            if action.tool != "data.connect" or action.status is not ActionStatus.SUCCEEDED:
                continue
            if not action.args_ref or not action.result_ref:
                continue
            args = json.loads((await self._artifacts.read(action.args_ref, self._actor(task))).content)
            result = json.loads((await self._artifacts.read(action.result_ref, self._actor(task))).content)
            data = result.get("data") or {}
            if not data.get("sha256") or not data.get("tables"):
                log.warning("task %s connected %s before digests were recorded", task.id, args.get("path"))
                return None
            path = args["path"]
            subscriptions = self._repos.subscriptions
            subject = await subscriptions.version_subject(task.scope_id, path) if subscriptions else None
            path = subject or path
            prior = next((source for source in sources if source["path"] == path), None)
            if prior is not None:
                if prior["sha256"] != data["sha256"]:
                    log.warning("task %s used multiple revisions of the same baseline source", task.id)
                    return None
                continue
            sources.append({
                "path": path,
                "sha256": data["sha256"],
                "size_bytes": data["size_bytes"],
                # The connector normalises .ddb to duckdb; reuse its answer.
                "kind": data.get("kind") or Path(path).suffix.lower().lstrip("."),
                "table": data["table"],
                "tables": data["tables"],
                "row_count": data["row_count"],
            })
        return sources

    async def _answer(self, task: Task, outcome: TaskOutcome) -> str:
        text = (await self._artifacts.read(outcome.result_ref, self._actor(task))).content.decode("utf-8")
        if task.capability_ref in VERSIONED_ANALYSIS:
            # Citations are part of the memory contract, even when hidden by the UI.
            return markdown_answer(text).strip()[:ANSWER_CHARS]
        inside, lines = False, []
        for line in text.splitlines():
            heading = markdown_headings(line)
            if heading:
                inside = _norm(heading[0]) == "answer"
                continue
            if inside:
                lines.append(line)
        return "\n".join(lines).strip()[:ANSWER_CHARS]

    def _actor(self, task: Task) -> Actor:
        return Actor(actor_id="harness", scope_id=task.scope_id)


__all__ = ["BaselineWriter"]
