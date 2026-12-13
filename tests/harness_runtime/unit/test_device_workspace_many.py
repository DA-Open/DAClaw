"""Multi-source device choices remain local until explicitly version-approved."""

from base64 import b64decode
from hashlib import sha256
import io
import json
import sys

import httpx
import pytest

from harness import device_cli, device_workspace

from .test_device_cli import _TOKEN, _transport


QUESTION = '对照“海棠批次”在两个区域的销量，列出各自记录。'
ACTOR = "synthetic-workspace-user-credential"
CONVERSATION = "conv_" + "a" * 32
BINDING = "workspace_" + "b" * 32
DIRECTORY = "dir_" + "c" * 32
SNAPSHOT = "snapshot_" + "d" * 32
KEY = "haitang-1"
BASE = "/device/v1/workspace-snapshots/many"
EAST = "东区/记录.md"
WEST = "西区/记录.md"
RECEIPT = {"message_id": "one:user", "reply_id": "one:assistant", "task_id": "task_one",
           "events_url": "/tasks/task_one/events"}


def _put(root, path, content):
    dest = root / path
    dest.parent.mkdir(exist_ok=True, parents=True)
    dest.write_bytes(content if isinstance(content, bytes) else content.encode("utf-8"))
    return dest


def _device(tmp_path, monkeypatch):
    root = tmp_path.resolve() / "业务资料"
    _put(root, EAST, "海棠批次 正在等待\n" * 4 + "海棠批次 销量 45\n")
    _put(root, WEST, "交接备忘录\n" + "x" * 9100 + "\n海棠批次 销量 57\n")
    state = tmp_path / "state.json"
    device_cli._write_private_state(state, {
        "server": "http://127.0.0.1", "device_token": _TOKEN,
        "selections": [{"root": str(root), "alias": "资料", "directory_id": DIRECTORY}],
    })
    device_cli._remember_root(state, DIRECTORY, device_workspace.root_identity(root))
    monkeypatch.setattr(device_cli, "_user_token", lambda: ACTOR)
    monkeypatch.setattr(device_cli, "_question", lambda: QUESTION)
    monkeypatch.setattr(device_cli, "_interactive_stdin", lambda: False)
    return root, state


def _args(state, *options):
    return ["--state", str(state), "workspace", "ask-many", "--conversation", CONVERSATION, "--binding", BINDING,
            *options]


def _consent(root, *names):
    return ["--idempotency-key", KEY, *(value for path in names
                                       for value in ("--select", path, sha256((root / path).read_bytes()).hexdigest()))]


def _check():
    return {"conversation_id": CONVERSATION, "binding_id": BINDING, "project_id": "scope-project",
            "directory_id": DIRECTORY, "generation": 2, "expires_at": "2027-01-01T00:00:00Z"}


def test_preview_keeps_same_names_separate_and_never_transmits_candidates(tmp_path, monkeypatch, capsys):
    root, state = _device(tmp_path, monkeypatch)
    _put(root, "private/记录.md", "海棠批次 销量 91")
    _put(root, "secret.txt", "海棠批次 销量 99")
    _put(root, "凭据副本.md", "海棠批次 销量 77")
    _put(root, "南区/记录.md", "海棠批次 销量 65\n" + ACTOR)
    _put(root, "不匹配.md", "其他批次 销量")

    def respond(request):
        assert request.url.path == BASE + "/check"
        assert request.headers["Authorization"] == "Bearer " + _TOKEN
        assert request.headers["X-Dara-User-Authorization"] == "Bearer " + ACTOR
        assert "Idempotency-Key" not in request.headers
        assert json.loads(request.content) == {"conversation_id": CONVERSATION, "binding_id": BINDING}
        return httpx.Response(200, json=_check())

    _transport(monkeypatch, respond)
    assert device_cli.main(_args(state, "--preview")) == 0
    display = capsys.readouterr()
    result = json.loads(display.out)
    assert [item["relative_path"] for item in result["items"]] == [EAST, WEST]
    for item, rows, line in zip(result["items"], (45, 57), (5, 3), strict=True):
        raw = (root / item["relative_path"]).read_bytes()
        assert item["file_sha256"] == sha256(raw).hexdigest() and item["total_bytes"] == len(raw)
        assert item["preview"][0] == {"line": line, "text": f"海棠批次 销量 {rows}"}
    assert [item["required_pages"] for item in result["items"]] == [1, 3]
    assert "absolute" not in result and str(root) not in display.out and ACTOR not in display.out


@pytest.mark.parametrize("lost_stage", ["snapshot", "message"])
def test_lost_receipt_reuses_approved_bytes_without_rereading(tmp_path, monkeypatch, capsys, lost_stage):
    root, state = _device(tmp_path, monkeypatch)
    _put(root, "未选.md", "海棠批次 销量 53\nnot-shared-marker")
    selection = _consent(root, EAST, WEST)
    expected = {(root / name).relative_to(root).as_posix(): (root / name).read_bytes() for name in (EAST, WEST)}
    staged = None
    message_count = 0

    def respond(request):
        nonlocal staged, message_count
        assert request.headers["Idempotency-Key"] == KEY
        body = json.loads(request.content)
        if request.url.path == BASE + "/check":
            assert body == {"conversation_id": CONVERSATION, "binding_id": BINDING,
                            "question_sha256": sha256(QUESTION.encode()).hexdigest()}
            return httpx.Response(200, json=_check() | (staged or {}))
        if request.url.path == BASE:
            assert staged is None
            assert body["expected_generation"] == 2
            assert {source["relative_path"]: b64decode(source["content_base64"]) for source in body["sources"]} == expected
            staged = {"snapshot_id": SNAPSHOT, "sources": [
                {"relative_path": path, "file_sha256": sha256(raw).hexdigest(), "total_bytes": len(raw),
                 "snapshot_id": "snapshot_" + str(index) * 32}
                for index, (path, raw) in enumerate(expected.items())
            ]}
            if lost_stage == "snapshot":
                raise httpx.ReadTimeout("synthetic lost snapshot response")
            return httpx.Response(201, json=staged)
        assert request.url.path == f"/conversations/{CONVERSATION}/messages"
        assert request.headers["Authorization"] == "Bearer " + ACTOR
        assert body == {"mode": "text", "text": QUESTION, "workspace_snapshot_id": SNAPSHOT}
        message_count += 1
        if lost_stage == "message" and message_count == 1:
            raise httpx.ReadTimeout("synthetic lost message response")
        return httpx.Response(202, json=RECEIPT)

    _transport(monkeypatch, respond)
    assert device_cli.main(_args(state, *selection)) == 1
    lost = capsys.readouterr().err
    assert "--idempotency-key " + KEY in lost
    assert "2 of 3 matched files" in lost and "full text of each selected file" in lost
    (root / WEST).unlink()
    assert device_cli.main(_args(state, *selection)) == 0
    assert json.loads(capsys.readouterr().out) == RECEIPT
    assert message_count == (1 if lost_stage == "snapshot" else 2)
    assert device_cli.main(_args(state, *_consent(root, EAST))) == 1
    assert "different file selection" in capsys.readouterr().err


@pytest.mark.parametrize("interactive", [False, True])
def test_file_changed_after_approval_refuses_entire_submission(tmp_path, monkeypatch, capsys, interactive):
    root, state = _device(tmp_path, monkeypatch)

    def respond(request):
        assert request.url.path == BASE + "/check"
        return httpx.Response(200, json=_check())

    def change():
        _put(root, WEST, "海棠批次 销量 14\n")

    _transport(monkeypatch, respond)
    if interactive:
        monkeypatch.setattr(device_cli, "_interactive_stdin", lambda: True)
        monkeypatch.setattr(sys, "stdin", io.StringIO("1 2\n"))

        def confirm(prompt, *_args, **_kwargs):
            assert "full text" in prompt
            change()

        monkeypatch.setattr(device_cli, "_confirmed", confirm)
        args = _args(state)
    else:
        args = _args(state, *_consent(root, EAST, WEST))
        change()
    assert device_cli.main(args) == 1
    assert "changed" in capsys.readouterr().err


def test_exact_utf8_boundaries_can_exceed_rounded_page_count(tmp_path, monkeypatch, capsys):
    root, state = _device(tmp_path, monkeypatch)
    line = "海棠批次 销量 45\n".encode()
    split = line + b"x" * (4095 - len(line)) + "😀".encode() * 5120 + b"!"
    assert len(split) == 24 * 1024
    assert device_workspace.required_workspace_pages(split, 4096) == 7
    _put(root, EAST, split)
    _put(root, WEST, "海棠批次 销量 57\n" + "x" * 32)
    _put(root, "第三处.txt", "海棠批次 销量 62")
    calls = []

    def respond(request):
        calls.append(request.url.path)
        return httpx.Response(200, json=_check())

    _transport(monkeypatch, respond)
    assert device_cli.main(_args(state, *_consent(root, EAST, WEST, "第三处.txt"))) == 1
    assert "8 readable pages" in capsys.readouterr().err
    assert calls == [BASE + "/check"]


def test_turned_off_and_noninteractive_without_choices_never_read_local_files(tmp_path, monkeypatch, capsys):
    _, state = _device(tmp_path, monkeypatch)

    def no_read(*args, **kwargs):
        pytest.fail("disabled or unconfirmed operation tried reading the bound directory")

    monkeypatch.setattr(device_workspace, "find_workspace_sources", no_read)
    calls = []

    def respond(request):
        calls.append(request.url.path)
        return httpx.Response(404, json={})

    _transport(monkeypatch, respond)
    assert device_cli.main(_args(state)) == 1
    assert "explicitly approved" in capsys.readouterr().err
    assert not calls
    assert device_cli.main(_args(state, "--preview")) == 1
    assert "HTTP 404" in capsys.readouterr().err
    assert calls == [BASE + "/check"]


def test_search_limit_aborts_instead_of_showing_partial_local_results(tmp_path, monkeypatch, capsys):
    _, state = _device(tmp_path, monkeypatch)
    monkeypatch.setattr(device_workspace, "MAX_SCAN_BYTES", 4)
    _transport(monkeypatch, lambda request: httpx.Response(200, json=_check()))
    assert device_cli.main(_args(state, "--preview")) == 1
    output = capsys.readouterr()
    assert not output.out and "reached its byte limit" in output.err
