"""Export scoped runtime evidence and its ArtifactStore content."""

from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime
from hashlib import sha256
import json
import os
from pathlib import Path
import re
from tempfile import NamedTemporaryFile
from typing import Literal

from .contracts import Actor, EventType, NotFound, Usage, utcnow
from .delivery.service import DeliveryService, artifact_tasks, paths_allowed
from .interfaces import ArtifactStore
from .tasks.proactive_controller import active
from .results.artifacts import ArtifactIntegrityError
from .storage.repositories import Repositories

_SECRET_NAME = re.compile(r"(?:API_KEY|ACCESS_TOKEN|AUTH_TOKEN|APP_SECRET|PASSWORD|_DSN|_BASE_URL)$")
_SECRET_PATTERN = re.compile(
    r"(?i)\b(?:sk-[\w-]{12,}|bearer\s+[\w.+/=-]{6,}|(?:tenant_access_token|api[_-]?key|token|secret)"
    r"""['"]?\s*[:=]\s*['"]?[\w.+/=-]{6,})"""
)
_LOCATION = re.compile(
    r"""(?ix)(?:file://[^\s<>"']+|(?:https?|postgres(?:ql)?(?:\+asyncpg)?)://[^\s<>"']+)"""
    r"""|(?<![\w/])(?:[a-z]:[\\/]|\\\\|/(?:mnt|home|users|tmp|var|private|opt|srv|root|data|etc)/)[^\s<>"',()\]}]+"""
)


@dataclass(frozen=True)
class TraceMetadata:
    user_kind: Literal["simulated", "real"]
    model_kind: Literal["scripted", "real"]
    provider: str
    model: str
    cost_usd: float | None = None


def _digest(value: str) -> str:
    return sha256(value.encode()).hexdigest()


class TraceRedactor:
    """Redact both values and dictionary keys before writing any trace files."""

    def __init__(self, secret_values=()):
        values = set(secret_values)
        for name, value in os.environ.items():
            if _SECRET_NAME.search(name):
                values.add(value)
            if name.endswith(("_API_KEY_ENV", "_APP_SECRET_ENV")):
                values.add(os.environ.get(value, ""))
        self.secrets = sorted(filter(None, values), key=len, reverse=True)
        self.count = 0

    def text(self, value):
        for secret in self.secrets:
            hits = value.count(secret)
            if hits:
                value = value.replace(secret, "<redacted>")
                self.count += hits
        value, hits = _SECRET_PATTERN.subn("<redacted>", value)
        self.count += hits

        def hide_location(match):
            self.count += 1
            return f"<location:{_digest(match.group())[:16]}>"

        return _LOCATION.sub(hide_location, value)

    def walk(self, value):
        if isinstance(value, str):
            return self.text(value)
        if isinstance(value, list):
            return [self.walk(item) for item in value]
        if isinstance(value, dict):
            return {self.text(key): self.walk(item) for key, item in value.items()}
        return value


class _Artifacts:
    def __init__(self, store, scope_id, repos, visible_tasks):
        self.store = store
        self.repos = repos
        self.visible_tasks = visible_tasks
        self.actor = Actor(scope_id=scope_id, actor_id="harness")
        self.records = {}
        self.counts = dict(resolved=0, missing=0, corrupt=0)

    async def get(self, ref):
        if not ref:
            return None
        ref = ref.removeprefix("query:")
        if ref in self.records:
            return self.records[ref]
        try:
            metadata = await self.repos.artifacts.get(self.actor.scope_id, ref)
            if not artifact_tasks(metadata).issubset(self.visible_tasks):
                return {"redacted": True}
            content = await self.store.read(ref, self.actor)
            body = content.content
            media_type = content.ref.media_type
            record = {"ref": ref, "name": content.ref.name, "media_type": media_type}
            if "json" in media_type:
                record["content"] = json.loads(body)
            elif media_type.startswith("text/"):
                record["content"] = body.decode("utf-8")
            else:
                record["binary"] = {"size_bytes": len(body), "sha256": sha256(body).hexdigest()}
            status = "resolved"
        except NotFound:
            status, record = "missing", {"ref": ref, "missing": True}
        except (ArtifactIntegrityError, ValueError, OSError):
            status, record = "corrupt", {"ref": ref, "corrupt": True}
        self.counts[status] += 1
        self.records[ref] = record
        return record


def _source_versions(snapshot):
    versions = snapshot.get("source_versions")
    if versions:
        return versions
    if snapshot.get("new_sha256"):
        return {snapshot["path"]: {"old_sha256": snapshot.get("old_sha256"), "sha256": snapshot["new_sha256"]}}
    return {}


class TraceExporter:
    """Read-only runtime export. Deletion applies to generated trace files."""

    def __init__(self, repos: Repositories, artifacts: ArtifactStore, *, secret_values=(),
                 delivery: DeliveryService | None = None):
        self.repos = repos
        self.artifacts = artifacts
        self.secret_values = tuple(secret_values)
        self.delivery = delivery

    def _admission_permitted(self, sub, decision):
        if self.delivery:
            return self.delivery.admission_permitted(sub, decision)
        return active(sub, utcnow())

    async def _task_permitted(self, task, subscriptions):
        if self.delivery:
            return await self.delivery.task_permitted(task)
        sub = subscriptions.get(task.subscription_id)
        return not task.subscription_id or (sub is not None and active(sub, utcnow()))

    def _event_permitted(self, event, visible_tasks, subscriptions):
        if event.task_id:
            return event.task_id in visible_tasks
        if event.payload.get("task_id") and event.payload["task_id"] not in visible_tasks:
            return False
        subscription_id = event.payload.get("subscription_id")
        if subscription_id and (subscription_id not in subscriptions
                                or not active(subscriptions[subscription_id], utcnow())):
            return False
        if self.delivery and event.payload.get("kind") == "source_changed":
            paths = (event.payload.get("path"), event.payload.get("version_path"))
            return paths_allowed(self.delivery.policy, event.scope_id, filter(None, paths))
        return True

    async def _events(self, scope_id):
        events, cursor = [], 0
        while page := await self.repos.events.list(scope_id, after_seq=cursor, limit=200):
            events.extend(page)
            cursor = page[-1].seq
        return events

    async def _memory(self, scope_id, refs, artifacts):
        visible = []
        for ref in sorted(set(refs)):
            if not ref.startswith("memory:"):
                visible.append({"ref": ref})
                continue
            memory_id, _, version = ref.removeprefix("memory:").partition("@")
            row = {"ref": ref, "version": int(version) if version.isdecimal() else None}
            try:
                record = await self.repos.memories.get(scope_id, memory_id)
            except NotFound:
                visible.append({**row, "record_available": False})
                continue
            if self.delivery and not await self.delivery.memory_permitted(record):
                continue
            if row["version"] == record.version:
                row |= {"kind": record.kind.value, "content": await artifacts.get(record.content_ref)}
            else:
                row["record_available"] = False
            visible.append(row)
        return visible

    async def _task(self, task, events, trigger, admission, items, artifacts):
        actions, connected_sources = [], {}
        for action in await self.repos.actions.list_for_task(task.id):
            args = await artifacts.get(action.args_ref)
            result = await artifacts.get(action.result_ref)
            actions.append(action.model_dump(mode="json") | {"args": args, "result": result})
            if action.tool == "data.connect" and action.status == "succeeded" and (result or {}).get("content") and (args or {}).get("content"):
                data = result["content"]["data"]
                connected_sources[args["content"]["path"]] = {
                    "sha256": data["sha256"], "size_bytes": data["size_bytes"],
                }
        verifications = []
        for result in await self.repos.verifications.list_for_task(task.id):
            for check in result.checks:
                for ref in check.evidence_refs:
                    if ref.startswith(("art_", "query:art_")):
                        await artifacts.get(ref)
            verifications.append(result.model_dump(mode="json"))
        contexts, calls, memory_refs, receipts = [], [], [], []
        for event in events:
            payload = event.payload
            if event.type == EventType.CONTEXT_BUILT:
                contexts.append(payload)
            elif event.type == EventType.MODEL_CALL:
                model_input = await artifacts.get(payload["input_ref"])
                model_output = await artifacts.get(payload["output_ref"])
                if "content" in model_input:
                    memory_refs.extend(model_input["content"]["context"]["memory_refs"])
                calls.append(payload | {"input": model_input, "output": model_output})
            elif event.source == "delivery.feishu":
                receipt = payload.get("receipt_ref")
                receipts.append(payload | {
                    "event_id": event.id, "recipient": payload.get("receive_id"),
                    "receipt_ref": f"sha256:{_digest(receipt)}" if receipt else None,
                    "delivered_at": event.occurred_at.isoformat() if receipt else None,
                })
        task_artifacts = await self.repos.artifacts.list_for_task(task.scope_id, task.id)
        for reference in task_artifacts:
            await artifacts.get(reference.id)
        for attempt_id in dict.fromkeys(event.attempt_id for event in events if event.attempt_id):
            attempt = await self.repos.tasks.get_attempt(task.scope_id, attempt_id)
            snapshot = await artifacts.get(attempt.context_ref)
            if snapshot and "content" in snapshot:
                memory_refs.extend(snapshot["content"]["context"]["memory_refs"])
        result = await artifacts.get(task.result_ref)
        watch_result = task.capability_ref in {"analysis_watch@1", "personal_watch@1"}
        proposed = result.get("content") if result and watch_result and verifications else None
        verdict_passed = any(v["status"] == "passed" and v["result_ref"] == task.result_ref for v in verifications)
        feedback = admission.feedback() if admission else {}
        feedback["backfilled_at"] = admission.backfilled_at.isoformat() if admission and admission.backfilled_at else None
        feedback["feedback_status"] = "recorded" if feedback.get("backfill_label") is not None else "unknown"
        safe_events = [e.model_dump(mode="json") for e in events if e.source != "delivery.feishu"]
        return {
            "task": task.model_dump(mode="json"),
            "input": {"trigger": trigger.model_dump(mode="json") if trigger else None, "goal": task.goal,
                      "conversation_id": task.conversation_id, "input_refs": task.input_refs},
            "context": {"calls": contexts, "visible_memory": await self._memory(task.scope_id, memory_refs, artifacts)},
            "model_decision": {"calls": calls, "verified_proposal": proposed if verdict_passed else None},
            "policy_effects": {
                "admission": admission.model_dump(mode="json") if admission else None,
                "inbox": [{"id": i.id, "mode": i.mode, "status": i.status, "suppressed_by": i.suppressed_by,
                           "notice_reserved": i.notice_reserved} for i in items],
            },
            "source_versions": _source_versions(admission.input_snapshot) if admission else connected_sources,
            "tools": actions, "verifications": verifications, "events": safe_events,
            "delivery": {"inbox": [i.model_dump(mode="json") for i in items], "receipts": receipts},
            "feedback": feedback, "artifact_refs": [ref.id for ref in task_artifacts],
        }

    async def export_scope(self, scope_id: str, out: Path, metadata: TraceMetadata) -> dict[str, int]:
        events = await self._events(scope_id)
        subscriptions = {sub.id: sub for sub in await self.repos.subscriptions.list_for_scope(scope_id)}
        admission, unassigned_admissions = {}, []
        for subscription in subscriptions.values():
            for decision in await self.repos.subscriptions.decisions(scope_id, subscription.id):
                if not self._admission_permitted(subscription, decision):
                    continue
                if decision.task_id:
                    admission[decision.task_id] = decision
                else:
                    unassigned_admissions.append(decision.model_dump(mode="json"))
        items = defaultdict(list)
        for item in await self.repos.delivery.list(scope_id):
            items[item.task_id].append(item)
        candidates = dict.fromkeys([*(event.task_id for event in events if event.task_id), *admission, *items])
        tasks = {}
        for task_id in candidates:
            task = await self.repos.tasks.get(scope_id, task_id)
            if await self._task_permitted(task, subscriptions):
                tasks[task_id] = task
        events = [event for event in events if self._event_permitted(event, tasks, subscriptions)]
        indexed_events = {event.id: event for event in events}
        by_task = defaultdict(list)
        for event in events:
            if event.task_id:
                by_task[event.task_id].append(event)
        artifacts = _Artifacts(self.artifacts, scope_id, self.repos, tasks)
        usage = Usage()
        traces = []
        for task in tasks.values():
            usage += task.usage
            traces.append(await self._task(task, by_task[task.id], indexed_events.get(task.trigger_ref),
                                           admission.get(task.id), items[task.id], artifacts))
        for event in events:
            if event.payload_ref:
                await artifacts.get(event.payload_ref)
        raw_receipts = [event.payload["receipt_ref"] for event in events
                        if event.source == "delivery.feishu" and event.payload.get("receipt_ref")]
        redactor = TraceRedactor([*self.secret_values, *raw_receipts])
        data = redactor.walk({
            "scope_id": scope_id, "user_kind": metadata.user_kind, "model_kind": metadata.model_kind,
            "model_info": {"provider": metadata.provider, "model": metadata.model},
            "usage": {**usage.model_dump(), "total_tokens": usage.total_tokens, "cost_usd": metadata.cost_usd},
            "exported_at": utcnow().isoformat(), "tasks": traces,
            "policy_effects": {"admissions_without_task": unassigned_admissions},
            "scope_events": [e.model_dump(mode="json") for e in events if not e.task_id and e.source != "delivery.feishu"],
            "artifacts": artifacts.records,
        })
        filename = _scope_filename(scope_id)
        index_entry = redactor.walk({
            "scope_id": scope_id, "task_ids": list(tasks), "artifact_refs": list(artifacts.records),
            "event_ids": list(indexed_events), "files": [filename],
        })
        counts = artifacts.counts | {"redactions": redactor.count}
        out.mkdir(parents=True, exist_ok=True)
        index = _read_index(out)
        _write_json(out / filename, data | {"summary": counts})
        index[_digest(scope_id)] = index_entry
        _write_json(out / "deletion_index.json", index)
        return counts

    @staticmethod
    def delete_scope(scope_id: str, out: Path) -> bool:
        index = _read_index(out)
        entry = index.pop(_digest(scope_id), None)
        if entry is None:
            return False
        (out / _scope_filename(scope_id)).unlink(missing_ok=True)
        _write_json(out / "deletion_index.json", index)
        return True


def _scope_filename(scope_id: str) -> str:
    return f"scope-{_digest(scope_id)}.json"


def _read_index(out: Path) -> dict:
    try:
        return json.loads((out / "deletion_index.json").read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}


def _write_json(path: Path, data: dict) -> None:
    with NamedTemporaryFile(dir=path.parent, mode="w", encoding="utf-8", delete=False) as stream:
        tmp = Path(stream.name)
        try:
            json.dump(data, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
            stream.close()
            tmp.replace(path)
        finally:
            tmp.unlink(missing_ok=True)
