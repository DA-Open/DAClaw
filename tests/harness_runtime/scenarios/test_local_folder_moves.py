"""Ordinary project browser routes protect a real NTFS file's names and version."""
from hashlib import sha256
import os

import pytest

from harness import device_cli
from harness.contracts import utcnow
from harness.device_workspace import root_identity

from ..fakes import ACTOR, Clock
from ..unit.test_repositories import repos
from .test_h3b_devices import _system
from .test_local_folder_bridge import _connect
from .test_local_folder_tree import _create_folder, _socket_server, _tree_path
from .test_local_folder_writes import _read_other
from .test_local_session_bridge import _json_ok


pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.windows_ntfs,
    pytest.mark.skipif(os.name != "nt", reason="native no-overwrite moves require Windows NTFS"),
]


def _table_state(base, root, project, selected):
    binding = project["binding"]
    project_id = project["project"]["id"]
    slot = sha256("\0".join((ACTOR.scope_id, ACTOR.actor_id, project_id)).encode()).hexdigest()
    states = base / "paired" / (slot + ".json.table-sync")
    states.mkdir()
    local_state = device_cli._State.model_validate_json(
        device_cli._read_private_state(states.parent / (slot + ".json")),
    )
    directory = next(item.directory_id for item in local_state.selections if item.root == str(root))
    row = device_cli._TableBinding(
        project=project_id, source="source_" + "c" * 32, workspace=binding["id"], selection_id="selection_" + "d" * 32,
        directory_id=directory, filename=str(selected), parent_identity=root_identity(root),
        initial_revision=1, sync_id="sync_" + "e" * 32,
    )
    device_cli._save_table(states / (row.source + ".json"), row)


async def _move(api, route, source, target, key):
    return await api.post(route + "/writes/move", json={
        "path": source["path"], "expected_version": source["expected_version"], "target": target, "confirm": True,
    }, headers={"Idempotency-Key": key})


async def _source(api, route, path):
    return await _json_ok(api.get(route + "/writes/move", params={"path": path}))


async def test_local_file_move_cas_case_and_table_association(repos, tmp_path, monkeypatch):
    monkeypatch.setenv("DARA_ENABLE_LOCAL_FOLDER_WRITES", "1")
    monkeypatch.setenv("DARA_ENABLE_LOCAL_FOLDER_MOVES", "1")
    root = tmp_path / "本机项目"
    root.mkdir()
    child = root / "归档"
    child.mkdir()
    original = root / "表一.csv"
    original.write_bytes(b"amount\r\n27\r\n")
    other = child / original.name
    other.write_bytes(b"amount\r\n63\r\n")
    system = _system(tmp_path, repos, Clock(utcnow()))
    async with system.lifespan(), _socket_server(system, tmp_path, root) as (owner, peer, _):
        await _connect(owner)
        project = await _create_folder(owner, "move-project")
        route = _tree_path(project)
        _table_state(tmp_path, root, project, original)
        assert (await _json_ok(owner.get(route)))["can_request_move"]
        source = await _source(owner, route, original.name)
        assert source["table_binding"] == "local_record"
        assert (await _source(owner, route, "归档/表一.csv"))["table_binding"] == "unknown"
        assert (await peer.get(route + "/writes/move", params={"path": original.name})).status_code == 404
        assert (await _move(owner, route, source, "归档/源表.csv", "without-access")).status_code == 409
        await _json_ok(owner.post(route + "/writes/access", json={"confirm": True}))
        assert (await _move(owner, route, source, "../外部.csv", "outside")).status_code == 400
        assert (await _move(owner, route, source, "D:\\外部.csv", "cross-volume")).status_code == 400
        conflict = await _move(owner, route, source, "归档/表一.csv", "occupied")
        assert conflict.json()["reason"] == "target_exists" and _read_other(other) == b"amount\r\n63\r\n"
        moved = await _move(owner, route, source, "归档/源表.csv", "move")
        assert moved.json()["status"] == "applied" and not original.exists()
        assert _read_other(child / "源表.csv") == b"amount\r\n27\r\n"
        assert (await _move(owner, route, source, "归档/源表.csv", "move")).json() == moved.json()
        assert (await _source(owner, route, "归档/源表.csv"))["table_binding"] == "unknown"
        assert (await _json_ok(owner.get(route + "/writes/operations/move")))["status"] == "applied"
        result = await owner.post(route + "/writes/operations", json={
            "kind": "undo", "previous_id": "move", "confirm": True,
        }, headers={"Idempotency-Key": "undo"})
        assert result.json()["status"] == "applied" and _read_other(original) == b"amount\r\n27\r\n"
        renamed = await _move(owner, route, source, "表一.CSV", "case")
        assert renamed.json()["status"] == "applied" and "表一.CSV" in {file.name for file in root.iterdir()}
        old_name = await _source(owner, route, "表一.CSV")
        (root / "表一.CSV").rename(root / "外部移动.csv")
        assert (await _move(owner, route, old_name, "错误目标.csv", "old")).json()["reason"] == "source_changed"
        assert _read_other(root / "外部移动.csv") == b"amount\r\n27\r\n"
        folder = await _source(owner, route, "归档")
        denied = await _move(owner, route, folder, "目录改名", "folder")
        assert denied.json()["reason"] == "directory_move_not_supported" and child.exists()
