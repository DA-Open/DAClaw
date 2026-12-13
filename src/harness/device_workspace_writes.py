"""Guarded, opt-in mutations for an authorized local NTFS workspace."""

from __future__ import annotations

from contextlib import ExitStack, closing, contextmanager
from dataclasses import dataclass
from hashlib import sha256
import json
import os
from pathlib import Path
import sqlite3
import stat
from uuid import uuid4

from .device_workspace import (
    MAX_PATH_BYTES, WorkspaceReadError, _tree, _visible_name, workspace_contains_credential,
)

if os.name == "nt":
    from . import _device_workspace_winwrite as _win
    from ._device_workspace_winvolume import open_private_volume

MAX_TEXT_BYTES = 64 * 1024
MAX_FILE_BYTES = 16 * 1024 * 1024
_PRIVATE_PREFIX = "//private/"
_TEXT_ACTIONS = {"create_text", "replace_text"}
_KINDS = _TEXT_ACTIONS | {"mkdir", "move", "recycle", "undo", "recover"}
_RECENT_LIMIT = 20


@dataclass(frozen=True)
class WriteScope:
    root: Path
    root_identity: str
    binding_id: str
    generation: int


@dataclass(frozen=True)
class WriteIntent:
    kind: str
    path: str = ""
    expected_version: str | None = None
    target: str | None = None
    content: bytes | None = None
    previous_id: str | None = None


@dataclass(frozen=True)
class EntryVersion:
    name: str
    kind: str
    version: str
    size: int


@dataclass(frozen=True)
class WriteReceipt:
    idempotency_key: str
    status: str
    path: str | None = None
    target: str | None = None
    version: str | None = None
    reason: str | None = None


@dataclass(frozen=True)
class WriteHistory:
    idempotency_key: str
    status: str
    path: str | None
    recoverable: bool
    previous_generation: bool
    generation: int


class _Stopped(Exception):
    def __init__(self, status, reason):
        self.status, self.reason = status, reason


def _json(value):
    return json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":"))


def _authorize(authorize):
    try:
        allowed = authorize() is True
    except Exception:
        allowed = False
    if not allowed:
        raise _Stopped("rejected", "authorization_required")


def _relative(path):
    if (not isinstance(path, str) or not path or len(path.encode("utf-8")) > MAX_PATH_BYTES
            or not all(_visible_name(part) for part in path.split("/"))):
        raise _Stopped("rejected", "unsafe_path")


def _key(key):
    if not isinstance(key, str) or not 0 < len(key) <= 128 or not all(c.isascii() and c.isprintable() for c in key):
        raise _Stopped("rejected", "invalid_idempotency_key")


def _content(path, data):
    if (not isinstance(data, bytes) or len(data) > MAX_TEXT_BYTES
            or Path(path).suffix.lower() not in {".txt", ".md"}):
        raise _Stopped("rejected", "unsupported_text")
    try:
        decoded = data.decode("utf-8-sig")
    except UnicodeError:
        raise _Stopped("rejected", "unsupported_text") from None
    if "\0" in decoded or workspace_contains_credential(path, decoded, ""):
        raise _Stopped("rejected", "unsupported_text")


def _validate(intent):
    if intent.kind not in _KINDS:
        raise _Stopped("rejected", "unsupported_operation")
    if intent.kind in {"undo", "recover"}:
        _key(intent.previous_id)
        if intent.path or any(x is not None for x in (intent.expected_version, intent.target, intent.content)):
            raise _Stopped("rejected", "invalid_intent")
        return
    _relative(intent.path)
    if intent.previous_id is not None or (intent.kind != "move" and intent.target is not None):
        raise _Stopped("rejected", "invalid_intent")
    if intent.kind == "move":
        _relative(intent.target)
        if intent.target == intent.path:
            raise _Stopped("rejected", "invalid_intent")
    if intent.kind in {"replace_text", "move", "recycle"}:
        if not isinstance(intent.expected_version, str) or len(intent.expected_version) != 64:
            raise _Stopped("rejected", "expected_version_required")
    elif intent.expected_version is not None:
        raise _Stopped("rejected", "invalid_intent")
    if intent.kind in _TEXT_ACTIONS:
        _content(intent.path, intent.content)
    elif intent.content is not None:
        raise _Stopped("rejected", "invalid_intent")


def _fingerprint(intent):
    content = intent.content
    return sha256(_json([intent.kind, intent.path, intent.target, intent.expected_version, intent.previous_id,
                         sha256(content).hexdigest() if content is not None else None]).encode()).hexdigest()


def _scope_key(scope):
    return _json([scope.root_identity, scope.binding_id, scope.generation])


def _scope_range(scope):
    prefix = _json([scope.root_identity, scope.binding_id])[:-1] + ","
    return prefix, prefix + "\U0010ffff"


def _error(exc):
    if os.name == "nt" and isinstance(exc, _win.UnsupportedFileMetadata):
        return "unsupported_file_metadata"
    code = getattr(exc, "winerror", None)
    if code in {32, 33}:
        return "file_in_use"
    if code in {39, 112} or getattr(exc, "errno", None) == 28:
        return "no_space"
    if code in {80, 183}:
        return "target_exists"
    return "unsafe_or_unavailable"


class _Disk:
    def __init__(self, workspace, private, stack):
        self.tree, self.private, self.stack = workspace, private, stack
        self.parents = {(): workspace.handle}

    def locate(self, relative):
        if relative.startswith(_PRIVATE_PREFIX):
            return self.private.handle, self.private.root / relative.removeprefix(_PRIVATE_PREFIX)
        parts = relative.split("/")
        for count in range(1, len(parts)):
            key = tuple(parts[:count])
            if key not in self.parents:
                directory = self.tree.root.joinpath(*key)
                handle = self.stack.enter_context(_win.hold(self.parents[key[:-1]], directory, pin=True))
                _win.check_directory(handle, directory, self.tree.volume)
                self.parents[key] = handle
        return self.parents[tuple(parts[:-1])], self.tree.root.joinpath(*parts)

    def root_is_current(self):
        self.tree.verify_root()
        self.private.verify_root()

    def parent_stamp(self, relative):
        if relative.startswith(_PRIVATE_PREFIX):
            return [_win.stable_file_id(self.private.handle)]
        self.locate(relative)
        parts = relative.split("/")[:-1]
        return [_win.stable_file_id(self.parents[tuple(parts[:count])]) for count in range(len(parts) + 1)]

    def verify_parents(self, parents):
        for relative, expected in parents.items():
            try:
                current = self.parent_stamp(relative)
            except (OSError, WorkspaceReadError):
                raise _Stopped("conflict", "parent_changed") from None
            if current != expected:
                raise _Stopped("conflict", "parent_changed")

    def observe(self, relative, *, mutable=False, folder=False):
        parent, path = self.locate(relative)
        try:
            handle = self.stack.enter_context(_win.hold(parent, path, mutable=mutable))
        except FileNotFoundError:
            return None, None, None
        directory = _win.is_directory(handle)
        if directory and mutable and not folder:
            raise _Stopped("rejected", "directory_move_not_supported")
        if _win.exact_name(handle) != path.name:
            return None, None, None
        if not directory:
            _win.require_single_stream(handle)
        observed, data = _win.snapshot(handle, path, volume=self.tree.volume, directory=directory, limit=MAX_FILE_BYTES)
        return observed, data, handle

    def absent(self, relative):
        parent, path = self.locate(relative)
        try:
            with _win.hold(parent, path, inspect_only=True):
                return False
        except FileNotFoundError:
            return True

    def stage(self, relative, data):
        parent, path = self.locate(relative)
        handle = self.stack.enter_context(_win.stage(parent, path))
        _win.write_stage(handle, data)
        seen, _ = _win.snapshot(handle, path, volume=self.tree.volume, limit=MAX_TEXT_BYTES)
        if seen["digest"] != sha256(data).hexdigest():
            raise WorkspaceReadError("The staged workspace change could not be verified.")
        return seen, handle

    def verify_version(self, relative, handle, expected):
        _, path = self.locate(relative)
        directory = expected["kind"] == "directory"
        if not directory:
            _win.require_single_stream(handle)
        current, _ = _win.snapshot(handle, path, volume=self.tree.volume, limit=MAX_FILE_BYTES, directory=directory)
        if not _same(current, expected):
            raise _Stopped("conflict", "source_changed")


def _sidecar(path):
    return "/".join([*path.split("/")[:-1], ".dara-write-" + uuid4().hex + ".tmp"])


def _backup():
    return _PRIVATE_PREFIX + uuid4().hex + ".saved"


def _same(left, right):
    return left is not None and right is not None and left == right


class WorkspaceWrites:
    def __init__(self, state_dir: Path, *, enabled=False):
        self._state_dir = state_dir.absolute()
        self.enabled = enabled

    def _supported(self, *, write=True):
        if write and not self.enabled:
            raise _Stopped("rejected", "disabled")
        if os.name != "nt":
            raise _Stopped("rejected", "unsupported_platform")

    @contextmanager
    def _workspace(self, scope, *, create=True):
        self._supported(write=create)
        root = scope.root.absolute()
        state = self._state_dir
        if root.is_relative_to(state) or state.is_relative_to(root):
            raise _Stopped("rejected", "private_state_overlaps_project")
        with ExitStack() as stack:
            try:
                workspace = stack.enter_context(_tree(root))
            except WorkspaceReadError:
                if not create and root.drive.casefold() == state.drive.casefold():
                    try:
                        root.lstat()
                    except FileNotFoundError:
                        if not self._journal_exists(state / "workspace-writes.sqlite3"):
                            raise _Stopped("rejected", "operation_missing") from None
                raise
            state_parent = stack.enter_context(_win.private_tree(state.parent))
            if workspace.identity != scope.root_identity:
                raise _Stopped("conflict", "root_changed")
            try:
                _win.require_ntfs(workspace.handle)
            except WorkspaceReadError:
                raise _Stopped("rejected", "unsupported_volume") from None
            if state_parent.volume == workspace.volume:
                if create:
                    state.mkdir(exist_ok=True)
                elif not state.exists():
                    raise _Stopped("rejected", "operation_missing")
                private = stack.enter_context(_win.private_tree(state))
            else:
                try:
                    private = stack.enter_context(open_private_volume(workspace, state, create=create))
                except FileNotFoundError:
                    reason = "private_state_unavailable" if create else "operation_missing"
                    raise _Stopped("rejected", reason) from None
                except (OSError, WorkspaceReadError):
                    raise _Stopped("rejected", "private_state_unavailable") from None
            if private.volume != workspace.volume:
                raise _Stopped("rejected", "private_state_requires_same_volume")
            yield _Disk(workspace, private, stack)

    def prepare(self, scope):
        try:
            with self._workspace(scope):
                return
        except _Stopped as exc:
            raise WorkspaceReadError(exc.reason) from None
        except OSError:
            raise WorkspaceReadError("private_state_unavailable") from None

    @staticmethod
    def _journal_exists(path):
        try:
            info = path.lstat()
        except FileNotFoundError:
            return False
        if not stat.S_ISREG(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400 or info.st_nlink != 1:
            raise WorkspaceReadError("The workspace write journal must be a private file.")
        return True

    def _db(self, disk, *, create=True, read_only=False):
        path = disk.private.root / "workspace-writes.sqlite3"
        exists = self._journal_exists(path)
        if not create and not exists:
            raise _Stopped("rejected", "operation_missing")
        mode = "ro" if read_only else "rw" if exists or not create else "rwc"
        database = sqlite3.connect(path.as_uri() + "?mode=" + mode, uri=True, timeout=0.25, isolation_level=None)
        try:
            if read_only:
                return database
            database.execute("PRAGMA journal_mode=WAL")
            database.execute("PRAGMA synchronous=FULL")
            if create:
                database.execute(
                    "CREATE TABLE IF NOT EXISTS writes (scope TEXT NOT NULL, operation TEXT NOT NULL, "
                    "fingerprint TEXT NOT NULL, plan TEXT, receipt TEXT, PRIMARY KEY (scope, operation))"
                )
            return database
        except BaseException:
            database.close()
            raise

    @staticmethod
    def _lookup(db, scope, key):
        return db.execute("SELECT fingerprint, plan, receipt FROM writes WHERE scope = ? AND operation = ?",
                          (scope, key)).fetchone()

    @staticmethod
    def _record(db, scope, key, receipt):
        db.execute("UPDATE writes SET receipt = ? WHERE scope = ? AND operation = ?",
                   (_json(vars(receipt)), scope, key))

    def inspect(self, scope: WriteScope, path: str):
        try:
            _relative(path)
            with self._workspace(scope) as disk:
                seen, _, _ = disk.observe(path)
                if seen is None:
                    raise _Stopped("conflict", "entry_missing")
                disk.root_is_current()
                return EntryVersion(path.split("/")[-1], seen["kind"], seen["version"], seen["size"])
        except _Stopped as exc:
            raise WorkspaceReadError(exc.reason) from None
        except _win.UnsupportedFileMetadata as exc:
            raise WorkspaceReadError(_error(exc)) from None
        except OSError:
            raise WorkspaceReadError("unsafe_or_unavailable") from None

    def _prior(self, db, scope, key, *, require_pending=False):
        row = self._lookup(db, scope, key)
        if row is None or row[1] is None:
            raise _Stopped("conflict", "no_verified_prior_operation")
        plan = json.loads(row[1])
        if plan["operation"] in {"undo", "recover"}:
            raise _Stopped("conflict", "undo_of_undo_not_supported")
        if row[2] is None and plan["kind"] == "replace_text":
            return plan, False
        if require_pending:
            raise _Stopped("conflict", "recovery_requires_interrupted_replacement")
        if row[2] is None or json.loads(row[2])["status"] != "applied":
            raise _Stopped("conflict", "no_verified_prior_operation")
        return plan, True

    @staticmethod
    def _expect(disk, path, expected, *, folder=False):
        seen, data, handle = disk.observe(path, mutable=True, folder=folder)
        if seen is None or (seen.get("version") != expected if isinstance(expected, str) else not _same(seen, expected)):
            raise _Stopped("conflict", "source_changed")
        return seen, data, handle

    def _undo_intent(self, db, scope, disk, intent):
        prior, applied = self._prior(db, scope, intent.previous_id, require_pending=intent.kind == "recover")
        disk.verify_parents(prior["parents"])
        path = prior["path"]
        result = prior["new"]
        kind = prior["operation"]
        if kind == "replace_text":
            if not applied:
                if not disk.absent(path):
                    raise _Stopped("conflict", "target_exists")
                # The guarded move compares the protected object's held
                # version and the original name must still be unoccupied.
                return WriteIntent("move", prior["backup"], target=path), prior["old"], intent.previous_id
            saved, data, _ = disk.observe(prior["backup"])
            if not _same(saved, prior["old"]) or data is None:
                raise _Stopped("conflict", "protected_copy_changed")
            return WriteIntent("replace_text", path, content=data), result, None
        if kind == "move":
            return WriteIntent("move", prior["target"], target=path), result, None
        if kind == "recycle":
            return WriteIntent("move", prior["target"], target=path), result, None
        if kind == "create_text":
            return WriteIntent("recycle", path), result, None
        if kind == "mkdir":
            return WriteIntent("undo_mkdir", path), result, None
        raise _Stopped("conflict", "no_verified_prior_operation")

    def _prepare(self, db, scope, disk, intent):
        operation = intent.kind
        expected = intent.expected_version
        recovered = None
        if operation in {"undo", "recover"}:
            intent, expected, recovered = self._undo_intent(db, scope, disk, intent)
        path, target = intent.path, intent.target
        kind = intent.kind
        old = new = source = staged = backup = stage = None
        if kind in {"replace_text", "move", "recycle", "undo_mkdir"}:
            old, data, source = self._expect(disk, path, expected, folder=kind == "undo_mkdir")
        if kind == "replace_text":
            _content(path, data)
            _win.require_plain_text_file(source, disk.locate(path)[1])
            backup = _backup()
        if kind == "move":
            if os.path.normcase(path) != os.path.normcase(target) and not disk.absent(target):
                raise _Stopped("conflict", "target_exists")
            new = old
        if kind == "recycle":
            target, new = _backup(), old
        if kind in {"create_text", "mkdir", "replace_text"}:
            target = path
            if kind != "replace_text" and not disk.absent(path):
                raise _Stopped("conflict", "target_exists")
            if kind != "mkdir":
                stage = _sidecar(path)
                new, staged = disk.stage(stage, intent.content)
                if kind == "replace_text":
                    _win.preserve_permissions(source, staged)
        parents = {item: disk.parent_stamp(item) for item in (path, target, backup) if item is not None}
        plan = {"operation": operation, "kind": kind, "path": path, "target": target, "stage": stage,
                "backup": backup, "old": old, "new": new, "parents": parents}
        if recovered is not None:
            plan["recovered"] = recovered
        return plan, source, staged

    @staticmethod
    def _apply(disk, plan, source, staged, authorize):
        disk.root_is_current()
        _authorize(authorize)
        kind = plan["kind"]
        if source is not None:
            disk.verify_version(plan["path"], source, plan["old"])
        if staged is not None:
            disk.verify_version(plan["stage"], staged, plan["new"])
        if kind == "mkdir":
            parent, path = disk.locate(plan["target"])
            with _win.create_directory(parent, path) as handle:
                plan["new"], _ = _win.snapshot(handle, path, volume=disk.tree.volume, directory=True)
            return
        if kind == "undo_mkdir":
            _win.delete_held(source)
            plan["removed"] = True
            return
        if kind == "replace_text":
            _win.rename(source, *disk.locate(plan["backup"]))
            # Restoration of our original may only claim an absent name.
            # Never remove an unrelated file in this publication gap.
            try:
                _authorize(authorize)
                _win.rename(staged, *disk.locate(plan["target"]))
            except (_Stopped, OSError) as exc:
                if disk.absent(plan["path"]):
                    _win.rename(source, *disk.locate(plan["path"]))
                    disk.verify_version(plan["path"], source, plan["old"])
                    if isinstance(exc, _Stopped):
                        raise
                    raise _Stopped("rejected", _error(exc)) from None
                if isinstance(exc, _Stopped):
                    # An unrelated entry acquired the name. Preserve both.
                    raise WorkspaceReadError("The original name is no longer available for restoration.") from None
                raise
            return
        _win.rename(staged if staged is not None else source, *disk.locate(plan["target"]))

    @staticmethod
    def _result(disk, key, plan):
        path, target = plan["path"], plan["target"]
        kind = plan["kind"]
        try:
            disk.verify_parents(plan["parents"])
        except _Stopped:
            return WriteReceipt(key, "unknown", reason="parent_changed")
        if kind == "undo_mkdir":
            if plan.get("removed") and disk.absent(path):
                return WriteReceipt(key, "applied", path)
        else:
            seen, _, _ = disk.observe(target)
            if _same(seen, plan["new"]):
                if plan["backup"] is not None:
                    saved, _, _ = disk.observe(plan["backup"])
                    if not _same(saved, plan["old"]):
                        return WriteReceipt(key, "unknown", reason="protected_copy_unverified")
                if kind in {"move", "recycle"}:
                    previous, _, _ = disk.observe(path)
                    if previous is not None:
                        return WriteReceipt(key, "unknown", reason="source_name_occupied")
                disk.root_is_current()
                public_move = kind == "move" and not path.startswith(_PRIVATE_PREFIX)
                public_path = path if not path.startswith(_PRIVATE_PREFIX) else target
                public_target = target if public_move else None
                return WriteReceipt(key, "applied", public_path, public_target, seen["version"])
        return WriteReceipt(key, "unknown", reason="result_unverified")

    def _read_status(self, db, disk, scope, key, row):
        _, plan, receipt = row
        if receipt is not None:
            return WriteReceipt(**json.loads(receipt))
        if plan is None:
            return WriteReceipt(key, "unknown", reason="preparation_interrupted")
        plan = json.loads(plan)
        result = self._result(disk, key, plan)
        if result.status == "applied":
            db.execute("BEGIN IMMEDIATE")
            try:
                self._record(db, scope, key, result)
                if previous := plan.get("recovered"):
                    settled = WriteReceipt(previous, "unknown", result.path, reason="original_restored")
                    db.execute("UPDATE writes SET receipt = ? WHERE scope = ? AND operation = ? AND receipt IS NULL",
                               (_json(vars(settled)), scope, previous))
                db.commit()
            except BaseException:
                db.rollback()
                raise
        return result

    def execute(self, scope, idempotency_key, intent, *, authorize):
        key = idempotency_key
        try:
            _key(key)
            _validate(intent)
            self._supported(write=intent.kind != "recover")
            _authorize(authorize)
            return self._execute(scope, key, intent, authorize)
        except _Stopped as exc:
            return WriteReceipt(key, exc.status, reason=exc.reason)
        except (OSError, WorkspaceReadError, sqlite3.Error) as exc:
            return WriteReceipt(key, "unknown", reason=_error(exc))

    def _execute(self, scope, key, intent, authorize):
        owner = _scope_key(scope)
        fingerprint = _fingerprint(intent)
        create = intent.kind != "recover"
        with self._workspace(scope, create=create) as disk, closing(self._db(disk, create=create)) as db:
            inserted = db.execute("INSERT OR IGNORE INTO writes (scope, operation, fingerprint) VALUES (?, ?, ?)",
                                  (owner, key, fingerprint)).rowcount
            if not inserted:
                row = self._lookup(db, owner, key)
                if fingerprint != row[0]:
                    raise _Stopped("conflict", "idempotency_mismatch")
                result = self._read_status(db, disk, owner, key, row)
                _authorize(authorize)
                return result
            try:
                plan, source, staged = self._prepare(db, owner, disk, intent)
                disk.root_is_current()
                _authorize(authorize)
            except _Stopped as exc:
                result = WriteReceipt(key, exc.status, reason=exc.reason)
                self._record(db, owner, key, result)
                return result
            except (OSError, WorkspaceReadError) as exc:
                result = WriteReceipt(key, "rejected", reason=_error(exc))
                self._record(db, owner, key, result)
                return result
            db.execute("UPDATE writes SET plan = ? WHERE scope = ? AND operation = ?", (_json(plan), owner, key))
            try:
                self._apply(disk, plan, source, staged, authorize)
            except _Stopped as exc:
                # A completed restoration of our preimage is a known refusal.
                result = WriteReceipt(key, exc.status, reason=exc.reason)
                self._record(db, owner, key, result)
                return result
            except (OSError, WorkspaceReadError):
                # A response or final OS acknowledgement may be missing.
                # Reconcile below without re-executing the native mutation.
                pass
            else:
                if plan["kind"] in {"mkdir", "undo_mkdir"}:
                    db.execute("UPDATE writes SET plan = ? WHERE scope = ? AND operation = ?",
                               (_json(plan), owner, key))
        return self.status(scope, key, authorize=authorize)

    def status(self, scope, idempotency_key, *, authorize, generation=None):
        key = idempotency_key
        try:
            self._supported(write=False)
            _key(key)
            _authorize(authorize)
            with self._workspace(scope, create=False) as disk, closing(self._db(disk, create=False)) as db:
                owner = _scope_key(scope)
                row = self._lookup(db, owner, key) if generation is None or generation == scope.generation else None
                prior = None
                if generation is not None and generation != scope.generation:
                    if not 0 < generation < scope.generation:
                        return WriteReceipt(key, "rejected", reason="operation_missing")
                    historical = _json([scope.root_identity, scope.binding_id, generation])
                    exact = self._lookup(db, historical, key)
                    prior = (exact[2],) if exact is not None else None
                elif row is None and generation is None:
                    lower, upper = _scope_range(scope)
                    prior = db.execute(
                        "SELECT receipt FROM writes WHERE scope >= ? AND scope < ? AND operation = ? "
                        "AND json_extract(scope, '$[2]') < ? ORDER BY rowid DESC LIMIT 1",
                        (lower, upper, key, scope.generation),
                    ).fetchone()
                if row is not None:
                    result = self._read_status(db, disk, owner, key, row)
                elif prior is not None:
                    result = (WriteReceipt(**json.loads(prior[0])) if prior[0] is not None
                              else WriteReceipt(key, "unknown", reason="previous_generation"))
                else:
                    result = WriteReceipt(key, "rejected", reason="operation_missing")
                _authorize(authorize)
                return result
        except _Stopped as exc:
            return WriteReceipt(key, exc.status, reason=exc.reason)
        except (OSError, WorkspaceReadError, sqlite3.Error) as exc:
            return WriteReceipt(key, "unknown", reason=_error(exc))

    def recent(self, scope, *, authorize):
        try:
            self._supported(write=False)
            _authorize(authorize)
            # The held volume, not the drive letter spelling, locates history.
            with self._workspace(scope, create=False) as disk, closing(self._db(disk, create=False, read_only=True)) as db:
                lower, upper = _scope_range(scope)
                rows = db.execute(
                    "SELECT scope, operation, plan, receipt FROM writes WHERE scope >= ? AND scope < ? "
                    "AND json_extract(scope, '$[2]') <= ? ORDER BY rowid DESC LIMIT ?",
                    (lower, upper, scope.generation, _RECENT_LIMIT),
                ).fetchall()
                items = []
                current = _scope_key(scope)
                for previous, key, plan, stored in rows:
                    generation = json.loads(previous)[2]
                    entry = json.loads(stored) if stored is not None else None
                    plan = json.loads(plan) if plan is not None else {}
                    path = (entry or {}).get("path") or plan.get("path")
                    if path and path.startswith(_PRIVATE_PREFIX):
                        path = plan.get("target")
                    older = previous != current
                    can_recover = not older and entry is None and plan.get("operation") == "replace_text"
                    items.append(WriteHistory(key, (entry or {}).get("status", "unknown"), path,
                                              can_recover, older, generation))
                _authorize(authorize)
                return items
        except _Stopped as exc:
            if exc.reason == "operation_missing":
                return []
            raise WorkspaceReadError(exc.reason) from None
        except (OSError, sqlite3.Error):
            raise WorkspaceReadError("operation_history_unavailable") from None
