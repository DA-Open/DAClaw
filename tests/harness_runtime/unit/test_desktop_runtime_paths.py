"""Exercise private Windows aliases with real NTFS handles and isolated directories."""

import os
import stat

import pytest

from scripts.harness import desktop_runtime_state as runtime


pytestmark = [
    pytest.mark.windows_ntfs,
    pytest.mark.skipif(os.name != "nt", reason="requires native Windows directory junctions"),
]


@pytest.fixture
def paths(tmp_path, monkeypatch):
    account_temp = tmp_path / "用户目录" / "Temp"
    account_temp.mkdir(parents=True)
    home, state = tmp_path / "安装", tmp_path / "状态"
    home.mkdir()
    state.mkdir()
    (state / "existing").write_bytes(b"unchanged")
    # Windows hosts with 8.3 name creation enabled must exercise the same fallback.
    monkeypatch.setattr(runtime, "_native_short_path", lambda path: path)
    monkeypatch.setenv("LOCALAPPDATA", str(account_temp.parent))
    return home, state


def test_ascii_direct_does_not_open_scratch(tmp_path, monkeypatch):
    def unexpected():
        raise AssertionError("ASCII paths do not need temporary storage")

    monkeypatch.setattr(runtime, "_scratch_candidates", unexpected)
    paths = tmp_path / "payload", tmp_path / "state"
    with runtime.native_postgres_paths(*paths) as selected:
        assert selected == paths


def test_fallback_links_are_private_and_keep_original_targets(tmp_path, monkeypatch, paths):
    from harness import _device_workspace_winwrite as win
    from harness._device_workspace_winvolume import _current_sid, _private_security
    from harness.device_workspace import _close_handle

    temp = tmp_path / "fixture-temp"
    temp.mkdir()
    monkeypatch.setenv("TEMP", str(temp))
    monkeypatch.setattr(runtime, "_windows_system_temp", lambda: None)
    with runtime.native_postgres_paths(*paths) as selected:
        holder = selected[0].parent
        assert holder.parent == temp and selected[1].parent == holder
        for alias, original in zip(selected, paths, strict=True):
            assert alias.lstat().st_reparse_tag == stat.IO_REPARSE_TAG_MOUNT_POINT
            assert os.path.samefile(alias, original)
        with win.private_tree(temp) as parent, _private_security(_current_sid()) as (_, expected):
            handle = win._open_relative(parent.handle, holder.name, win._READ_CONTROL, win._NT_OPEN, win._NT_DIRECTORY,
                                        share=0x7)
            try:
                observed = win._security_parts(win._security(handle))
                assert observed[0] == expected[0] and observed[2:] == expected[2:]
            finally:
                _close_handle(handle)
    assert not list(temp.iterdir())
    assert (paths[1] / "existing").read_bytes() == b"unchanged"


def test_reparse_temp_is_skipped_for_system_location(tmp_path, monkeypatch, paths):
    from _winapi import CreateJunction

    other_user = tmp_path / "untrusted-target"
    other_user.mkdir()
    alias = tmp_path / "redirected-temp"
    CreateJunction(str(other_user), str(alias))
    system = tmp_path / "fake-system-temp"
    system.mkdir()
    monkeypatch.setenv("TEMP", str(alias))
    monkeypatch.setattr(runtime, "_windows_system_temp", lambda: system)
    with runtime.native_postgres_paths(*paths) as selected:
        assert selected[0].parent.parent == system
        assert not list(other_user.iterdir())
    assert not list(system.iterdir())
    alias.rmdir()


def test_refuses_when_all_temp_locations_are_unusable(tmp_path, monkeypatch, paths):
    unavailable = tmp_path / "not-a-directory"
    unavailable.write_bytes(b"keep")
    monkeypatch.setenv("TEMP", str(unavailable))
    monkeypatch.setattr(runtime, "_windows_system_temp", lambda: tmp_path / "missing")
    with pytest.raises(runtime.NativePathUnavailable):
        with runtime.native_postgres_paths(*paths):
            pytest.fail("shared or unsafe location accepted")
    assert unavailable.read_bytes() == b"keep"
    assert (paths[1] / "existing").read_bytes() == b"unchanged"


def test_refuses_temp_inside_the_persisted_target(tmp_path, monkeypatch):
    # Force an alias for the payload while making its proposed holder a child
    # of the existing ASCII database state.
    home = tmp_path / "安装"
    temp = tmp_path / "state" / "temp"
    home.mkdir()
    temp.mkdir(parents=True)
    monkeypatch.setattr(runtime, "_native_short_path", lambda path: path)
    monkeypatch.setattr(runtime, "_scratch_candidates", lambda: (temp,))
    with pytest.raises(runtime.NativePathUnavailable):
        with runtime.native_postgres_paths(home, temp.parent):
            pytest.fail("alias holder nested under original target")
    assert not list(temp.iterdir())
