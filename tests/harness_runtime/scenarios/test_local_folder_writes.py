"""Windows write operations through the same project HTTP entry as the browser."""

from dataclasses import replace
import os
import subprocess
import sys

import httpx
import pytest

from harness.api.app import create_app
from harness.contracts import utcnow
from scripts.harness.remote_folder_bridge import create_bridge

from ..fakes import ACTOR, Clock
from ..unit.test_repositories import repos
from .folder_bridge_fixture import Chooser, Wire, bound_socket
from .test_h3b_devices import _system
from .test_local_folder_bridge import _connect
from .test_local_folder_tree import _create_folder, _socket_server, _tree_path
from .test_local_session_bridge import SESSION, _json_ok
from .test_remote_local_folder_bridge import browser, build_files, credentials, listening


pytestmark = pytest.mark.asyncio
ORIGINAL = "\ufeff旧记录\r\n".encode()
EDIT = "\ufeff新记录\r\n"


def _read_other(path):
    return subprocess.check_output([
        sys.executable, "-I", "-c", "import pathlib,sys;sys.stdout.buffer.write(pathlib.Path(sys.argv[1]).read_bytes())",
        str(path),
    ])


_INTERRUPT = """
import os, sys
from pathlib import Path
from harness import device_workspace_writes as lib
from harness.device_workspace import root_identity
root, state, binding, generation, name = sys.argv[1:]
root = Path(root)
scope = lib.WriteScope(root, root_identity(root), binding, int(generation))
writer = lib.WorkspaceWrites(Path(state), enabled=True)
expected = writer.inspect(scope, name).version
native = lib._win.rename
def interrupt(*args):
    native(*args)
    os._exit(71)
lib._win.rename = interrupt
writer.execute(scope, "interrupted", lib.WriteIntent("replace_text", name, expected, content=b"unfinished"),
               authorize=lambda: True)
os._exit(72)
"""


async def _mutation(api, route, key, **payload):
    return await api.post(route + "/writes/operations", headers={"Idempotency-Key": key}, json=payload)


async def test_old_web_route_remains_read_only_by_default(repos, tmp_path, monkeypatch):
    monkeypatch.delenv("DARA_ENABLE_LOCAL_FOLDER_WRITES", raising=False)
    root = tmp_path / "本地项目"
    root.mkdir()
    (root / "记录.md").write_bytes(ORIGINAL)
    system = _system(tmp_path, repos, Clock(utcnow()))
    async with system.lifespan(), _socket_server(system, tmp_path, root) as (owner, _, _):
        await _connect(owner)
        route = _tree_path(await _create_folder(owner, "default"))
        assert "can_request_write" not in await _json_ok(owner.get(route))
        assert (await owner.get(route + "/writes")).status_code == 404
        preview = await _json_ok(owner.get(route + "/preview", params={"path": "记录.md"}))
        assert preview["text"] == ORIGINAL.decode("utf-8-sig")
        assert not (tmp_path / "paired" / "original-file-operations").exists()


@pytest.mark.windows_ntfs
@pytest.mark.skipif(os.name != "nt", reason="requires native NTFS writes")
async def test_project_write_workflow_lease_peer_expiry_and_lost_receipt(repos, tmp_path, monkeypatch):
    monkeypatch.setenv("DARA_ENABLE_LOCAL_FOLDER_WRITES", "1")
    root = tmp_path / "本地项目"
    root.mkdir()
    path = root / "记录.md"
    path.write_bytes(ORIGINAL)
    clock = Clock(utcnow())
    system = _system(tmp_path, repos, clock)
    async with system.lifespan(), _socket_server(system, tmp_path, root) as (owner, peer, wire):
        await _connect(owner)
        project = await _create_folder(owner, "write")
        route = _tree_path(project)
        assert (await _json_ok(owner.get(route)))["can_request_write"] is True
        assert (await _json_ok(owner.get(route + "/writes")))["permission"] == "read_only"
        assert (await peer.get(route + "/writes")).status_code == 404
        assert (await owner.post(route + "/writes/access", json={"confirm": True},
                                 headers={"Origin": "http://127.0.0.1:1"})).status_code == 404
        version = (await _json_ok(owner.get(route + "/preview", params={"path": path.name})))["version"]
        intent = {"kind": "replace_text", "path": path.name, "expected_version": version, "text": EDIT}
        assert (await _mutation(owner, route, "no-access", confirm=True, **intent)).status_code == 409
        assert (await _json_ok(owner.post(route + "/writes/access", json={"confirm": True})))["expires_at"]
        assert (await _mutation(owner, route, "denied", confirm=False, **intent)).status_code == 400
        assert _read_other(path) == ORIGINAL
        wire.drop_once.add(("POST", route + "/writes/operations"))
        with pytest.raises(httpx.RemoteProtocolError):
            await _mutation(owner, route, "lost", confirm=True, **intent)
        assert _read_other(path) == EDIT.encode()
        receipt = await _json_ok(owner.get(route + "/writes/operations/lost"))
        assert receipt["status"] == "applied"
        assert await _json_ok(_mutation(owner, route, "lost", confirm=True, **intent)) == receipt
        mismatched = await _json_ok(_mutation(owner, route, "lost", confirm=True, **(intent | {"text": "other"})))
        assert mismatched["reason"] == "idempotency_mismatch"
        undone = await _json_ok(_mutation(owner, route, "undo", confirm=True, kind="undo", previous_id="lost"))
        assert undone["status"] == "applied"
        assert _read_other(path) == ORIGINAL
        assert (await _json_ok(_mutation(owner, route, "new-dir", confirm=True, kind="mkdir",
                                        path="复核")))["status"] == "applied"
        assert (await _json_ok(_mutation(owner, route, "new-file", confirm=True, kind="create_text",
                                        path="复核/另存.md", text=EDIT)))["status"] == "applied"
        assert _read_other(root / "复核" / "另存.md") == EDIT.encode()
        clock.advance(601)
        assert (await _json_ok(owner.get(route + "/writes")))["permission"] == "read_only"
        assert (await _mutation(owner, route, "expired", confirm=True, kind="mkdir", path="不应建")).status_code == 409
        assert not (root / "不应建").exists()
        await _json_ok(owner.post(route + "/writes/access", json={"confirm": True}))
        await _json_ok(owner.delete(SESSION))
        await _connect(owner, explicit=True)
        assert (await _json_ok(owner.get(route + "/writes")))["permission"] == "read_only"
        assert (await _json_ok(owner.get(route + "/writes/operations/lost")))["status"] == "applied"
        assert (await _json_ok(owner.get(route + "/entries")))["entries"]
        binding = project["binding"]
        state = tmp_path / "paired" / "original-file-operations"
        terminated = subprocess.run([sys.executable, "-c", _INTERRUPT, str(root), str(state),
                                     binding["id"], str(binding["generation"]), path.name],
                                    timeout=20, check=False)
        assert terminated.returncode == 71
        assert not path.exists()
        assert (await _json_ok(owner.get(route + "/writes/operations/interrupted")))["status"] == "unknown"
        assert not path.exists()
        assert (await _mutation(owner, route, "restore", confirm=True, kind="undo",
                                previous_id="interrupted")).status_code == 409
        await _json_ok(owner.post(route + "/writes/access", json={"confirm": True}))
        recovered = await _json_ok(_mutation(owner, route, "restore", confirm=True, kind="undo",
                                             previous_id="interrupted"))
        assert recovered["status"] == "applied"
        assert _read_other(path) == ORIGINAL


@pytest.mark.windows_ntfs
@pytest.mark.skipif(os.name != "nt", reason="requires native NTFS writes")
async def test_remote_authority_never_receives_local_write_body(repos, tmp_path, monkeypatch):
    monkeypatch.setenv("DARA_ENABLE_LOCAL_FOLDER_WRITES", "1")
    web, root = build_files(tmp_path)
    path = root / "测试.md"
    path.write_bytes(ORIGINAL)
    clock = Clock(utcnow())
    system = _system(tmp_path, repos, clock)
    system.config = replace(system.config, remote_local_folders=True)
    auth, tokens = credentials()
    async with system.lifespan():
        with bound_socket() as server_socket, bound_socket() as bridge_socket:
            wire = Wire(create_app(system, auth))
            async with listening(wire, server_socket) as upstream:
                origin = f"http://127.0.0.1:{bridge_socket.getsockname()[1]}"
                app = create_bridge(upstream, ACTOR, tmp_path / "paired", origin, web, chooser=Chooser(root), clock=clock)
                async with listening(app, bridge_socket), browser(origin, tokens[0]) as api:
                    await _connect(api)
                    project = await _create_folder(api, "remote-write")
                    route = _tree_path(project)
                    preview = await _json_ok(api.get(route + "/preview", params={"path": path.name}))
                    await _json_ok(api.post(route + "/writes/access", json={"confirm": True}))
                    result = await _json_ok(_mutation(api, route, "remote", confirm=True, kind="replace_text",
                                                     path=path.name, expected_version=preview["version"], text=EDIT))
                    assert result["status"] == "applied"
                    assert _read_other(path) == EDIT.encode()
                    assert not any(call.startswith(route + "/writes") for _, call in wire.calls)
