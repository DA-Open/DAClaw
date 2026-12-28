"""Optional, single-writer Dara backend for MemPABench dialogue memory.

In a separate Python process put the unpacked pinned upstream package and this
repository root on sys.path. The former owns 'memory' and 'harness'. Import
Dara through 'src.harness' to keep the two implementations separate.

Use DaraMemoryAdapter(workspace / persona / "dara_memory", create=True) for
a new directory. Call setup_scope before use. Copy the whole directory while
idle, then restore the copy with branch=True for a read-only probe. The caller
chooses the history cutoff and enforces the prompt token budget. No default
registry, scoring protocol or checkpoint orchestration is changed here.
"""
import hashlib
import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from tempfile import NamedTemporaryFile
from time import monotonic

from src.harness.contracts import Artifact, MemoryKind, MemoryRecord, MemoryStatus
from src.harness.personal.memory import MemoryService
from src.harness.results.artifacts import FileArtifactStore
from src.harness.storage.memory import InMemoryRepositories
from memory.adapter import PromptHistoryEvictionPolicy
from memory.results import (BackendHealth, ConsistencyModel, HealthStatus, ModeReceipt,
                            ResetReceipt, RetrieveResult, Trace, WriteReceipt, WriteStatus)
from memory.scope import AdapterMode


def _json(data):
    return json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _digest(data):
    return hashlib.sha256(_json(data).encode()).hexdigest()


class DaraMemoryAdapter:
    """Persist Dara's record and artifact rows together. Immutable content files move with them."""
    backend_name = "dara_memory"
    prompt_history_eviction_policy = PromptHistoryEvictionPolicy.after_adapter_commit

    def __init__(self, memory_dir, *, create=False, branch=False):
        self.root = Path(memory_dir).absolute()
        if self.root.resolve() != self.root or self.root.name != self.backend_name:
            raise ValueError("expected a private, non-symlinked Dara memory directory")
        if branch and create:
            raise ValueError("a probe must restore existing memory")
        self.index = self.root / "records.json"
        self.branch, self.create = branch, create
        self.mode = AdapterMode(read_only=branch)
        self.scope = None

    def _check(self, source):
        if (not self.scope or getattr(source, "backend_namespace", None)
                or (source.run_id, source.persona_id, source.agent_id or "nanobot") != self.identity):
            raise ValueError("memory scope mismatch")

    async def setup_scope(self, scope):
        if self.scope:
            self._check(scope)
            return
        if not scope.run_id or scope.persona_id != self.root.parent.name or scope.backend_namespace:
            raise ValueError("unexpected local memory scope")
        self.identity = (scope.run_id, scope.persona_id, scope.agent_id or "nanobot")
        self.key = _digest(self.identity)
        if self.create:
            self.root.mkdir(mode=0o700, parents=True, exist_ok=False)
            (self.root / "files").mkdir()
            self._save({})
        self._load()
        self.scope = scope

    async def set_mode(self, mode):
        if self.branch and not mode.read_only:
            raise PermissionError("a probe cannot become writable")
        previous, self.mode = self.mode, mode
        return ModeReceipt(mode=mode, previous_mode=previous)

    def _load(self):
        files = self.root / "files"
        if not files.is_dir() or files.resolve() != files or self.index.resolve() != self.index:
            raise ValueError("missing or relocated memory state")
        data = json.loads(self.index.read_bytes())
        if data["scope"] != self.key or data["sha256"] != _digest([self.key, data["events"]]):
            raise ValueError("different scope or damaged memory index")
        return data["events"]

    def _save(self, events):
        payload = {"scope": self.key, "events": events, "sha256": _digest([self.key, events])}
        with NamedTemporaryFile(dir=self.root, delete=False) as stream:
            stream.write(_json(payload).encode())
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(stream.name, self.index)

    async def _open(self, events, stamp, *, verify=False):
        # A rollback replaces the workspace under an existing instance. Never rely on cached rows.
        repos = InMemoryRepositories()
        files = FileArtifactStore(self.root / "files", repos.artifacts)
        service = MemoryService(repos.memories, files, lambda: stamp)
        for event in events.values():
            for row, meta in event["rows"]:
                record = MemoryRecord.model_validate(row)
                digest = meta["content_hash"].removeprefix("sha256:")
                if (not re.fullmatch("[a-f0-9]{64}", digest) or record.scope_id != self.key
                        or meta["scope_id"] != self.key or record.content_ref != meta["id"]):
                    raise ValueError("invalid memory binding")
                # The original absolute artifact URI must never point a branch back to its writer.
                path = files._path_for(self.key, digest)
                if not path.is_file() or path.resolve() != path:
                    raise ValueError("invalid local artifact")
                await repos.artifacts.add(Artifact(**meta, uri=path.as_uri()))
                await repos.memories.put(record)
                if verify:
                    await service.read(self.key, "nanobot", record.id)
        return repos, service

    def _trace(self, op, ids, start, count=None):
        return Trace(self.backend_name, self.scope, op, ids, (monotonic() - start) * 1000,
                     ConsistencyModel.immediate, retrieved_count=count)

    async def record_event(self, event):
        start = monotonic()
        self._check(event)
        if self.mode.read_only:
            return WriteReceipt(WriteStatus.skipped_read_only, trace=self._trace("record_event", [], start))
        if not event.messages or not event.event_id or event.timestamp.utcoffset() is None:
            raise ValueError("missing event data")
        events = self._load()
        key = _digest(event.event_id)
        signature = _digest([event.session_id, event.turn_id, event.timestamp.isoformat(), event.messages])
        previous = events.get(key)
        if previous and previous["signature"] != signature:
            raise ValueError("conflicting event replay")
        if previous:
            await self._open({key: previous}, event.timestamp, verify=True)
            ids = [row["id"] for row, _ in previous["rows"]]
            return WriteReceipt(WriteStatus.accepted_no_change, ids, trace=self._trace("record_event", ids, start))
        repos, service = await self._open({}, event.timestamp)
        rows, ids = [], []
        for message in event.messages:
            role, text = message["role"], message["content"]
            if set(message) != {"role", "content"} or role not in {"user", "assistant"} or not isinstance(text, str):
                raise ValueError("expected canonical turn-pool messages")
            record = await service.remember(
                self.key, "nanobot", MemoryKind.EPISODE, _json(message), status=MemoryStatus.CANDIDATE,
                summary=(role + " " + " ".join(text.split()))[:270], tags=[role],
                source_ref="mempa:" + key, subject_ref=None, expires_at=None)
            artifact = await repos.artifacts.get(self.key, record.content_ref)
            _, content = await service.read(self.key, "nanobot", record.id)
            if json.loads(content) != message:
                raise ValueError("Dara content mismatch")
            rows.append([record.model_dump(mode="json"), artifact.model_dump(mode="json", exclude={"uri"})])
            ids.append(record.id)
        events[key] = {"signature": signature, "rows": rows}
        self._save(events)
        return WriteReceipt(WriteStatus.committed, ids, trace=self._trace("record_event", ids, start))

    async def retrieve(self, request):
        start = monotonic()
        self._check(request.scope)
        # Only non-expiring episodes are stored. The cut is the selected directory, not wall time.
        now = datetime.max.replace(tzinfo=timezone.utc)
        repos, service = await self._open(self._load(), now)
        limit = request.budget.max_items
        rows = await repos.memories.search(
            self.key, request.query, now=now, kinds=[MemoryKind.EPISODE], limit=20 if limit is None else max(0, limit),
        )
        raw = []
        for record in rows:
            _, text = await service.read(self.key, "nanobot", record.id)
            raw.append({"id": record.id, "message": json.loads(text), "timestamp": record.created_at.isoformat()})
        return RetrieveResult(raw, self._trace("retrieve", [item["id"] for item in raw], start, len(raw)))

    def format_context(self, result):
        self._check(result.trace.scope)
        if (result.trace.backend_name != self.backend_name or result.trace.native_operation != "retrieve"
                or result.trace.native_ids != [row["id"] for row in result.raw]):
            raise ValueError("unbound memory retrieval")
        # A writer and its frozen probe share scope IDs. Recheck against the
        # current index in case a result came from a later turn or a rollback.
        available = {record["id"]: (meta["content_hash"], datetime.fromisoformat(record["created_at"]))
                     for event in self._load().values() for record, meta in event["rows"]}
        lines = []
        for row in result.raw:
            binding = ("sha256:" + _digest(row["message"]), datetime.fromisoformat(row["timestamp"]))
            if available.get(row["id"]) != binding:
                raise ValueError("memory result outside this snapshot")
            lines.append(_json({"timestamp": row["timestamp"], "message": row["message"]}))
        return "\n".join(lines)

    async def reset_scope(self, scope):
        self._check(scope)
        if self.mode.read_only:
            raise PermissionError("read-only Dara memory")
        self._load()
        self._save({})
        return ResetReceipt(scope=scope)

    async def health(self):
        start = monotonic()
        if not self.scope:
            raise ValueError("memory not initialized")
        await self._open(self._load(), datetime.max.replace(tzinfo=timezone.utc), verify=True)
        return BackendHealth(HealthStatus.ok, self.backend_name, (monotonic() - start) * 1000, ConsistencyModel.immediate)
