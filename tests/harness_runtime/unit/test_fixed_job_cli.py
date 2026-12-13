"""Local fixed-job preview, P2 selection reuse, and HTTP recovery."""

from hashlib import sha256
import json
import os

import httpx

from harness import device_cli
from harness.device_workspace import root_identity

from .test_device_cli import _TOKEN, _transport


PROJECT = "project_" + "a" * 32
SOURCE = "source_" + "b" * 32
WORKSPACE = "workspace_" + "c" * 32
DIRECTORY = "dir_" + "d" * 32
CONVERSATION = "conv_" + "e" * 32
SYNC = "sync_" + "f" * 32
KEY = "warehouse-count"
ACTOR = "synthetic-project-user-bearer"
INPUT = b"\xef\xbb\xbf" + "仓库,备注\r\n007,hidden-comment\r\n7,discard\r\n007,private\r\n,blank\r\n".encode()


def _setup(tmp_path, monkeypatch, contents=INPUT):
    state_path = tmp_path / "state.json"
    root = tmp_path / "selected-directory"
    root.mkdir()
    table = root / "private-local-filename.csv"
    table.write_bytes(contents)
    device_cli._write_private_state(state_path, {
        "server": "http://127.0.0.1", "device_token": _TOKEN,
        "selections": [{"root": str(root), "alias": "Selected", "directory_id": DIRECTORY}],
    })
    identity = root_identity(root)
    device_cli._remember_root(state_path, DIRECTORY, identity)
    binding = device_cli._TableBinding(
        project=PROJECT, source=SOURCE, workspace=WORKSPACE, selection_id="selection_" + "1" * 32,
        directory_id=DIRECTORY, filename=str(table), parent_identity=identity,
        initial_revision=1, sync_id=SYNC, revision=13, sha256=sha256(contents).hexdigest(),
    )
    with device_cli._sync_state(state_path, SOURCE) as file:
        device_cli._write_private_state(file, binding.model_dump())
    monkeypatch.setattr(device_cli, "_user_token", lambda: ACTOR)
    return state_path, table, binding


def _args(path, action, *items):
    return ["--state", str(path), "fixed-job", action, "--conversation", CONVERSATION, "--source", SOURCE,
            "--idempotency-key", KEY, *items]


def _check(binding):
    return {"conversation_id": CONVERSATION, "sync_id": SYNC, "source_id": SOURCE, "project_id": PROJECT,
            "recipe": "column_counts@1", "revision": binding.revision, "sha256": binding.sha256,
            "expires_at": "2027-01-01T00:00:00Z"}


def test_lost_submit_reuses_original_job_without_rereading_or_locking_the_p2_table(tmp_path, monkeypatch, capsys):
    path, table, binding = _setup(tmp_path, monkeypatch)
    submitted = []
    receipt = None

    def respond(request):
        nonlocal receipt
        prefix = "/device/v1/fixed-jobs/"
        if request.url.path == "/dialogue/skills":
            return httpx.Response(200, json={"device_fixed_jobs": 1})
        assert request.method == "POST" and request.url.path.startswith(prefix)
        assert request.headers["Authorization"] == "Bearer " + _TOKEN
        assert request.headers["X-Dara-User-Authorization"] == "Bearer " + ACTOR
        body = json.loads(request.content)
        target = {"conversation_id": CONVERSATION, "sync_id": SYNC}
        operation = request.url.path.removeprefix(prefix)
        if operation == "check":
            assert body == target and "Idempotency-Key" not in request.headers
            return httpx.Response(200, json=_check(binding))
        assert request.headers["Idempotency-Key"] == KEY
        if operation == "submit":
            display = capsys.readouterr()
            assert "Computed locally" in display.err and "007" in display.err and '"value":"7"' in display.err
            assert all(value not in display.err for value in (ACTOR, _TOKEN, table.name, "hidden-comment"))
            submitted.append(body)
            assert body == target | {
                "recipe": "column_counts@1", "revision": binding.revision, "sha256": binding.sha256, "column": "仓库",
                "result": {"total_rows": 4, "groups": [
                    {"value": None, "count": 1}, {"value": "007", "count": 2}, {"value": "7", "count": 1},
                ]},
            }
            receipt = {
                "task_id": "task_fixture", "message_id": "entry_fixture:user", "reply_id": "entry_fixture:assistant",
                "events_url": "/tasks/task_fixture/events", "conversation_id": CONVERSATION, "source_id": SOURCE,
                "recipe": "column_counts@1", "column": "仓库", "revision": binding.revision, "sha256": binding.sha256,
                "status": "queued", "verified": False, "published": False, "available": False, "output_source_id": None,
                "output_revision": None, "total_rows": 4, "group_count": 3,
            }
            raise httpx.ReadTimeout("synthetic lost submit receipt", request=request)
        assert operation == "status" and body == target and receipt is not None
        return httpx.Response(200, json=receipt)

    _transport(monkeypatch, respond)
    with device_cli._sync_state(path, SOURCE):
        assert device_cli.main(_args(path, "run", "--column", "仓库", "--confirm")) == 1
        assert "same operation key" in capsys.readouterr().err
        table.unlink()
        assert device_cli.main(_args(path, "status")) == 0
        assert json.loads(capsys.readouterr().out) == receipt
        receipt.update(status="succeeded", verified=True, published=True, available=True,
                       output_source_id="source_" + "2" * 32, output_revision=14)
        assert device_cli.main(_args(path, "status")) == 0
        assert json.loads(capsys.readouterr().out) == receipt
    assert len(submitted) == 1


def test_local_file_edited_while_preview_is_open_is_never_sent(tmp_path, monkeypatch, capsys):
    path, table, binding = _setup(tmp_path, monkeypatch)

    def respond(request):
        if request.url.path == "/dialogue/skills":
            return httpx.Response(200, json={"device_fixed_jobs": 1})
        assert request.url.path == "/device/v1/fixed-jobs/check"
        return httpx.Response(200, json=_check(binding))

    def edit_and_confirm(_prompt, confirmed, **_):
        assert not confirmed
        assert "007" in capsys.readouterr().err
        table.write_bytes(INPUT.replace(b"007", b"019"))

    monkeypatch.setattr(device_cli, "_interactive_stdin", lambda: True)
    monkeypatch.setattr(device_cli, "_confirmed", edit_and_confirm)
    _transport(monkeypatch, respond)
    assert device_cli.main(_args(path, "run", "--column", "仓库")) == 1
    assert "changed during confirmation" in capsys.readouterr().err
    assert b"019" in table.read_bytes()


def test_closed_capability_does_not_check_or_read_the_local_table(tmp_path, monkeypatch, capsys):
    path, table, _ = _setup(tmp_path, monkeypatch)
    table.unlink()

    def respond(request):
        assert request.url.path == "/dialogue/skills"
        return httpx.Response(200, json={"table_sync": 1})

    _transport(monkeypatch, respond)
    assert device_cli.main(_args(path, "run", "--column", "仓库", "--confirm")) == 1
    assert "not enabled" in capsys.readouterr().err


def test_sync_can_replace_private_state_while_fixed_job_reads_its_prior_value(tmp_path, monkeypatch):
    path, _, binding = _setup(tmp_path, monkeypatch)
    pauses = []
    with device_cli._sync_state(path, SOURCE) as file:
        reader = file.open("rb")
        try:
            def finish_read(delay):
                pauses.append(delay)
                assert json.load(reader)["revision"] == 13
                reader.close()

            monkeypatch.setattr(device_cli, "sleep", finish_read)
            device_cli._save_table(file, binding.model_copy(update={"revision": 14}))
            assert device_cli._saved_table(file).revision == 14
            if os.name == "nt":
                assert len(pauses) == 1
            else:
                assert not pauses and json.load(reader)["revision"] == 13
        finally:
            reader.close()
