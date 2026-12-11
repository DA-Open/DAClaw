"""Review the server-owned question before reading or submitting local excerpts."""

import io
import json

import httpx
import pytest

from harness import device_cli, device_workspace

from .test_device_cli import _TOKEN, _transport
from .test_h3b1_cli import ACTIVE, EVIDENCE_ID, FRAGMENT, QUESTION, RECEIPT, ROOT_IDENTITY, USER_TOKEN, device_state


WAIT_ID = "msg_fixture"
DETAIL = "/device/v1/workspace-waits/detail"
SUBMIT = "/device/v1/workspace-waits/submit"
WAIT = {"id": WAIT_ID, "status": "waiting_local", "expires_at": ACTIVE["expires_at"],
        "binding_id": ACTIVE["binding_id"], "alias": "交接资料"}
PENDING = RECEIPT | {"task_id": None, "events_url": None, "workspace_wait": WAIT}
DELIVERED = RECEIPT | {"workspace_wait": WAIT | {"status": "submitted"}}
TARGET = {key: ACTIVE[key] for key in ("binding_id", "directory_id", "project_id", "conversation_id")} | {
    "project_name": "合成项目", "conversation_title": "原会话", "alias": "交接资料", "question": QUESTION,
}


def _resume(state, *options):
    return device_cli.main(["--state", str(state), "resume-wait", "--wait", WAIT_ID, *options])


def test_resume_uses_original_question_and_two_credentials_without_extra_message(device_state, monkeypatch, capsys):
    state, root = device_state
    steps = []
    sent = False

    def local(path, question, *, expected_root_identity):
        assert path == root and question == QUESTION and expected_root_identity == ROOT_IDENTITY
        assert steps == [DETAIL]
        steps.append("read")
        return [FRAGMENT]

    def handle(request):
        nonlocal sent
        steps.append(request.url.path)
        assert request.headers["Authorization"] == "Bearer " + _TOKEN
        assert request.headers["X-Dara-User-Authorization"] == "Bearer " + USER_TOKEN
        body = json.loads(request.content)
        if request.url.path == DETAIL:
            assert body == {"wait_id": WAIT_ID}
            return httpx.Response(200, json=TARGET | {"receipt": DELIVERED if sent else PENDING})
        assert request.url.path == SUBMIT and body == {"wait_id": WAIT_ID, "fragments": [FRAGMENT]}
        sent = True
        return httpx.Response(200, json=DELIVERED)

    _transport(monkeypatch, handle)
    monkeypatch.setattr(device_workspace, "find_evidence", local)
    before = state.read_bytes()
    for _ in range(2):
        assert _resume(state, "--confirm") == 0
        result = capsys.readouterr()
        assert json.loads(result.out) == DELIVERED
        assert all(secret not in result.out + result.err for secret in (
            USER_TOKEN, _TOKEN, str(root), FRAGMENT["text"], EVIDENCE_ID,
        ))
    assert steps == [DETAIL, "read", SUBMIT, DETAIL] and state.read_bytes() == before


@pytest.mark.parametrize("responses,local_reads", [("n\n", 0), ("y\nn\n", 1)])
def test_interactive_resume_can_decline_before_reading_or_before_sending(
    device_state, monkeypatch, capsys, responses, local_reads,
):
    state, _ = device_state
    steps = []

    class Terminal(io.StringIO):
        def isatty(self):
            return True

    monkeypatch.setattr(device_cli.sys, "stdin", Terminal(responses))
    monkeypatch.setattr(device_cli, "_interactive_stdin", lambda: True)
    monkeypatch.setattr(device_cli, "_secret_input", lambda _: USER_TOKEN)

    def handle(request):
        assert request.url.path == DETAIL
        steps.append(DETAIL)
        return httpx.Response(200, json=TARGET | {"receipt": PENDING})

    def local(*args, **kwargs):
        steps.append("read")
        return [FRAGMENT]

    _transport(monkeypatch, handle)
    monkeypatch.setattr(device_workspace, "find_evidence", local)
    assert _resume(state) == 1
    result = capsys.readouterr()
    assert not result.out and QUESTION in result.err and "original question is still waiting" in result.err
    assert steps == [DETAIL] + ["read"] * local_reads
