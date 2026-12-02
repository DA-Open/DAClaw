"""Stage immutable files, then publish their registration as a durable event."""
import asyncio
import hashlib
import os
from pathlib import Path
from tempfile import NamedTemporaryFile

from ..contracts import AgentRole, Event, EventType, IdempotencyConflict, utcnow
from ..tools.connectors.data import MAX_SOURCE_BYTES, _SUFFIXES
from .analysis_types import SourceChangedEvent, VERSION_SOURCE


class DatasetVersions:
    def __init__(self, root, subscriptions, policy, *, clock=utcnow):
        self.root = root.resolve()
        self.subscriptions = subscriptions
        self.policy = policy
        self.clock = clock

    def _authorize(self, scope_id, path):
        if not all(self.policy.check_path(path, scope_id=scope_id, role=role).allowed
                   for role in (AgentRole.MAIN, AgentRole.PROACTIVE)):
            raise PermissionError("dataset is outside the Main or Proactive grant")

    def source(self, scope_id, source_path):
        path = Path(source_path).expanduser().resolve()
        self._authorize(scope_id, path)
        if path.is_relative_to(self.root) or path.suffix.lower() not in _SUFFIXES or not path.is_file():
            raise ValueError("source_path must name a preconfigured CSV, TSV, Parquet or DuckDB dataset")
        return path

    def _destination(self, scope_id, source, name):
        scope = hashlib.sha256(scope_id.encode()).hexdigest()[:24]
        identity = hashlib.sha256(str(source).encode()).hexdigest()[:24]
        folder = self.root / scope / identity
        path = folder / f"{name}{source.suffix.lower()}"
        if path.resolve() != path:
            raise PermissionError("version storage must not resolve through a symlink")
        self._authorize(scope_id, path)
        return path

    async def seed(self, scope_id, sources):
        current = await self.subscriptions.current_versions(scope_id, [s.path for s in sources])
        for source in sources:
            if source.path in current:
                self._authorize(scope_id, Path(current[source.path].payload["version_path"]))
                continue
            path = self.source(scope_id, source.path)
            final = self._destination(scope_id, path, source.sha256)
            size = await asyncio.to_thread(self._seed_file, path, final, source.sha256)
            await self._register(scope_id, path, final, source.sha256, size, "initial", initial=True)

    @staticmethod
    def _seed_file(source, final, expected):
        final.parent.mkdir(parents=True, exist_ok=True)
        with source.open("rb") as source_file, NamedTemporaryFile(dir=final.parent, delete=False) as file:
            path = Path(file.name)
            digest, size = hashlib.sha256(), 0
            try:
                for chunk in iter(lambda: source_file.read(1024 * 1024), b""):
                    size += len(chunk)
                    if size > MAX_SOURCE_BYTES:
                        raise ValueError("baseline source exceeds the dataset size limit")
                    digest.update(chunk)
                    file.write(chunk)
                if digest.hexdigest() != expected:
                    raise ValueError("baseline source changed before its initial version could be saved")
                _finish_file(file, final)
            finally:
                file.close()
                path.unlink(missing_ok=True)
        return size

    async def upload(self, scope_id, source_path, request_key, chunks):
        source = self.source(scope_id, source_path)
        folder = self._destination(scope_id, source, "staging").parent
        folder.mkdir(parents=True, exist_ok=True)
        digest, size = hashlib.sha256(), 0
        with NamedTemporaryFile(dir=folder, delete=False) as file:
            path = Path(file.name)
            try:
                async for chunk in chunks:
                    size += len(chunk)
                    if size > MAX_SOURCE_BYTES:
                        raise ValueError("dataset exceeds the 500 MiB limit")
                    digest.update(chunk)
                    file.write(chunk)
                if size == 0:
                    raise ValueError("dataset body is empty")
                sha = digest.hexdigest()
                final = self._destination(scope_id, source, sha)
                _finish_file(file, final)
            finally:
                file.close()
                path.unlink(missing_ok=True)
        return await self._register(scope_id, source, final, sha, size, request_key)

    async def _register(self, scope_id, source, final, sha, size, key, *, initial=False):
        # The event row is the version registry. Its existing sequence is the
        # revision and its unique external key makes a retry idempotent.
        now = self.clock()
        identity = f"{source}\0{initial}\0{key}"
        payload = SourceChangedEvent(path=str(source), version_path=str(final), sha256=sha,
                                     size_bytes=size, initial=initial)
        stored = await self.subscriptions.register_version(Event(
            scope_id=scope_id, type=EventType.EXTERNAL, source=VERSION_SOURCE, subject_ref=str(source),
            source_event_id=hashlib.sha256(identity.encode()).hexdigest(), payload=payload.model_dump(),
            occurred_at=now, received_at=now,
        ))
        if not initial and stored.payload != payload.model_dump():
            raise IdempotencyConflict("Idempotency-Key already registered different dataset bytes")
        return stored


def _finish_file(file, final):
    file.flush()
    os.fsync(file.fileno())
    file.close()
    try:
        os.link(file.name, final)
    except FileExistsError:
        return
    if os.name == "posix":
        final.chmod(0o444)
        fd = os.open(final.parent, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
