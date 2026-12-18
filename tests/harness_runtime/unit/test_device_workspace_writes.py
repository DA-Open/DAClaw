from dataclasses import replace
import os
from pathlib import Path
import stat
import subprocess
import sys

import pytest

from harness import device_workspace_writes as writes
from harness.device_workspace import root_identity
from scripts.harness.local_folder_tree import read_preview


def authorized():
    return True


def test_no_default_access(tmp_path):
    state = tmp_path / "uncreated"
    store = writes.WorkspaceWrites(state)
    scope = writes.WriteScope(tmp_path / "unopened", "root", "scope", 1)
    assert store.execute(scope, "one", writes.WriteIntent("mkdir", "docs"), authorize=authorized).reason == "disabled"
    reason = "operation_missing" if os.name == "nt" else "unsupported_platform"
    assert store.status(scope, "one", authorize=authorized).reason == reason
    if os.name == "nt":
        assert store.recent(scope, authorize=authorized) == []
    assert not state.exists()


@pytest.fixture
def local(tmp_path):
    if os.name != "nt":
        pytest.skip("guarded original-file writes require Windows NTFS")
    root = tmp_path / "本地项目"
    root.mkdir()
    state = tmp_path / "私有记录"
    store = writes.WorkspaceWrites(state, enabled=True)
    return root, state, store, writes.WriteScope(root, root_identity(root), "project-binding", 3)


OLD = "\ufeff交付前\r\n".encode()
NEW = "\ufeff交付后\r\n".encode()
EXTERNAL = "外部编辑\r\n".encode()


def _run(store, scope, key, kind, path="", *, authorize=authorized, **kwargs):
    return store.execute(scope, key, writes.WriteIntent(kind, path, **kwargs), authorize=authorize)


def _fresh(store, scope, path):
    return store.inspect(scope, path).version


def _replace(store, scope, key, path, *, body=NEW, current=None, authorize=authorized):
    expected = current if current is not None else _fresh(store, scope, path)
    return _run(store, scope, key, "replace_text", path, content=body, expected_version=expected,
                authorize=authorize)


def _read_other(path):
    return subprocess.check_output([sys.executable, "-I", "-c",
                                    "import pathlib,sys;sys.stdout.buffer.write(pathlib.Path(sys.argv[1]).read_bytes())",
                                    str(path)])


@pytest.mark.windows_ntfs
def test_save_readback_bom_crlf_replay_and_undo(local):
    root, state, store, scope = local
    path = root / "周报.md"
    path.write_bytes(OLD)
    expected = read_preview(root, path.name, expected_root=scope.root_identity)["version"]
    receipt = _replace(store, scope, "save", path.name, current=expected)
    assert receipt.status == "applied"
    assert _read_other(path) == NEW
    restarted = writes.WorkspaceWrites(state, enabled=True)
    assert _replace(restarted, scope, "save", path.name, current=expected) == receipt
    assert _replace(restarted, scope, "save", path.name, current=expected, body=b"else").reason == "idempotency_mismatch"
    assert _run(restarted, scope, "undo", "undo", previous_id="save").status == "applied"
    assert _read_other(path) == OLD
    assert not list(root.glob(".dara-write-*.tmp"))


@pytest.mark.windows_ntfs
def test_external_edit_invalidates_preview_and_undo(local):
    root, _, store, scope = local
    path = root / "note.txt"
    path.write_bytes(OLD)
    expected = _fresh(store, scope, path.name)
    path.write_bytes(EXTERNAL)
    assert _replace(store, scope, "stale", path.name, current=expected).reason == "source_changed"
    assert _read_other(path) == EXTERNAL
    assert _replace(store, scope, "fresh", path.name).status == "applied"
    path.write_bytes(EXTERNAL)
    assert _run(store, scope, "undo", "undo", previous_id="fresh").reason == "source_changed"
    assert _read_other(path) == EXTERNAL


@pytest.mark.windows_ntfs
def test_no_space_during_native_stage_keeps_original(local, monkeypatch):
    from ctypes import WinError

    root, state, store, scope = local
    path = root / "note.txt"
    path.write_bytes(OLD)
    native = writes._win.write_stage

    def exhaust_stage(handle, data):
        native(handle, data[:2])
        raise WinError(112)

    monkeypatch.setattr(writes._win, "write_stage", exhaust_stage)
    assert _replace(store, scope, "save", path.name).reason == "no_space"
    assert _read_other(path) == OLD
    assert not list(root.glob(".dara-write-*.tmp"))
    assert not list(state.glob("*.saved"))


@pytest.mark.windows_ntfs
def test_premature_publication_failure_restores_original(local, monkeypatch):
    from ctypes import WinError

    root, state, store, scope = local
    path = root / "note.txt"
    path.write_bytes(OLD)
    native = writes._win.rename
    calls = []

    def fail_publication(handle, parent, target):
        calls.append(target)
        if len(calls) == 2:
            raise WinError(112)
        native(handle, parent, target)

    monkeypatch.setattr(writes._win, "rename", fail_publication)
    result = _replace(store, scope, "save", path.name)
    assert (result.status, result.reason) == ("rejected", "no_space")
    assert len(calls) == 3
    assert _read_other(path) == OLD
    assert not list(state.glob("*.saved"))


@pytest.mark.parametrize("gap", [False, True])
@pytest.mark.windows_ntfs
def test_revoke_before_mutation_and_during_publication(local, gap):
    root, state, store, scope = local
    path = root / "note.txt"
    path.write_bytes(OLD)
    checks = 0

    def allow_current():
        nonlocal checks
        checks += 1
        return checks < (4 if gap else 2)

    result = _replace(store, scope, "save", path.name, authorize=allow_current)
    assert (result.status, result.reason) == ("rejected", "authorization_required")
    assert _read_other(path) == OLD
    assert not state.exists() or not list(state.glob("*.saved"))
    assert store.status(scope, "save", authorize=lambda: False).reason == "authorization_required"


@pytest.mark.windows_ntfs
def test_occupied_by_separate_process(local):
    root, _, store, scope = local
    path = root / "note.txt"
    path.write_bytes(OLD)
    expected = _fresh(store, scope, path.name)
    script = (
        "import sys; file=open(sys.argv[1],'r+b'); print('locked',flush=True); "
        "sys.stdin.readline(); file.close()"
    )
    with subprocess.Popen([sys.executable, "-I", "-c", script, str(path)],
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as editor:
        try:
            assert editor.stdout.readline().strip() == "locked"
            result = _replace(store, scope, "save", path.name, current=expected)
        finally:
            editor.communicate("\n", timeout=15)
    assert (result.status, result.reason) == ("rejected", "file_in_use")
    assert _read_other(path) == OLD


_CRASH = """
import os, sys
from pathlib import Path
from harness import device_workspace_writes as lib
from harness.device_workspace import root_identity
root, state, version, path, point = sys.argv[1:]
scope = lib.WriteScope(Path(root), root_identity(Path(root)), "project-binding", 3)
writer = lib.WorkspaceWrites(Path(state), enabled=True)
rename = lib._win.rename
count = 0
def terminate(handle, parent, destination):
    global count
    rename(handle, parent, destination)
    count += 1
    if count == int(point):
        os._exit(71)
lib._win.rename = terminate
writer.execute(scope, "crash", lib.WriteIntent("replace_text", path, version, content=b"published\\r\\n"),
               authorize=lambda: True)
os._exit(72)
"""


def _crash(store, scope, state, path, point):
    result = subprocess.run([sys.executable, "-c", _CRASH, str(scope.root), str(state),
                             _fresh(store, scope, path), path, str(point)], timeout=20, check=False)
    assert result.returncode == 71


@pytest.mark.parametrize("conflict", ["none", "occupied", "parent", "generation"])
@pytest.mark.windows_ntfs
def test_explicit_recovery_after_process_exit_between_renames(local, conflict):
    root, state, store, scope = local
    folder = root / "文档"
    folder.mkdir()
    path = folder / "原件.md"
    path.write_bytes(OLD)
    relative = "文档/原件.md"
    _crash(store, scope, state, relative, 1)
    restarted = writes.WorkspaceWrites(state, enabled=True)
    assert restarted.status(scope, "crash", authorize=authorized).status == "unknown"
    assert not path.exists()
    assert [_read_other(item) for item in state.glob("*.saved")] == [OLD]
    if conflict == "occupied":
        # Same bytes at the lost name are still a different object.
        path.write_bytes(OLD)
    if conflict == "parent":
        folder.rename(root / "旧文档")
        folder.mkdir()
    if conflict == "generation":
        scope = replace(scope, generation=4)
    result = _run(restarted, scope, "restore", "undo", previous_id="crash")
    if conflict == "none":
        assert result.status == "applied" and _read_other(path) == OLD
        assert _run(restarted, scope, "restore", "undo", previous_id="crash") == result
        assert not list(state.glob("*.saved"))
    else:
        assert (result.status, result.reason) == (
            "conflict", {"occupied": "target_exists", "parent": "parent_changed",
                         "generation": "no_verified_prior_operation"}[conflict]
        )
        assert path.exists() == (conflict == "occupied")
        assert [_read_other(item) for item in state.glob("*.saved")] == [OLD]


@pytest.mark.windows_ntfs
def test_lost_receipt_after_publication_is_reconciled_without_second_write(local):
    root, state, store, scope = local
    path = root / "note.txt"
    path.write_bytes(OLD)
    expected = _fresh(store, scope, path.name)
    _crash(store, scope, state, path.name, 2)
    assert _read_other(path) == b"published\r\n"
    stamp = path.stat().st_mtime_ns
    restarted = writes.WorkspaceWrites(state, enabled=True)
    receipt = restarted.status(scope, "crash", authorize=authorized)
    assert receipt.status == "applied"
    assert _replace(restarted, scope, "crash", path.name, body=b"published\r\n", current=expected) == receipt
    assert path.stat().st_mtime_ns == stamp
    assert [_read_other(item) for item in state.glob("*.saved")] == [OLD]


@pytest.mark.windows_ntfs
def test_external_editor_in_publication_gap_wins_without_overwrite(local, monkeypatch):
    root, state, store, scope = local
    path = root / "note.txt"
    path.write_bytes(OLD)
    native = writes._win.rename

    def competing_writer(handle, parent, destination):
        native(handle, parent, destination)
        if destination.suffix == ".saved":
            subprocess.run([sys.executable, "-I", "-c",
                            "import pathlib,sys; pathlib.Path(sys.argv[1]).write_bytes(bytes.fromhex(sys.argv[2]))",
                            str(path), EXTERNAL.hex()], timeout=15, check=True)

    monkeypatch.setattr(writes._win, "rename", competing_writer)
    result = _replace(store, scope, "save", path.name)
    assert result.status == "unknown"
    assert _read_other(path) == EXTERNAL
    assert [_read_other(item) for item in state.glob("*.saved")] == [OLD]


@pytest.mark.windows_ntfs
def test_ordinary_file_name_move_recycle_and_undo(local):
    root, _, store, scope = local
    assert _run(store, scope, "mkdir", "mkdir", "目录").status == "applied"
    assert _run(store, scope, "empty-mkdir", "mkdir", "空目录").status == "applied"
    assert _run(store, scope, "undo-mkdir", "undo", previous_id="empty-mkdir").status == "applied"
    assert not (root / "空目录").exists()
    assert _run(store, scope, "create", "create_text", "原稿.md", content=b"").status == "applied"
    assert _run(store, scope, "create-rival", "create_text", "原稿.md", content=b"rival").reason == "target_exists"
    current = _fresh(store, scope, "原稿.md")
    assert _run(store, scope, "move", "move", "原稿.md", expected_version=current,
                target="目录/目标.md").status == "applied"
    assert not (root / "原稿.md").exists()
    assert _run(store, scope, "case", "move", "目录/目标.md", expected_version=current,
                target="目录/目标.MD").status == "applied"
    assert [file.name for file in (root / "目录").iterdir()] == ["目标.MD"]
    assert _run(store, scope, "remove", "recycle", "目录/目标.MD", expected_version=current).status == "applied"
    assert _run(store, scope, "restore", "undo", previous_id="remove").status == "applied"
    assert _read_other(root / "目录" / "目标.MD") == b""
    assert _run(store, scope, "dir-move", "move", "目录", expected_version=_fresh(store, scope, "目录"),
                target="不安全").reason == "directory_move_not_supported"


@pytest.mark.windows_ntfs
def test_root_replacement_and_linked_or_streamed_files_fail_closed(local):
    root, _, store, scope = local
    target = root / "note.txt"
    target.write_bytes(OLD)
    expected = _fresh(store, scope, target.name)
    alias = root / "alias.txt"
    os.link(target, alias)
    assert _replace(store, scope, "linked", target.name, current=expected).status == "rejected"
    assert _read_other(alias) == OLD
    alias.unlink()
    expected = _fresh(store, scope, target.name)
    Path(str(target) + ":metadata").write_bytes(b"stream")
    receipt = _replace(store, scope, "streams", target.name, current=expected)
    assert receipt.status == "rejected"
    assert receipt.reason == "unsupported_file_metadata"
    assert _read_other(target) == OLD
    assert _read_other(Path(str(target) + ":metadata")) == b"stream"
    moved = root.with_name("旧根")
    root.rename(moved)
    root.mkdir()
    target.write_bytes(EXTERNAL)
    assert _replace(store, scope, "new-root", target.name, current=expected).reason == "root_changed"
    assert _read_other(target) == EXTERNAL and _read_other(moved / target.name) == OLD


@pytest.mark.windows_ntfs
def test_readonly_original_still_previews_and_refuses_replacement(local):
    root, _, store, scope = local
    target = root / "readonly.txt"
    target.write_bytes(OLD)
    target.chmod(stat.S_IREAD)
    try:
        preview = read_preview(root, target.name, expected_root=scope.root_identity)
        assert "交付前" in preview["text"]
        receipt = _replace(store, scope, "readonly", target.name, current=preview["version"])
        assert (receipt.status, receipt.reason) == ("rejected", "unsupported_file_metadata")
        assert _read_other(target) == OLD
    finally:
        target.chmod(stat.S_IREAD | stat.S_IWRITE)


@pytest.mark.windows_ntfs
def test_disabled_writer_uses_current_history_and_recovers_only_interrupted_preimages(local):
    root, state, store, scope = local
    path = root / "原件.md"
    path.write_bytes(OLD)
    assert _run(store, scope, "completed", "mkdir", "完成目录").status == "applied"
    _crash(store, scope, state, path.name, 1)
    off = writes.WorkspaceWrites(state)
    assert off.status(scope, "completed", authorize=authorized).status == "applied"
    assert off.status(scope, "crash", authorize=authorized).status == "unknown"
    assert off.recent(scope, authorize=authorized)[0].recoverable
    assert _run(off, scope, "new", "mkdir", "拒绝普通写").reason == "disabled"
    assert _run(off, scope, "ordinary-undo", "undo", previous_id="completed").reason == "disabled"
    assert _run(off, scope, "completed-recovery", "recover",
                previous_id="completed").reason == "recovery_requires_interrupted_replacement"
    assert _run(off, scope, "no-auth", "recover", previous_id="crash",
                authorize=lambda: False).reason == "authorization_required"
    renewal = replace(scope, generation=scope.generation + 1)
    previous = {item.idempotency_key: item for item in off.recent(renewal, authorize=authorized)}
    assert previous["crash"].previous_generation and not previous["crash"].recoverable
    assert off.status(renewal, "completed", authorize=authorized, generation=scope.generation).status == "applied"
    assert off.status(renewal, "crash", authorize=authorized).reason == "previous_generation"
    assert _run(off, renewal, "old-grant", "recover", previous_id="crash").reason == "no_verified_prior_operation"
    duplicate = _run(store, renewal, "completed", "mkdir", "新一代目录")
    assert duplicate.status == "applied" and duplicate.path == "新一代目录"
    old = off.status(renewal, "completed", authorize=authorized, generation=scope.generation)
    assert old.path == "完成目录"
    assert off.status(renewal, "completed", authorize=authorized).path == "新一代目录"
    assert off.status(scope, "completed", authorize=authorized, generation=renewal.generation).reason == "operation_missing"
    assert off.status(replace(scope, binding_id="other-project"), "crash",
                      authorize=authorized).reason == "operation_missing"
    assert not path.exists()
    recovered = _run(off, scope, "recover", "recover", previous_id="crash")
    assert recovered.status == "applied" and _read_other(path) == OLD
    assert _run(off, scope, "recover", "recover", previous_id="crash") == recovered
    assert off.status(scope, "crash", authorize=authorized).reason == "original_restored"
    assert not next(row for row in off.recent(scope, authorize=authorized) if row.idempotency_key == "crash").recoverable
