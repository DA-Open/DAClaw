"""An approved export claims one new regular file in its pinned local directory."""

from hashlib import sha256
import os
import stat
import subprocess

import pytest

from harness.device_export_workspace import export_directory, initialize_export_directory
from harness.device_workspace import WorkspaceReadError, root_identity


@pytest.fixture
def export_target(tmp_path):
    root = tmp_path.resolve() / "中文项目"
    output = root / "DaraExports"
    output.mkdir(parents=True)
    return root, output, root_identity(root)


def test_initialize_empty_confirmed_directory_and_do_not_recreate_it(tmp_path):
    root = tmp_path.resolve() / "Empty workspace"
    root.mkdir()
    pin = root_identity(root)
    with pytest.raises(WorkspaceReadError, match="export init"):
        with export_directory(root, pin):
            pytest.fail("an empty workspace requires explicit initialization")
    assert not list(root.iterdir())
    assert initialize_export_directory(root, pin) is True
    with export_directory(root, pin) as output:
        directory_identity = output.identity
    assert initialize_export_directory(root, pin) is False
    with export_directory(root, pin) as output:
        assert output.identity == directory_identity
    assert not list((root / "DaraExports").iterdir())


def test_initialize_does_not_replace_a_file_at_the_export_directory_name(tmp_path):
    root = tmp_path.resolve() / "Workspace"
    root.mkdir()
    blocker = root / "DaraExports"
    blocker.write_bytes(b"preserve this file")
    with pytest.raises(WorkspaceReadError):
        initialize_export_directory(root, root_identity(root))
    assert blocker.read_bytes() == b"preserve this file"


def test_published_export_retains_exact_bytes_and_recovers_by_object_identity(export_target):
    root, output, root_pin = export_target
    name = "交接.txt"
    content = "合成待复核箱数：37\r\n".encode()
    digest = sha256(content).hexdigest()

    with export_directory(root, root_pin) as folder:
        output_pin = folder.identity
        stage, file_pin = folder.stage(content)
        assert not (output / name).exists()
        folder.publish(stage, name, file_pin)
        folder.discard(stage, file_pin)

    target = output / name
    assert stat.S_ISREG(target.lstat().st_mode)
    assert target.read_bytes() == content
    with export_directory(root, root_pin) as reopened:
        assert reopened.identity == output_pin
        assert reopened.proof(name, file_pin, digest, len(content))
        assert not reopened.proof(name, file_pin, digest, len(content) + 1)

        altered = content.replace(b"37", b"38")
        target.write_bytes(altered)
        assert not reopened.proof(name, file_pin, digest, len(content))
        assert target.read_bytes() == altered


def test_stage_cleanup_cannot_delete_an_already_published_name(export_target):
    root, output, root_pin = export_target
    value = b"already published\n"
    name = "published.txt"

    with export_directory(root, root_pin) as folder:
        stage, file_pin = folder.stage(value)
        folder.publish(stage, name, file_pin)
        folder.discard(stage, file_pin)
        try:
            folder.discard(name, file_pin)
        except (WorkspaceReadError, OSError, ValueError):
            pass

    assert (output / name).read_bytes() == value


def test_concurrent_occupant_with_same_bytes_is_a_conflict_and_not_a_receipt(export_target):
    root, output, root_pin = export_target
    name = "库存.csv"
    content = b"item,quantity\r\nstation,7\r\n"

    with export_directory(root, root_pin) as folder:
        stage, file_pin = folder.stage(content)
        # Another writer claims the filename after this action staged its data.
        target = output / name
        with target.open("xb") as other:
            other.write(content)
        identity_before = target.stat()
        with pytest.raises(FileExistsError):
            folder.publish(stage, name, file_pin)
        assert not folder.proof(name, file_pin, sha256(content).hexdigest(), len(content))
        folder.discard(stage, file_pin)

    assert target.read_bytes() == content
    assert os.path.samestat(identity_before, target.stat())
    assert list(output.iterdir()) == [target]


def test_discard_and_publish_never_touch_a_replacement_staging_file(export_target):
    root, output, root_pin = export_target
    content = b"same bytes are not the same staged file\n"

    with export_directory(root, root_pin) as folder:
        stage, file_pin = folder.stage(content)
        old = output / stage
        moved = output / "other-owner.txt"
        try:
            old.rename(moved)
        except PermissionError:
            # Keeping the stage handle open can already prevent this on Windows.
            assert os.name == "nt"
            assert old.read_bytes() == content and not moved.exists()
            folder.discard(stage, file_pin)
            return
        old.write_bytes(content)

        with pytest.raises((WorkspaceReadError, OSError, ValueError)):
            folder.publish(stage, "result.txt", file_pin)
        try:
            folder.discard(stage, file_pin)
        except (WorkspaceReadError, OSError, ValueError):
            pass  # A refused cleanup may leave the caller to reconcile it.
        assert old.read_bytes() == moved.read_bytes() == content
        assert not (output / "result.txt").exists()


@pytest.mark.parametrize("name", ["../escape.txt", "nested/file.csv", "NUL.txt", ".hidden.txt", "app.exe", "data:stream.txt"])
def test_publish_rejects_unsafe_destination_names(export_target, name):
    root, output, root_pin = export_target
    (output / "nested").mkdir()

    with export_directory(root, root_pin) as folder:
        stage, file_pin = folder.stage(b"protected")
        with pytest.raises((WorkspaceReadError, OSError, ValueError)):
            folder.publish(stage, name, file_pin)
        folder.discard(stage, file_pin)

    assert set(output.iterdir()) == {output / "nested"}
    assert not list((output / "nested").iterdir())
    assert not (root / "escape.txt").exists()


def test_workspace_replacement_does_not_reuse_a_saved_root_pin(export_target):
    root, output, root_pin = export_target
    original = root.with_name("previous-root")
    root.rename(original)
    output.mkdir(parents=True)

    with pytest.raises((WorkspaceReadError, OSError, ValueError)):
        with export_directory(root, root_pin):
            pytest.fail("a re-created directory must not inherit the original approval")


def test_redirected_output_directory_is_rejected_for_local_writes(export_target, tmp_path):
    root, output, root_pin = export_target
    outside = tmp_path.resolve() / "unauthorized"
    outside.mkdir()
    expected = outside / "untouched.txt"
    expected.write_bytes(b"outside")
    output.rmdir()
    if os.name == "nt":
        made = subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J", str(output), str(outside)],
                              capture_output=True, timeout=5)
        assert made.returncode == 0, f"could not create the temporary Windows junction: {made.stderr!r}"
    else:
        output.symlink_to(outside, target_is_directory=True)

    try:
        with pytest.raises((WorkspaceReadError, OSError, ValueError)):
            with export_directory(root, root_pin):
                pytest.fail("a link must not be treated as the dedicated output directory")
        assert list(outside.iterdir()) == [expected]
        assert expected.read_bytes() == b"outside"
    finally:
        if os.name == "nt":
            output.rmdir()
        else:
            output.unlink()


def test_moving_held_output_directory_cannot_publish_into_its_new_location(export_target, tmp_path):
    root, output, root_pin = export_target
    moved = tmp_path.resolve() / "after-moving-has-no-authorization"

    with export_directory(root, root_pin) as folder:
        stage, file_pin = folder.stage(b"protected")
        try:
            output.rename(moved)
        except PermissionError:
            # A Windows handle without FILE_SHARE_DELETE can prevent the move.
            assert os.name == "nt"
            assert output.is_dir() and not moved.exists()
            folder.discard(stage, file_pin)
            return
        output.mkdir()
        with pytest.raises((WorkspaceReadError, OSError, ValueError)):
            folder.publish(stage, "result.txt", file_pin)
        assert not (moved / "result.txt").exists()
        assert not list(output.iterdir())
