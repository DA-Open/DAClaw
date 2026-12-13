"""Recovery stays local and preserves independent writes and interrupted receipts."""

import os

import httpx
import pytest

from harness.contracts import utcnow

from ..fakes import Clock
from ..unit.test_repositories import repos
from .test_h3b_devices import _system
from .test_local_folder_bridge import _connect
from .test_local_folder_tree import _create_folder, _socket_server, _tree_path
from .test_local_folder_writes import _read_other
from .test_local_session_bridge import _json_ok

pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.windows_ntfs,
    pytest.mark.skipif(os.name != "nt", reason="requires native NTFS semantics"),
]


async def test_recycle_batch_keeps_changed_file_and_restores_only_to_empty_name(repos, tmp_path, monkeypatch):
    monkeypatch.setenv("DARA_ENABLE_LOCAL_FOLDER_WRITES", "1")
    monkeypatch.setenv("DARA_ENABLE_LOCAL_FOLDER_RECYCLE", "1")
    root = tmp_path / "项目"
    root.mkdir()
    first, second = root / "来源.csv", root / "说明.md"
    original = "编号,说明\r\n007,原值\r\n".encode()
    first.write_bytes(original)
    second.write_text("first", encoding="utf-8")
    clock = Clock(utcnow())
    system = _system(tmp_path, repos, clock)
    async with system.lifespan(), _socket_server(system, tmp_path, root) as (owner, peer, wire):
        await _connect(owner)
        route = _tree_path(await _create_folder(owner, "recycle"))
        recycle = route + "/recycle"
        assert (await _json_ok(owner.get(route)))["can_request_recycle"] is True
        assert (await peer.get(recycle + "/batches")).status_code == 404
        plan = await _json_ok(owner.post(recycle + "/preview", json={"paths": [first.name, second.name]}))
        files = [{key: entry[key] for key in ("path", "version")} for entry in plan["files"]]
        request = {"headers": {"Idempotency-Key": "lost-batch"}, "json": {"files": files, "confirm": True}}
        assert (await owner.post(recycle + "/batches", **request)).status_code == 409
        await _json_ok(owner.post(route + "/writes/access", json={"confirm": True}))
        second.write_bytes(b"external updated contents")
        wire.drop_once.add(("POST", recycle + "/batches"))
        with pytest.raises(httpx.RemoteProtocolError):
            await owner.post(recycle + "/batches", **request)
        assert not first.exists() and _read_other(second) == b"external updated contents"
        item = await _json_ok(owner.get(recycle + "/batches/lost-batch"))
        assert [entry["status"] for entry in item["items"]] == ["applied", "conflict"]
        assert await _json_ok(owner.post(recycle + "/batches", **request)) == item
        mismatched = await owner.post(recycle + "/batches", headers=request["headers"],
                                      json={"files": files[::-1], "confirm": True})
        assert mismatched.status_code == 409

        restore = recycle + "/batches/lost-batch/restore/0"
        first.write_bytes(b"independent replacement")
        blocked = await _json_ok(owner.post(restore, headers={"Idempotency-Key": "occupied"}, json={"confirm": True}))
        assert blocked["status"] == "conflict" and _read_other(first) == b"independent replacement"
        first.unlink()
        wire.drop_once.add(("POST", restore))
        with pytest.raises(httpx.RemoteProtocolError):
            await owner.post(restore, headers={"Idempotency-Key": "restore-original"}, json={"confirm": True})
        assert _read_other(first) == original
        assert (await _json_ok(owner.get(recycle + "/batches/lost-batch")))["items"][0]["status"] == "restored"
        assert (await _json_ok(owner.post(restore, headers={"Idempotency-Key": "restore-original"},
                                          json={"confirm": True})))["status"] == "applied"
