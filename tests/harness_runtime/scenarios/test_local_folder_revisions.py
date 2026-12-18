"""A real project Worker and an original NTFS file across the bridge and API listeners."""

from dataclasses import replace
import os
import subprocess
import sys

import pytest

from harness.api.app import create_app
from harness.contracts import TaskStatus
from scripts.harness.remote_folder_bridge import create_bridge

from ..fakes import ACTOR
from ..unit.test_repositories import repos
from .folder_bridge_fixture import Chooser, Wire, bound_socket
from .test_local_folder_bridge import _connect
from .test_local_folder_tree import _create_folder, _tree_path
from .test_local_session_bridge import _json_ok
from .test_p4b_device_revision import ORIGINAL, REVISED, _system
from .test_remote_local_folder_bridge import browser, build_files, credentials, listening


pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.windows_ntfs,
    pytest.mark.skipif(os.name != "nt", reason="original revision writes require Windows NTFS"),
]


def _read_other(path):
    return subprocess.check_output([
        sys.executable, "-I", "-c", "import pathlib,sys;sys.stdout.buffer.write(pathlib.Path(sys.argv[1]).read_bytes())",
        str(path),
    ])


@pytest.mark.parametrize("disposition", ["apply", "reject", "drift", "expire"])
async def test_selected_original_revision_workflow(repos, tmp_path, monkeypatch, disposition):
    monkeypatch.setenv("DARA_ENABLE_LOCAL_FOLDER_WRITES", "1")
    monkeypatch.setenv("DARA_ENABLE_LOCAL_FOLDER_REVISIONS", "1")
    web, root = build_files(tmp_path)
    path = root / "交接原稿.md"
    path.write_bytes(ORIGINAL)
    system = _system(tmp_path, repos)
    system.config = replace(system.config, remote_local_folders=True)
    auth, tokens = credentials()
    async with system.lifespan():
        with bound_socket() as server_socket, bound_socket() as bridge_socket:
            wire = Wire(create_app(system, auth))
            async with listening(wire, server_socket) as upstream:
                origin = f"http://127.0.0.1:{bridge_socket.getsockname()[1]}"
                app = create_bridge(upstream, ACTOR, tmp_path / "paired", origin, web, chooser=Chooser(root),
                                    clock=system.clock)
                async with listening(app, bridge_socket), browser(origin, tokens[0]) as api:
                    await _connect(api)
                    project = await _create_folder(api, "revision-folder")
                    route = _tree_path(project)
                    assert (await _json_ok(api.get(route)))["can_request_revision"]
                    created_conversation = await api.post("/conversations", json={
                        "title": "交接原会话", "project_id": project["project"]["id"],
                    })
                    assert created_conversation.status_code == 201
                    original = created_conversation.json()
                    source = await _json_ok(api.get(route + "/preview", params={"path": path.name}))
                    payload = {"conversation_id": original["id"], "path": path.name, "instruction": "请把交接箱数改成 12。",
                               "expected_version": source["version"], "confirm": True}
                    headers = {"Idempotency-Key": "review-one"}
                    assert (await api.post(route + "/revisions", json=payload | {"confirm": False},
                                           headers=headers)).status_code == 400
                    assert (await _json_ok(api.get(route + "/revisions")))["available"]
                    created = await _json_ok(api.post(route + "/revisions", json=payload, headers=headers))
                    assert created == await _json_ok(api.post(route + "/revisions", json=payload, headers=headers))
                    assert created["conversation_id"] == original["id"]
                    assert _read_other(path) == ORIGINAL
                    view = route + "/revisions/" + created["proposal_id"]
                    assert (await api.get(view + "/preview")).status_code == 404
                    finished = await system.worker().run_once()
                    assert finished.task_id == created["task_id"] and finished.status is TaskStatus.SUCCEEDED
                    preview = await _json_ok(api.get(view + "/preview"))
                    assert preview["reply_id"] == created["reply_id"] and preview["path"] == path.name
                    assert "-交接 9 箱" in preview["diff"] and "+交接 12 箱" in preview["diff"]
                    assert preview["base_sha256"] == source["sha256"] and _read_other(path) == ORIGINAL
                    apply_headers = {"Idempotency-Key": preview["operation_key"]}
                    apply_body = {"confirm": True, "permit": preview["permit"]}
                    async with browser(origin, tokens[1]) as peer:
                        assert (await peer.get(view + "/preview")).status_code == 404
                    assert (await api.post(view + "/apply", json=apply_body, headers=apply_headers)).status_code == 409
                    await _json_ok(api.post(route + "/writes/access", json={"confirm": True}))

                    if disposition == "reject":
                        assert (await _json_ok(api.delete(view)))["rejected"]
                        assert (await api.post(view + "/apply", json=apply_body, headers=apply_headers)).status_code == 409
                        assert _read_other(path) == ORIGINAL
                    elif disposition == "drift":
                        external = b"unnamed external edit\r\n"
                        path.write_bytes(external)
                        assert (await api.post(view + "/apply", json=apply_body, headers=apply_headers)).status_code == 409
                        assert _read_other(path) == external
                    elif disposition == "expire":
                        system.clock.advance(31)
                        assert (await api.post(view + "/apply", json=apply_body, headers=apply_headers)).status_code == 409
                        assert _read_other(path) == ORIGINAL
                    else:
                        applied = await _json_ok(api.post(view + "/apply", json=apply_body, headers=apply_headers))
                        assert applied["status"] == "applied" and _read_other(path) == REVISED
                        assert (await _json_ok(api.post(view + "/apply", json=apply_body,
                                                       headers=apply_headers))) == applied
                        read = route + "/writes/operations/" + preview["operation_key"]
                        assert await _json_ok(api.get(read)) == applied
                        undone = await _json_ok(api.post(route + "/writes/operations", json={
                            "confirm": True, "kind": "undo", "previous_id": preview["operation_key"],
                        }, headers={"Idempotency-Key": "undo-revision"}))
                        assert undone["status"] == "applied" and _read_other(path) == ORIGINAL
                    assert wire.calls.count(("POST", "/conversations/" + original["id"] + "/messages")) == 1
                    assert not any(call.startswith(route + "/revisions") or call.startswith(route + "/writes")
                                   for _, call in wire.calls)
