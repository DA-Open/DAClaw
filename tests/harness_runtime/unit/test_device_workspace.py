"""Local device workspace evidence comes only from bounded, validated file reads."""

from hashlib import sha256
import os
from pathlib import Path
import secrets
import subprocess

import pytest

from harness import device_workspace as workspace


def _write(root, relative, text):
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode("utf-8") if isinstance(text, str) else text)
    return path


def _project(tmp_path):
    root = tmp_path.resolve() / "中文项目"
    root.mkdir()
    return root


def test_one_directory_pin_supports_two_natural_questions_and_current_saved_revision(tmp_path):
    root = _project(tmp_path)
    stock = 10 + secrets.randbelow(80)
    exception = secrets.token_hex(5)
    unrelated = secrets.token_hex(8)
    handoff = _write(root, "日常记录/交接记录.txt", f"待复核的箱数：{stock}\r\n不相关内部编号：{unrelated}\r\n")
    _write(root, "西库异常.md", f"西库异常：封条破损，追踪号 {exception}。\n")
    _write(root, "库存表.csv", f"待复核箱数,{unrelated}\n")
    identity = workspace.root_identity(root)

    evidence = workspace.find_evidence(root, "交接单里待复核的箱数是多少？", expected_root_identity=identity)
    assert evidence == [{
        "path": "日常记录/交接记录.txt", "file_sha256": sha256(handoff.read_bytes()).hexdigest(),
        "start_line": 1, "end_line": 1, "text": f"待复核的箱数：{stock}",
    }]
    other = workspace.find_evidence(root, "西库异常是什么？", expected_root_identity=identity)
    assert len(other) == 1 and other[0]["path"] == "西库异常.md" and exception in other[0]["text"]
    assert unrelated not in str((evidence, other))

    before = handoff.stat()
    changed = _write(root, ".编辑器暂存", handoff.read_bytes().replace(str(stock).encode(), str(stock + 1).encode(), 1))
    os.replace(changed, handoff)
    os.utime(handoff, ns=(before.st_atime_ns, before.st_mtime_ns))
    assert handoff.stat().st_size == before.st_size and handoff.stat().st_mtime_ns == before.st_mtime_ns
    current = workspace.find_evidence(root, "交接记录.txt 中待复核的箱数是多少？", expected_root_identity=identity)
    assert workspace.root_identity(root) == identity
    assert len(current) == 1 and current[0]["text"] == f"待复核的箱数：{stock + 1}"
    assert current[0]["file_sha256"] != evidence[0]["file_sha256"]


def test_literal_quotes_skip_decoys_hidden_secrets_and_binary(tmp_path):
    root = _project(tmp_path)
    needle = f"待复核[{secrets.token_hex(4)}.A]"
    _write(root, "常规记录.md", f"待复核A\n{needle} 已登记\n")
    _write(root, ".隐藏/记录.md", needle)
    _write(root, "private/记录.md", needle)
    _write(root, "credentials.txt", needle)
    _write(root, "密钥记录.txt", needle)
    _write(root, "binary.txt", b"\0" + needle.encode())
    _write(root, "invalid.md", b"\xf5" + needle.encode())
    matches = workspace.find_evidence(root, f"请找「{needle}」在哪里？")
    assert [(hit["path"], hit["start_line"], hit["text"]) for hit in matches] == [
        ("常规记录.md", 2, f"{needle} 已登记"),
    ]
    assert workspace.find_evidence(root, "哪里有「不存在[.X]」？") == []
    named = workspace.find_evidence(root, "总结常规记录.md")
    assert len(named) == 1 and named[0]["path"] == "常规记录.md"


def test_long_unicode_lines_keep_few_whole_codepoint_snippets(tmp_path):
    root = _project(tmp_path)
    needle = "检查编号[Q.X]"
    line = "🧪界" * 1250 + needle + "界🧪" * 1250
    _write(root, "核验.txt", "\n".join([line] * 5))
    hits = workspace.find_evidence(root, f"「{needle}」")
    assert len(hits) == 4
    assert [hit["start_line"] for hit in hits] == [1, 2, 3, 4]
    assert all(needle in hit["text"] and "\ufffd" not in hit["text"] for hit in hits)
    assert sum(len(hit["text"].encode("utf-8")) for hit in hits) <= 4096


def test_same_location_cannot_replace_pinned_root_identity(tmp_path):
    root = _project(tmp_path)
    old = workspace.root_identity(root)
    root.rename(root.with_name("原目录"))
    root.mkdir()
    _write(root, "新记录.txt", "西库异常：封条破损")
    assert workspace.root_identity(root) != old
    with pytest.raises(workspace.WorkspaceReadError, match="directory has changed"):
        workspace.find_evidence(root, "西库异常是什么？", expected_root_identity=old)


def _directory_link(link: Path, target: Path):
    if os.name == "nt":
        result = subprocess.run(
            ["cmd.exe", "/d", "/c", "mklink", "/J", str(link), str(target)],
            capture_output=True, timeout=5,
        )
        assert result.returncode == 0, "could not create the temporary Windows junction"
    else:
        link.symlink_to(target, target_is_directory=True)


def _remove_directory_link(link: Path):
    if os.name == "nt":
        link.rmdir()
    else:
        link.unlink()


def test_redirected_tree_filtered_and_replacement_after_listing_never_read(tmp_path, monkeypatch):
    root = _project(tmp_path)
    outside = tmp_path / "未授权目录"
    outside.mkdir()
    marker = "越界样本" + secrets.token_hex(5)
    _write(outside, "消息.txt", marker)
    _write(root, "常规子目录/消息.txt", "初始无命中")
    alias = root / "目录别名"
    _directory_link(alias, outside)
    try:
        with pytest.raises(workspace.WorkspaceReadError):
            workspace.root_identity(alias)
        assert workspace.find_evidence(root, f"请找「{marker}」") == []
    finally:
        _remove_directory_link(alias)

    candidate = root / "常规子目录"
    catalog = workspace._catalog

    def redirected_after_catalog(tree, parts, budget, found):
        catalog(tree, parts, budget, found)
        if not parts:
            candidate.rename(root / ".替换前")
            _directory_link(candidate, outside)

    monkeypatch.setattr(workspace, "_catalog", redirected_after_catalog)
    try:
        assert workspace.find_evidence(root, f"请找「{marker}」") == []
    finally:
        if candidate.exists():
            _remove_directory_link(candidate)
    assert (outside / "消息.txt").read_text(encoding="utf-8") == marker


def test_hard_link_to_other_local_content_not_read(tmp_path):
    root = _project(tmp_path)
    outside = _write(tmp_path, "未授权.txt", "临时关联证据")
    os.link(outside, root / "引用.txt")
    assert workspace.find_evidence(root, "请找「临时关联证据」") == []


def test_active_writer_cannot_supply_mixed_file_content(tmp_path, monkeypatch):
    root = _project(tmp_path)
    path = _write(root, "交接.txt", "待复核箱数：18\n")
    question = "交接.txt 的待复核箱数是多少？"
    if os.name == "nt":
        with path.open("r+b"):
            with pytest.raises(workspace.WorkspaceReadError, match="named local text could not be read"):
                workspace.find_evidence(root, question)
        _write(root, "交接.txt", "待复核箱数：23\n")
    else:
        original_read = os.read
        original = path.stat()
        modified = False

        def change_after_first_read(fd, size):
            nonlocal modified
            read = original_read(fd, size)
            if read and not modified and os.fstat(fd).st_ino == original.st_ino:
                modified = True
                path.write_bytes("待复核箱数：23\n".encode("utf-8"))
                os.utime(path, ns=(original.st_atime_ns, original.st_mtime_ns))
            return read

        with monkeypatch.context() as patch:
            patch.setattr(workspace.os, "read", change_after_first_read)
            with pytest.raises(workspace.WorkspaceReadError, match="named local text could not be read"):
                workspace.find_evidence(root, question)
        assert modified
    assert workspace.find_evidence(root, question)[0]["text"] == "待复核箱数：23"


@pytest.mark.skipif(os.name == "nt", reason="POSIX timestamp collision during a descriptor read")
def test_same_tick_rewrite_cannot_mix_two_chunks(tmp_path, monkeypatch):
    root = _project(tmp_path)
    old = b"old-header\nold-body\n"
    new = b"new-header\nnew-body\n"
    path = _write(root, "notes.txt", old)
    initial = path.stat()
    real_read, real_stat, real_fstat = os.read, os.stat, os.fstat
    rewritten = False

    def same_tick(info):
        # A same-size write with restored mtime can share the original ctime tick.
        return initial if os.path.samestat(initial, info) else info

    def change_between_chunks(fd, amount):
        nonlocal rewritten
        chunk = real_read(fd, amount)
        if not rewritten and os.path.samestat(initial, real_fstat(fd)):
            assert chunk == b"old-header\n"
            path.write_bytes(new)
            os.utime(path, ns=(initial.st_atime_ns, initial.st_mtime_ns))
            rewritten = True
        return chunk

    with monkeypatch.context() as patch:
        patch.setattr(workspace, "_CHUNK_BYTES", len(b"old-header\n"))
        patch.setattr(os, "stat", lambda *a, **kw: same_tick(real_stat(*a, **kw)))
        patch.setattr(os, "fstat", lambda fd: same_tick(real_fstat(fd)))
        patch.setattr(os, "read", change_between_chunks)
        with pytest.raises(workspace.WorkspaceReadError, match="named local text could not be read"):
            workspace.find_evidence(root, "notes.txt 的内容是什么？")
        assert rewritten
    assert path.read_bytes() == new


def test_limits_raise_without_returning_incomplete_results(tmp_path, monkeypatch):
    root = _project(tmp_path)
    _write(root, "交接.txt", "西库异常：封条破损")
    with monkeypatch.context() as settings:
        settings.setattr(workspace, "MAX_SCAN_BYTES", 5)
        with pytest.raises(workspace.WorkspaceReadError, match="byte limit"):
            workspace.find_evidence(root, "西库异常")
    with monkeypatch.context() as settings:
        settings.setattr(workspace, "MAX_ENTRIES", 0)
        with pytest.raises(workspace.WorkspaceReadError, match="entry limit"):
            workspace.find_evidence(root, "西库异常")
    with monkeypatch.context() as settings:
        settings.setattr(workspace, "MAX_SCAN_SECONDS", 0)
        with pytest.raises(workspace.WorkspaceReadError, match="time limit"):
            workspace.find_evidence(root, "西库异常")


@pytest.mark.parametrize("path", ["..", "x:stream", "NUL.txt", "LPT².md", "nested\\x.txt", "foo. ", "x\n.md"])
def test_windows_dos_and_nonportable_components_are_improper_evidence_paths(path):
    assert not workspace._safe_component(path)
