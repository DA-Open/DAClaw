import os
from pathlib import Path
import subprocess
import sys

import pytest

from harness.device_workspace import TableReadPending, WorkspaceReadError, read_selected_table, root_identity
from harness.dialogue_attachments import TABLE_LIMIT


def _prepare(tmp_path):
    root = tmp_path / "班组"
    root.mkdir()
    parent = root / "当前"
    parent.mkdir()
    return root, parent / "交接.csv"


def _read(root, file, parent=None):
    return read_selected_table(root, file, expected_root=root_identity(root), expected_parent=parent, limit=TABLE_LIMIT)


def test_selected_table_accepts_an_atomic_save_without_following_a_different_parent(tmp_path):
    root, file = _prepare(tmp_path)
    file.write_bytes(b"count\n8\n")
    initial, directory = _read(root, file)
    assert initial == b"count\n8\n"
    staged = file.with_name("editor.tmp")
    staged.write_bytes(b"count\n9\n")
    staged.replace(file)
    assert _read(root, file, directory) == (b"count\n9\n", directory)
    file.parent.rename(root / "former")
    file.parent.mkdir()
    file.write_bytes(b"count\n999\n")
    with pytest.raises(WorkspaceReadError, match="parent directory has changed"):
        _read(root, file, directory)


def test_selected_table_has_an_independent_byte_limit_and_refuses_links(tmp_path):
    root, file = _prepare(tmp_path)
    file.write_bytes(b"header\n" + b"a" * (TABLE_LIMIT - 7))
    data, directory = _read(root, file)
    assert len(data) == TABLE_LIMIT
    with file.open("ab") as output:
        output.write(b"a")
    with pytest.raises(TableReadPending, match="size limit"):
        _read(root, file, directory)
    file.unlink()
    other = tmp_path / "private.csv"
    other.write_text("header\nprivate\n", encoding="utf-8")
    file.hardlink_to(other)
    with pytest.raises(TableReadPending, match="unsafe"):
        _read(root, file, directory)


def test_csv_and_xlsx_share_the_same_safe_exact_name_reader(tmp_path):
    from openpyxl import Workbook

    root, csv = _prepare(tmp_path)
    xlsx = csv.with_suffix(".xlsx")
    workbook = Workbook()
    workbook.active.append(["count"])
    workbook.active.append([24])
    workbook.save(xlsx)
    data, identity = _read(root, xlsx)
    assert data == xlsx.read_bytes() and identity
    with pytest.raises(WorkspaceReadError, match="within the confirmed workspace"):
        _read(root, Path(tmp_path) / "another.xlsx")


def test_redirected_null_input_uses_the_noninteractive_user_credential():
    script = ("import os; from harness.device_cli import _interactive_stdin, _user_token; "
              "assert not _interactive_stdin(); assert _user_token() == os.environ['DARA_DEVICE_USER_TOKEN']")
    child = subprocess.run([sys.executable, "-c", script], stdin=subprocess.DEVNULL,
                           env=os.environ | {"DARA_DEVICE_USER_TOKEN": "synthetic-user-token"},
                           text=True, capture_output=True, timeout=8)
    assert child.returncode == 0, child.stderr
