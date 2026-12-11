"""H3b-0 device CLI keeps local roots and credentials out of public output."""

from __future__ import annotations

import io
import json
import os
import stat

import httpx
import pytest

from harness import device_cli


_PAIR = "dara-pair-" + "A" * 43
_TOKEN = "dara-device-" + "B" * 43
_DEVICE = {
    "id": "device_fixture", "name": "QA device", "project_id": "project_fixture",
    "generation": 1, "status": "active", "expires_at": "2027-01-01T00:00:00Z",
}


def _transport(monkeypatch, handle):
    client = httpx.Client

    def fixture_client(**options):
        assert options["verify"] is True
        assert options["follow_redirects"] is False
        assert options["trust_env"] is False
        return client(transport=httpx.MockTransport(handle), **options)

    monkeypatch.setattr(device_cli.httpx, "Client", fixture_client)


def test_device_cli_pairs_and_reuses_local_selection_after_lost_response(tmp_path, monkeypatch, capsys):
    root = tmp_path / "合成资料"
    root.mkdir()
    state_path = tmp_path / "private" / "state.json"
    state_arg = ["--state", str(state_path)]
    declarations = []

    def handle(request):
        assert request.url.host == "127.0.0.1"
        assert request.url.path.startswith("/api/harness")
        suffix = request.url.path.removeprefix("/api/harness")
        if suffix == "/device/v1/pair":
            assert request.method == "POST"
            assert request.headers["Authorization"] == "Bearer " + _PAIR
            assert request.content == b""
            return httpx.Response(201, json={"device": _DEVICE, "device_token": _TOKEN})
        assert request.headers["Authorization"] == "Bearer " + _TOKEN
        if suffix == "/device/v1/status":
            assert request.method == "GET"
            return httpx.Response(200, json={"device": _DEVICE})
        assert suffix == "/device/v1/directories" and request.method == "POST"
        body = json.loads(request.content)
        assert set(body) == {"directory_id", "alias"} and body["alias"] == "Fixture"
        persisted = json.loads(state_path.read_text(encoding="utf-8"))
        assert persisted["selections"][-1]["root"] == str(root.resolve())
        declarations.append(body)
        if len(declarations) == 1:
            raise httpx.ReadTimeout("lost response contains " + _TOKEN, request=request)
        return httpx.Response(201, json={
            "id": "workspace_fixture", "directory_id": body["directory_id"], "alias": body["alias"],
            "device_id": _DEVICE["id"], "project_id": _DEVICE["project_id"], "generation": 1,
            "status": "pending", "expires_at": "2027-01-01T00:00:00Z",
        })

    _transport(monkeypatch, handle)
    monkeypatch.setattr(device_cli.sys, "stdin", io.StringIO(_PAIR + "\n"))
    assert device_cli.main(state_arg + ["pair", "--server", "http://127.0.0.1:8765/api/harness/"]) == 0
    assert json.loads(capsys.readouterr().out) == _DEVICE
    if os.name == "posix":
        assert stat.S_IMODE(state_path.stat().st_mode) == 0o600
    assert device_cli.main(state_arg + ["status"]) == 0
    assert json.loads(capsys.readouterr().out) == _DEVICE

    args = state_arg + ["register", str(root), "--alias", "Fixture"]
    assert device_cli.main(args) == 1
    failed = capsys.readouterr()
    assert _PAIR not in failed.err and _TOKEN not in failed.err and not failed.out
    assert device_cli.main(args) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "pending"
    assert declarations[0] == declarations[1]
    assert device_cli.main(args + ["--new-selection"]) == 0
    succeeded = capsys.readouterr()
    assert _PAIR not in succeeded.out and _TOKEN not in succeeded.out and str(root) not in succeeded.out
    assert declarations[2]["directory_id"] != declarations[1]["directory_id"]
    assert [path for path in state_path.parent.iterdir() if path.is_file()] == [state_path]
    assert all(set(selection) == {"root", "alias", "directory_id"}
               for selection in json.loads(state_path.read_bytes())["selections"])

    persisted = state_path.read_bytes()
    new_code = io.StringIO(_PAIR + "\n")
    monkeypatch.setattr(device_cli.sys, "stdin", new_code)
    assert device_cli.main(state_arg + ["pair", "--server", "http://127.0.0.1:8765"]) == 1
    captured = capsys.readouterr()
    assert "new --state file" in captured.err and not captured.out
    assert new_code.tell() == 0
    assert state_path.read_bytes() == persisted


@pytest.mark.parametrize("alias", ["  ", "---", "Folder (copy)", "x" * 81, "C:\\Fixture", _TOKEN])
def test_device_cli_rejects_invalid_alias_before_writing_or_sending(alias, tmp_path, monkeypatch, capsys):
    state_path = tmp_path / "state.json"
    state_path.write_text(json.dumps({
        "server": "http://127.0.0.1", "device_token": _TOKEN, "selections": [],
    }), encoding="utf-8")
    if os.name == "posix":
        state_path.chmod(0o600)
    persisted = state_path.read_bytes()

    def unexpected_request(_):
        pytest.fail("invalid alias reached the server")

    _transport(monkeypatch, unexpected_request)
    assert device_cli.main(["--state", str(state_path), "register", str(tmp_path), "--alias=" + alias]) == 1
    captured = capsys.readouterr()
    assert "Use a label" in captured.err and _TOKEN not in captured.err and not captured.out
    assert state_path.read_bytes() == persisted


@pytest.mark.parametrize("url", [
    "http://localhost:8000", "http://example.test", "http://10.0.0.1:8800", "https://user:secret@example.test",
    "https://example.test/path?token=secret", "https://example.test/#secret", "https://example.test\\" + "secret",
])
def test_device_cli_rejects_non_loopback_cleartext_and_credentials_in_url(url):
    with pytest.raises(device_cli.DeviceError, match="verified HTTPS"):
        device_cli._server_url(url)


def test_device_cli_does_not_follow_redirects_or_print_reflected_credentials(tmp_path, monkeypatch, capsys):
    seen = []

    def handle(request):
        seen.append(str(request.url))
        if len(seen) == 1:
            return httpx.Response(307, headers={"Location": "https://unrelated.example/" + _PAIR}, text=_PAIR)
        return httpx.Response(201, json={
            "device": _DEVICE | {"name": "unexpected " + _TOKEN}, "device_token": _TOKEN,
        })

    _transport(monkeypatch, handle)
    target = tmp_path / "state.json"
    args = ["--state", str(target), "pair", "--server", "https://backend.example/api/harness"]
    for _ in range(2):
        monkeypatch.setattr(device_cli.sys, "stdin", io.StringIO(_PAIR + "\n"))
        assert device_cli.main(args) == 1
        captured = capsys.readouterr()
        assert not captured.out and _PAIR not in captured.err and _TOKEN not in captured.err
        assert not target.exists()
    assert seen == ["https://backend.example/api/harness/device/v1/pair"] * 2
