"""Stage immutable files, then publish their registration as a durable event."""
import asyncio
import hashlib
import os
import re
import stat
from pathlib import Path
from tempfile import NamedTemporaryFile

from ..contracts import Actor, AgentRole, Event, EventType, IdempotencyConflict, NotFound, RunLane, TriggerType, utcnow
from ..tools.connectors.data import MAX_SOURCE_BYTES, _SUFFIXES, file_digest
from .analysis_types import SourceChangedEvent, VERSION_SOURCE
from ..capabilities.analysis import is_dialogue_analysis


class DatasetVersions:
    def __init__(self, root, subscriptions, policy, *, clock=utcnow):
        self.root = root.resolve()
        self.subscriptions = subscriptions
        self.policy = policy
        self.clock = clock
        self.transform_status = None

    def scope_root(self, scope_id):
        return self.root / hashlib.sha256(scope_id.encode()).hexdigest()[:24]

    def private_parts(self, path):
        """Return the scope, actor and upload identity under either private layout."""
        try:
            parts = Path(path).resolve().relative_to(self.root).parts
        except ValueError:
            return ()
        if len(parts) >= 2 and parts[1] == "private-uploads":
            return (parts[0], *parts[2:])
        if parts and parts[0] == "private-uploads":
            # Versions from the first local v4 candidate stay private.
            return parts[1:] or ("",)
        return ()

    def _authorize(self, scope_id, path, *, foreground=False):
        roles = (AgentRole.MAIN,) if foreground and self.private_parts(path) else (AgentRole.MAIN, AgentRole.PROACTIVE)
        if not all(self.policy.check_path(path, scope_id=scope_id, role=role).allowed
                   for role in roles):
            raise PermissionError("dataset is outside the Main or Proactive grant")

    def allowed(self, scope_id, path, role):
        return self.policy.check_path(path, scope_id=scope_id, role=role).allowed

    async def derived_allowed(self, scope_id, event, role, *, visited=frozenset()):
        from ..tasks.proactive_controller import active, resources_allowed

        logical = event.subject_ref
        if not self.allowed(scope_id, Path(logical), role) or logical in visited:
            return False
        lineage = event.payload.get("lineage")
        if not lineage:
            return True
        if lineage.get("chain_id"):
            try:
                sub = await self.subscriptions.get(scope_id, lineage["chain_id"])
            except NotFound:
                return False
            if not active(sub, self.clock()) or not resources_allowed(sub, self.policy):
                return False
        # A chain can be registered after the first (foreground) version.
        from .transform_types import RERUN_CAPABILITY, chain_identity
        try:
            owner = await self.subscriptions.get(scope_id, chain_identity(scope_id, logical))
        except NotFound:
            owner = None
        if owner and owner.capability_ref == RERUN_CAPABILITY and not active(owner, self.clock()):
            return False
        for source, pin in lineage["input_versions"].items():
            physical = Path(pin["path"])
            if not self.allowed(scope_id, physical, role) or not self.allowed(scope_id, Path(source), role):
                return False
            upstream = await self.subscriptions.version_registration(scope_id, str(physical))
            if upstream is None or upstream.subject_ref != source:
                return False
            if not await self.derived_allowed(scope_id, upstream, role, visited=visited | {logical}):
                return False
        return True

    async def resolve_read(self, scope_id, value, role, *, foreground_actor=None):
        path = Path(value).expanduser().resolve()
        if not self.allowed(scope_id, path, role):
            raise PermissionError("dataset is outside the caller's grant")
        if self.private_parts(path):
            event = (await self.subscriptions.current_versions(scope_id, [str(path)])).get(str(path))
            if event is not None:
                physical = Path(event.payload["version_path"])
                if not self.allowed(scope_id, physical, role) or not await self.derived_allowed(scope_id, event, role):
                    raise PermissionError("private dataset is unavailable")
                context = {"foreground_actor": foreground_actor} if role == AgentRole.MAIN and foreground_actor else {}
                if (event.payload.get("lineage") and self.transform_status
                        and await self.transform_status(scope_id, [str(path)], **context)):
                    raise PermissionError("derived dataset is unavailable")
                return physical
        if path.is_relative_to(self.root):
            version = await self.subscriptions.version_registration(scope_id, str(path))
            if version is None or not await self.derived_allowed(scope_id, version, role):
                raise PermissionError("dataset version is unavailable")
            return path
        versions = await self.subscriptions.current_versions(scope_id, [str(path)])
        version = versions.get(str(path))
        if not version or not version.payload.get("lineage"):
            return path
        if (not await self.derived_allowed(scope_id, version, role)
                or (self.transform_status and await self.transform_status(scope_id, [str(path)]))):
            raise PermissionError("derived dataset is unavailable")
        physical = Path(version.payload["version_path"])
        if not self.allowed(scope_id, physical, role):
            raise PermissionError("dataset version is unavailable")
        return physical

    async def resolve_task_read(self, task, value):
        actor = None
        if (task.agent_role is AgentRole.MAIN and task.run_lane is RunLane.FOREGROUND
                and task.subscription_id is None and task.request_key.startswith(("dialogue:", "project-preview:"))):
            actor = Actor(scope_id=task.scope_id, actor_id=task.actor_id)
        path = await self.resolve_read(task.scope_id, value, task.agent_role, foreground_actor=actor)
        if (task.capability_ref == "data_card@1" and task.subscription_id
                and task.subject_ref == str(path) == str(value) and not path.is_relative_to(self.root)):
            from .data_cards import card_binding, versioned_card_event

            sub = await self.subscriptions.get(task.scope_id, task.subscription_id)
            if card_binding(sub):
                event = await self.subscriptions.event(task.scope_id, task.trigger_ref)
                if (sub.owner_id != task.actor_id or sub.status != "active" or sub.subject_ref != task.subject_ref
                        or sub.resources != [task.subject_ref] or not versioned_card_event(event)
                        or event.subject_ref != task.subject_ref or event.payload.get("lineage")):
                    raise PermissionError("invalid project overview binding")
                return await self._directory_snapshot(task.scope_id, path, event)
        if (actor and is_dialogue_analysis(task)
                and task.trigger_type is TriggerType.USER and task.conversation_id and task.input_refs
                and not Path(value).is_relative_to(self.root)):
            return await self._selected_directory_version(task, value, path)
        return path

    async def expected_version_digest(self, task, physical: Path) -> str | None:
        if task.capability_ref == "data_card@1":
            from .data_cards import versioned_card_event

            event = await self.subscriptions.event(task.scope_id, task.trigger_ref)
            if not versioned_card_event(event):
                return None
            if event.subject_ref != task.subject_ref:
                raise PermissionError("overview source changed")
        else:
            refs = task.input_refs
            events = [ref for file, ref in zip(refs[::2], refs[1::2]) if file == f"file:{physical}"]
            if len(refs) % 2 or len(events) != 1 or not events[0].startswith("dataset-version:"):
                raise PermissionError("file is not bound to one selected version")
            event = await self.subscriptions.event(task.scope_id, events[0].removeprefix("dataset-version:"))
        sha = event.payload.get("sha256")
        if (event.source != VERSION_SOURCE or event.type is not EventType.EXTERNAL
                or event.payload.get("version_path") != str(physical)
                or not isinstance(sha, str) or not re.fullmatch(r"[a-f0-9]{64}", sha)):
            raise PermissionError("invalid selected version")
        return sha

    async def _selected_directory_version(self, task, value, path):
        # Resolve by the accepted event, never by basename, file contents or the latest revision alone.
        refs = task.input_refs
        scope = task.scope_id
        selected = None
        if len(refs) % 2:
            raise PermissionError("unpaired dataset version")
        for file, ref in zip(refs[::2], refs[1::2]):
            if not ref.startswith("dataset-version:"):
                raise PermissionError("invalid dataset version reference")
            try:
                event = await self.subscriptions.event(scope, ref.removeprefix("dataset-version:"))
            except NotFound as exc:
                raise PermissionError("selected dataset version is unavailable") from exc
            if (event.source != VERSION_SOURCE or event.type is not EventType.EXTERNAL
                    or file != f"file:{event.payload.get('version_path')}"):
                raise PermissionError("dataset version does not match its file")
            if event.payload.get("lineage") or event.subject_ref not in (str(value), str(path)):
                continue
            if selected or str(value) != str(path):
                raise PermissionError("ambiguous dataset alias")
            selected = event
        if selected is None:
            return path
        return await self._directory_snapshot(scope, path, selected)

    async def _directory_snapshot(self, scope, path, selected):
        payload = selected.payload
        sha = payload.get("sha256")
        if (payload.get("path") != str(path) or path.suffix.lower() not in _SUFFIXES
                or not isinstance(sha, str) or not re.fullmatch(r"[a-f0-9]{64}", sha)):
            raise PermissionError("invalid directory version")
        self._authorize(scope, path)
        physical = self._destination(scope, path, sha)
        if payload.get("version_path") != str(physical):
            raise PermissionError("selected file does not match its registration")

        def same_event_except_processed_at(other):
            return other is not None and other.model_copy(update={"processed_at": selected.processed_at}) == selected

        async def verify_registration():
            registered = await self.subscriptions.version_registration(scope, str(physical))
            current = await self.subscriptions.current_versions(scope, [str(path)])
            if not same_event_except_processed_at(registered) or not same_event_except_processed_at(current.get(str(path))):
                raise PermissionError("selected dataset version is no longer current")

        self._authorize(scope, physical)
        await verify_registration()
        try:
            before = physical.lstat()
            if (not stat.S_ISREG(before.st_mode) or before.st_size != payload.get("size_bytes")
                    or before.st_size > MAX_SOURCE_BYTES or await asyncio.to_thread(file_digest, physical) != sha):
                raise PermissionError("selected dataset bytes changed")
            # Hashing yields to other tasks. Recheck the binding and both grants
            # before accepting the bytes, including a replacement of equal size.
            await verify_registration()
            self._authorize(scope, path)
            self._authorize(scope, physical)
            after = physical.lstat()
            if (not os.path.samestat(before, after) or before.st_size != after.st_size
                    or before.st_mtime_ns != after.st_mtime_ns or before.st_ctime_ns != after.st_ctime_ns
                    or path.resolve() != path or physical.resolve() != physical):
                raise PermissionError("selected dataset changed while reading")
        except PermissionError:
            raise
        except OSError as exc:
            raise PermissionError("selected dataset version is unavailable") from exc
        return physical

    async def derived_list(self, scope_id, role):
        rows = []
        for logical, event in (await self.subscriptions.current_versions(scope_id, None)).items():
            if not event.payload.get("lineage") or self.private_parts(logical):
                continue
            try:
                await self.resolve_read(scope_id, logical, role)
            except PermissionError:
                continue
            rows.append((Path(logical), event.payload["size_bytes"], event.received_at.strftime("%Y-%m-%d %H:%M")))
        return rows

    def output_path(self, scope_id, logical, sha, *, foreground=False):
        if not re.fullmatch(r"[a-f0-9]{64}", sha) or Path(logical).suffix.lower() != ".parquet":
            raise ValueError("invalid derived Parquet identity")
        source = Path(logical)
        if self.private_parts(source):
            target = source.parent / "derived" / hashlib.sha256(str(source).encode()).hexdigest() / f"de-{sha}.parquet"
            if target.resolve() != target:
                raise PermissionError("derived storage must not resolve through a symlink")
            self._authorize(scope_id, target, foreground=foreground)
            return target
        return self._destination(scope_id, source, f"de-{sha}")

    async def prepare_output(self, scope_id, logical, sha, expected_size, chunks, *, foreground=False):
        final = self.output_path(scope_id, logical, sha, foreground=foreground)
        final.parent.mkdir(parents=True, exist_ok=True)
        if not 0 < expected_size <= MAX_SOURCE_BYTES:
            raise ValueError("invalid derived Parquet size")
        digest, size = hashlib.sha256(), 0
        with NamedTemporaryFile(dir=final.parent, prefix=".de-transfer-", delete=False) as file:
            path = Path(file.name)
            try:
                async for chunk in chunks:
                    size += len(chunk)
                    if size > expected_size:
                        raise ValueError("derived Parquet transfer exceeded its stated size")
                    digest.update(chunk)
                    file.write(chunk)
                if size != expected_size or digest.hexdigest() != sha:
                    raise ValueError("derived Parquet transfer differs from its receipt")
                _finish_file(file, final)
            finally:
                file.close()
                path.unlink(missing_ok=True)
        return final

    async def collect_prepared(self, path_in_use, before):
        """Reap aged API-owned preparations whose active attempt and publication are gone."""
        if not self.root.is_dir():
            return []
        removed = []
        for dataset_dir in self._prepared_dirs():
            for path in dataset_dir.iterdir():
                candidate = (path.name.startswith(".de-transfer-")
                             or re.fullmatch(r"de-[a-f0-9]{64}\.parquet", path.name))
                if not candidate:
                    continue
                info = path.lstat()
                if not stat.S_ISREG(info.st_mode) or info.st_mtime > before:
                    continue
                if not await path_in_use(str(path)):
                    path.unlink(missing_ok=True)
                    removed.append(path)
        return removed

    def _prepared_dirs(self):
        for scope_dir in self.root.iterdir():
            if not _own_directory(scope_dir):
                continue
            for dataset_dir in scope_dir.iterdir():
                if _own_directory(dataset_dir):
                    yield dataset_dir
            for folder in (scope_dir / "private-uploads").glob("*/att_*/derived/*"):
                if self._private_preparation(folder):
                    yield folder
        for folder in (self.root / "private-uploads").glob("*/*/att_*/derived/*"):
            if self._private_preparation(folder):
                yield folder

    def _private_preparation(self, folder):
        parts = self.private_parts(folder)
        return (len(parts) == 5 and folder.resolve() == folder and folder.is_dir()
                and re.fullmatch(r"(?:[a-f0-9]{24}|[a-f0-9]{64})", parts[0])
                and all(re.fullmatch(r"[a-f0-9]{64}", parts[i]) for i in (1, 4))
                and re.fullmatch(r"att_[a-f0-9]{64}", parts[2]))

    def source(self, scope_id, source_path):
        path = Path(source_path).expanduser().resolve()
        self._authorize(scope_id, path)
        if path.is_relative_to(self.root) or path.suffix.lower() not in _SUFFIXES or not path.is_file():
            raise ValueError("source_path must name a preconfigured dataset with a supported file type")
        return path

    def _destination(self, scope_id, source, name):
        identity = hashlib.sha256(str(source).encode()).hexdigest()[:24]
        folder = self.scope_root(scope_id) / identity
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
        if source.name.startswith("derived_") and source.suffix.lower() == ".parquet":
            current = await self.subscriptions.current_versions(scope_id, [str(source)])
            if current and current[str(source)].payload.get("lineage"):
                raise ValueError("derived datasets can only be published by a verified transformation")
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

    async def _register(self, scope_id, source, final, sha, size, key, *, initial=False, foreground=False):
        # The event row is the version registry. Its existing sequence is the
        # revision and its unique external key makes a retry idempotent.
        identity = f"{source}\0{initial}\0{key}"
        event = self.version_event(scope_id, source, final, sha, size, hashlib.sha256(identity.encode()).hexdigest(),
                                   initial=initial, foreground=foreground)
        stored = await self.subscriptions.register_version(event)
        if not initial and stored.payload != event.payload:
            raise IdempotencyConflict("Idempotency-Key already registered different dataset bytes")
        return stored

    def version_event(self, scope_id, source, final, sha, size, source_event_id, *,
                      initial=False, foreground=False, parser_fingerprint=None):
        now = self.clock()
        payload = SourceChangedEvent(path=str(source), version_path=str(final), sha256=sha,
                                     size_bytes=size, initial=initial, foreground_upload=True if foreground else None,
                                     parser_fingerprint=parser_fingerprint)
        return Event(
            scope_id=scope_id, type=EventType.EXTERNAL, source=VERSION_SOURCE, subject_ref=str(source),
            source_event_id=source_event_id, payload=payload.model_dump(),
            occurred_at=now, received_at=now,
        )


def _own_directory(path):
    return (bool(re.fullmatch(r"[a-f0-9]{24}", path.name))
            and stat.S_ISDIR(path.lstat().st_mode))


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
