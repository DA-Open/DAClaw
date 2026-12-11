"""The foreground ask command keeps device evidence and user messaging separate."""

from hashlib import sha256
import io
import json
import os

import httpx
import pytest

from harness import device_cli, device_workspace

from .test_device_cli import _TOKEN, _transport


USER_TOKEN = "project-user-token-only-for-dialogue"
QUESTION = "交接记录里待复核的箱数是多少？"
ROOT_IDENTITY = "fixture-root-one"
DIRECTORY_ID = "dir_" + "a" * 32
PROJECT = "project_fixture"
CONVERSATION = "conv_fixture"
BINDING = "workspace_fixture"
OPERATION = "ask-fixture-once"
EVIDENCE_ID = "evidence_fixture"
CHECK = "/device/v1/workspace-evidence/check"
EVIDENCE = "/device/v1/workspace-evidence"
MESSAGE = f"/conversations/{CONVERSATION}/messages"
EXPIRY = "2027-01-01T00:00:00Z"
ACTIVE = {
    "binding_id": BINDING, "directory_id": DIRECTORY_ID, "project_id": PROJECT,
    "conversation_id": CONVERSATION, "generation": 2, "expires_at": EXPIRY,
}
RECEIPT = {
    "message_id": "msg_fixture:user", "reply_id": "msg_fixture:assistant",
    "task_id": "task_fixture", "events_url": "/tasks/task_fixture/events",
}
FRAGMENT = {"path": "班组/交接.txt", "file_sha256": "a" * 64, "start_line": 3, "end_line": 3, "text": "待复核 23 箱"}


@pytest.fixture
def device_state(tmp_path, monkeypatch):
    root = (tmp_path / "本机绝对目录").resolve()
    root.mkdir()
    state = tmp_path / "device.json"
    state.write_text(json.dumps({
        "server": "http://127.0.0.1",
        "device_token": _TOKEN,
        "selections": [{"root": str(root), "alias": "交接资料", "directory_id": DIRECTORY_ID}],
    }, ensure_ascii=False), encoding="utf-8")
    if os.name == "posix":
        state.chmod(0o600)
    device_cli._remember_root(state, DIRECTORY_ID, ROOT_IDENTITY)
    monkeypatch.setenv("DARA_DEVICE_USER_TOKEN", USER_TOKEN)
    monkeypatch.setattr(device_cli.sys, "stdin", io.StringIO("  " + QUESTION + " \n"))
    return state, root


def ask(state, *extra):
    return device_cli.main(["--state", str(state), "ask", "--conversation", CONVERSATION,
                            "--binding", BINDING, "--idempotency-key", OPERATION, *extra])


def test_one_question_uses_independent_credentials_and_reuses_the_same_operation_key(
    device_state, monkeypatch, capsys,
):
    state, root = device_state
    before = state.read_bytes()
    steps = []

    def find_evidence(path, question, *, expected_root_identity):
        assert path == root
        assert question == QUESTION and expected_root_identity == ROOT_IDENTITY
        assert steps[-1] == CHECK
        steps.append("read")
        return [FRAGMENT]

    monkeypatch.setattr(device_workspace, "find_evidence", find_evidence)

    def handle(request):
        suffix = request.url.path
        steps.append(suffix)
        assert request.method == "POST"
        assert _TOKEN.encode() not in request.content
        assert USER_TOKEN.encode() not in request.content
        body = json.loads(request.content)
        assert str(root) not in json.dumps(body, ensure_ascii=False)
        target = {"binding_id": BINDING, "conversation_id": CONVERSATION}
        if suffix == CHECK:
            assert request.headers["Authorization"] == "Bearer " + _TOKEN
            assert request.headers["Idempotency-Key"] == OPERATION
            assert body == target | {"question_sha256": sha256(QUESTION.encode()).hexdigest()}
            return httpx.Response(200, json=ACTIVE)
        assert request.headers["Idempotency-Key"] == OPERATION
        if suffix == EVIDENCE:
            assert request.headers["Authorization"] == "Bearer " + _TOKEN
            assert body == target | {
                "expected_generation": 2, "question_sha256": sha256(QUESTION.encode()).hexdigest(),
                "fragments": [FRAGMENT],
            }
            return httpx.Response(201, json={"evidence_id": EVIDENCE_ID, "expires_at": EXPIRY})
        assert suffix == MESSAGE and request.headers["Authorization"] == "Bearer " + USER_TOKEN
        assert body == {"text": QUESTION, "mode": "text", "workspace_evidence_id": EVIDENCE_ID}
        return httpx.Response(202, json=RECEIPT | {"undisclosed": FRAGMENT | {"token": USER_TOKEN}})

    _transport(monkeypatch, handle)
    for _ in range(2):
        monkeypatch.setattr(device_cli.sys, "stdin", io.StringIO("  " + QUESTION + " \n"))
        assert ask(state) == 0
        captured = capsys.readouterr()
        assert json.loads(captured.out) == RECEIPT
        assert not captured.err
    assert steps == [CHECK, "read", EVIDENCE, MESSAGE] * 2
    assert state.read_bytes() == before


@pytest.mark.parametrize("failure", [
    "offline", "revoked", "wrong_conversation", "unknown_directory", "no_match", "changed_root", "over_limit",
])
def test_ask_does_not_upload_or_queue_without_authorized_local_evidence(device_state, monkeypatch, capsys, failure):
    state, root = device_state
    calls = []
    local_reads = []

    def handle(request):
        calls.append(request.url.path)
        assert request.url.path == CHECK
        if failure == "offline":
            raise httpx.ConnectError("do not print " + _TOKEN, request=request)
        if failure == "revoked":
            return httpx.Response(404, text=USER_TOKEN)
        reply = ACTIVE.copy()
        if failure == "wrong_conversation":
            reply["conversation_id"] = "conv_other"
        if failure == "unknown_directory":
            reply["directory_id"] = "dir_" + "b" * 32
        return httpx.Response(200, json=reply)

    def find_evidence(path, question, *, expected_root_identity):
        local_reads.append((path, question, expected_root_identity))
        if failure == "changed_root":
            raise device_workspace.WorkspaceReadError("The selected local directory has changed. Confirm a new binding.")
        if failure == "over_limit":
            raise device_workspace.WorkspaceReadError("Local workspace search reached its byte limit.")
        return []

    _transport(monkeypatch, handle)
    monkeypatch.setattr(device_workspace, "find_evidence", find_evidence)
    assert ask(state) == 1
    assert calls == [CHECK]
    assert local_reads == (
        [(root, QUESTION, ROOT_IDENTITY)] if failure in {"no_match", "changed_root", "over_limit"} else []
    )
    captured = capsys.readouterr()
    assert not captured.out
    assert _TOKEN not in captured.err and USER_TOKEN not in captured.err and str(root) not in captured.err
    if failure == "no_match":
        assert "No matching local text" in captured.err
    if failure == "over_limit":
        assert "reached its byte limit" in captured.err


def test_old_selection_requires_local_confirmation_and_retains_its_directory_id(device_state, monkeypatch, capsys):
    state, root = device_state
    device_cli._root_path(state, DIRECTORY_ID).unlink()
    calls = []
    root_id = ROOT_IDENTITY

    def handle(request):
        calls.append(request.url.path)
        if request.url.path == CHECK:
            return httpx.Response(200, json=ACTIVE)
        assert request.url.path == "/device/v1/directories"
        payload = json.loads(request.content)
        assert set(payload) == {"directory_id", "alias"}
        return httpx.Response(201, json=payload | {
            "id": BINDING, "device_id": "device_fixture", "project_id": PROJECT,
            "generation": 2, "status": "active", "expires_at": EXPIRY,
        })

    def no_read(*args, **kwargs):
        pytest.fail("an unconfirmed legacy directory was read")

    _transport(monkeypatch, handle)
    monkeypatch.setattr(device_workspace, "find_evidence", no_read)
    monkeypatch.setattr(device_workspace, "root_identity", lambda selected: root_id)
    assert ask(state) == 1
    assert "Run register once" in capsys.readouterr().err
    assert calls == [CHECK]

    args = ["--state", str(state), "register", str(root), "--alias", "交接资料"]
    assert device_cli.main(args) == 0
    assert json.loads(capsys.readouterr().out)["directory_id"] == DIRECTORY_ID
    persisted = json.loads(state.read_bytes())["selections"]
    assert persisted == [{"root": str(root), "alias": "交接资料", "directory_id": DIRECTORY_ID}]
    assert device_cli._load_root(state, DIRECTORY_ID) == ROOT_IDENTITY
    root_id = "fixture-root-replaced"
    assert device_cli.main(args) == 0
    assert json.loads(capsys.readouterr().out)["directory_id"] == DIRECTORY_ID
    assert calls == [CHECK, "/device/v1/directories", "/device/v1/directories"]
    assert json.loads(state.read_bytes())["selections"] == persisted
    assert device_cli._load_root(state, DIRECTORY_ID) == ROOT_IDENTITY
    assert device_cli.main(args + ["--new-selection"]) == 0
    new_id = json.loads(capsys.readouterr().out)["directory_id"]
    assert new_id != DIRECTORY_ID and device_cli._load_root(state, new_id) == root_id


def test_inline_candidate_is_migrated_to_a_separate_pin_without_repairing_the_device(device_state, monkeypatch, capsys):
    state, root = device_state
    device_cli._root_path(state, DIRECTORY_ID).unlink()
    values = json.loads(state.read_bytes())
    values["selections"][0]["root_identity"] = ROOT_IDENTITY
    state.write_text(json.dumps(values, ensure_ascii=False), encoding="utf-8")

    def handle(request):
        assert request.method == "GET" and request.url.path == "/device/v1/status"
        assert request.headers["Authorization"] == "Bearer " + _TOKEN
        return httpx.Response(200, json={"device": {
            "id": "device_fixture", "name": "Sample", "project_id": PROJECT, "generation": 1,
            "status": "active", "expires_at": EXPIRY,
        }})

    _transport(monkeypatch, handle)
    assert device_cli.main(["--state", str(state), "status"]) == 0
    assert json.loads(capsys.readouterr().out)["id"] == "device_fixture"
    del values["selections"][0]["root_identity"]
    assert json.loads(state.read_bytes()) == values
    assert device_cli._load_root(state, DIRECTORY_ID) == ROOT_IDENTITY


def test_read_perimeter_does_not_limit_directory_registration(device_state, monkeypatch, capsys):
    state, root = device_state
    device_cli._root_path(state, DIRECTORY_ID).unlink()
    calls = []

    def handle(request):
        calls.append(request.url.path)
        if request.url.path == CHECK:
            return httpx.Response(200, json=ACTIVE)
        assert request.url.path == "/device/v1/directories"
        return httpx.Response(201, json=json.loads(request.content) | {
            "id": BINDING, "device_id": "device_fixture", "project_id": PROJECT,
            "generation": 2, "status": "active", "expires_at": EXPIRY,
        })

    def unavailable(_):
        raise device_workspace.WorkspaceReadError("The selected local directory is unavailable.")

    _transport(monkeypatch, handle)
    monkeypatch.setattr(device_workspace, "root_identity", unavailable)
    args = ["--state", str(state), "register", str(root), "--alias", "交接资料"]
    assert device_cli.main(args) == 0
    assert json.loads(capsys.readouterr().out)["directory_id"] == DIRECTORY_ID
    assert device_cli._load_root(state, DIRECTORY_ID) is None
    assert ask(state) == 1
    cap = capsys.readouterr()
    assert not cap.out and "Only supported local roots can be read" in cap.err
    assert calls == ["/device/v1/directories", CHECK]


@pytest.mark.parametrize("root_replaced", [False, True])
def test_ask_reuses_evidence_after_a_lost_message_response(device_state, monkeypatch, capsys, root_replaced):
    state, root = device_state
    edited = root / "changed.txt"
    edited.write_text(FRAGMENT["text"], encoding="utf-8")
    calls = []
    selected_bytes = []
    staged = False

    def find_evidence(path, question, *, expected_root_identity):
        assert not staged, "a replay reopened source content"
        assert path == root and question == QUESTION and expected_root_identity == ROOT_IDENTITY
        selected_bytes.append(edited.read_bytes())
        return [FRAGMENT]

    monkeypatch.setattr(device_workspace, "find_evidence", find_evidence)
    monkeypatch.setattr(device_workspace, "root_identity", lambda _: "new-root" if root_replaced else ROOT_IDENTITY)

    def handle(request):
        nonlocal staged
        calls.append(request.url.path)
        if request.url.path == CHECK:
            return httpx.Response(200, json=ACTIVE | ({"evidence_id": EVIDENCE_ID} if staged else {}))
        if request.url.path == EVIDENCE:
            staged = True
            return httpx.Response(201, json={"evidence_id": EVIDENCE_ID, "expires_at": EXPIRY})
        assert request.url.path == MESSAGE
        assert request.headers["Idempotency-Key"] == OPERATION
        if calls.count(MESSAGE) == 1:
            raise httpx.ReadTimeout(str(root) + USER_TOKEN, request=request)
        assert json.loads(request.content)["workspace_evidence_id"] == EVIDENCE_ID
        return httpx.Response(202, json=RECEIPT)

    _transport(monkeypatch, handle)
    assert ask(state) == 1
    captured = capsys.readouterr()
    assert not captured.out and f"--idempotency-key {OPERATION}" in captured.err
    assert _TOKEN not in captured.err and USER_TOKEN not in captured.err and str(root) not in captured.err
    assert calls == [CHECK, EVIDENCE, MESSAGE]
    edited.write_text("新版本 41 箱", encoding="utf-8")
    monkeypatch.setattr(device_cli.sys, "stdin", io.StringIO(QUESTION + "\n"))
    assert ask(state) == int(root_replaced)
    assert selected_bytes == [FRAGMENT["text"].encode()]
    captured = capsys.readouterr()
    if root_replaced:
        assert calls == [CHECK, EVIDENCE, MESSAGE, CHECK]
        assert "directory has changed" in captured.err and not captured.out
    else:
        assert calls == [CHECK, EVIDENCE, MESSAGE, CHECK, MESSAGE]
        assert json.loads(captured.out) == RECEIPT and not captured.err
