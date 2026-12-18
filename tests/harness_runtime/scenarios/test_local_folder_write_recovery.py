"""Recover a protected preimage after disabling writes, through the project itself."""

import os
import subprocess
import sys

import pytest

from harness.contracts import utcnow

from ..fakes import Clock
from ..unit.test_repositories import repos
from .folder_bridge_fixture import Chooser, bound_socket, serve
from .test_h3b_devices import _system
from .test_local_folder_bridge import _connect
from .test_local_folder_tree import _create_folder, _tree_path
from .test_local_folder_writes import ORIGINAL, _INTERRUPT, _read_other
from .test_local_session_bridge import _json_ok


pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.windows_ntfs,
    pytest.mark.skipif(os.name != "nt", reason="protected preimage recovery requires Windows NTFS"),
]


@pytest.mark.parametrize("restart_disabled", [False, True])
async def test_existing_history_and_recovery_are_independent_of_write_access(repos, tmp_path, monkeypatch, restart_disabled):
    monkeypatch.setenv("DARA_ENABLE_LOCAL_FOLDER_WRITES", "1")
    root = tmp_path / "工作目录"
    root.mkdir()
    original = root / "报告.md"
    original.write_bytes(ORIGINAL)
    system = _system(tmp_path, repos, Clock(utcnow()))
    async with system.lifespan():
        with bound_socket() as listener:
            port = listener.getsockname()[1]
            async with serve(system, listener, tmp_path, Chooser(root)) as (owner, _, _):
                await _connect(owner)
                project = await _create_folder(owner, "write-history")
                route = _tree_path(project)
                writes = route + "/writes"
                assert "can_review_writes" not in await _json_ok(owner.get(route))
                await _json_ok(owner.post(writes + "/access", json={"confirm": True}))
                state = tmp_path / "paired" / "original-file-operations"
                binding = project["binding"]
                child = subprocess.run([sys.executable, "-c", _INTERRUPT, str(root), str(state),
                                        binding["id"], str(binding["generation"]), original.name],
                                       timeout=20, check=False)
                assert child.returncode == 71 and not original.exists()
                await _json_ok(owner.delete(writes + "/access"))
                if not restart_disabled:
                    assert (await _json_ok(owner.get(writes)))["permission"] == "read_only"
                    await _recover(owner, route, original, binding, state, disabled=False)
                    return
        monkeypatch.setenv("DARA_ENABLE_LOCAL_FOLDER_WRITES", "0")
        with bound_socket(port) as listener:
            async with serve(system, listener, tmp_path, Chooser()) as (owner, other, _):
                await _connect(owner)
                assert (await other.get(writes + "/operations")).status_code == 404
                await _recover(owner, route, original, binding, state, disabled=True)


async def _recover(owner, route, original, binding, state, *, disabled):
    writes = route + "/writes"
    status = await _json_ok(owner.get(route))
    assert status["can_review_writes"] is True
    assert bool(status.get("can_request_write")) != disabled
    records = (await _json_ok(owner.get(writes + "/operations")))["items"]
    assert records == [{
        "idempotency_key": "interrupted", "path": original.name, "previous_generation": False,
        "generation": binding["generation"], "status": "unknown", "recoverable": True,
    }]
    assert (await _json_ok(owner.get(writes + "/operations/interrupted")))["status"] == "unknown"
    assert not original.exists()
    assert (await owner.post(writes + "/operations", headers={"Idempotency-Key": "direct-new"},
                             json={"kind": "mkdir", "path": "不能创建", "confirm": True})).status_code in {404, 409}
    assert not (original.parent / "不能创建").exists()
    assert (await owner.post(writes + "/recover", headers={"Idempotency-Key": "unconfirmed"},
                             json={"previous_id": "interrupted", "confirm": False})).status_code == 400
    assert (await owner.post(writes + "/recover", headers={"Idempotency-Key": "another-path"},
                             json={"previous_id": "interrupted", "path": "很危险.md", "confirm": True})).status_code == 400
    rival = b"The external save is intact."
    original.write_bytes(rival)
    occupied = await _json_ok(owner.post(writes + "/recover", headers={"Idempotency-Key": "occupied"},
                                        json={"previous_id": "interrupted", "confirm": True}))
    assert occupied["reason"] == "target_exists" and _read_other(original) == rival
    assert [_read_other(file) for file in state.glob("*.saved")] == [ORIGINAL]
    original.unlink()  # Clear the external test fixture using the independent test process.
    restored = await _json_ok(owner.post(writes + "/recover", headers={"Idempotency-Key": "recover"},
                                        json={"previous_id": "interrupted", "confirm": True}))
    assert restored["status"] == "applied" and _read_other(original) == ORIGINAL
    assert await _json_ok(owner.post(writes + "/recover", headers={"Idempotency-Key": "recover"},
                                    json={"previous_id": "interrupted", "confirm": True})) == restored
    assert (await _json_ok(owner.get(writes + "/operations/interrupted")))["reason"] == "original_restored"
    await _json_ok(owner.delete(route.removesuffix("/local-folder") + "/workspaces/" + binding["id"]))
    assert (await owner.get(writes + "/operations")).status_code in {404, 409}
    assert (await owner.post(writes + "/recover", headers={"Idempotency-Key": "after-revoke"},
                             json={"previous_id": "interrupted", "confirm": True})).status_code in {404, 409}
    assert _read_other(original) == ORIGINAL
