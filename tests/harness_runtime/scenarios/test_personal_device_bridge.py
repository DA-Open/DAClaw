"""The optional repository bridge retains the original per-project enrollment."""

import pytest

from harness.contracts import utcnow

from ..fakes import Clock
from ..unit.test_repositories import repos
from .folder_bridge_fixture import Chooser, bound_socket, serve
from .test_h3b_devices import _assert_redacted, _project


pytestmark = pytest.mark.asyncio


async def test_personal_bridge_opt_in_and_original_picker_uses_real_device_http(repos, tmp_path):
    from .test_h3b_devices import _system

    system = _system(tmp_path, repos, Clock(utcnow()))
    directory = tmp_path / "personal folder"
    directory.mkdir()
    picker = Chooser(None, directory, directory)
    async with system.lifespan():
        with bound_socket() as socket:
            async with serve(system, socket, tmp_path, picker, installed=False) as (owner, _, wire):
                catalogue = (await owner.get("/dialogue/skills")).json()
                assert catalogue["workspace_management"] == 1
                assert "local_device_bridge" not in catalogue
                assert "local_session" not in catalogue and "local_folder_projects" not in catalogue
                assert not [path for _, path in wire.calls if path.startswith("/personal-device")]
        with bound_socket() as socket:
            async with serve(system, socket, tmp_path, picker) as (owner, peer, wire):
                assert (await owner.get("/dialogue/skills")).json()["local_device_bridge"] == 1
                assert "local_device_bridge" not in (await peer.get("/dialogue/skills")).json()
                project = await _project(owner, "Existing notebook")
                other = await _project(owner, "Different notebook")
                base = f"/projects/{project}/local-device"
                route = base + "/directory"
                assert (await owner.get(base)).json() == {"device": None}
                assert (await peer.get(base)).status_code == 404
                assert (await owner.post(route, headers={"Origin": "https://example.invalid"},
                                         json={"alias": "Field notes"})).status_code == 404
                assert (await owner.post(route, json={"alias": "Field notes", "path": str(directory)})).status_code == 400
                assert (await owner.post(route, json={"alias": "Field notes"})).json() == {"binding": None}
                assert (await owner.get("/me/devices")).json() == {"items": []}
                assert not [path for _, path in wire.calls if path.startswith("/personal-device")]

                selected = await owner.post(route, json={"alias": "Field notes"})
                assert selected.status_code == 200, selected.text
                _assert_redacted(selected, str(directory), "device_token", "dara-device-", "dara-pair-")
                assert ("POST", "/personal-device/device/v1/directories") in wire.calls
                pending = selected.json()["binding"]
                assert pending["status"] == "pending" and pending["project_id"] == project
                device = (await owner.get(base)).json()["device"]
                assert device["project_id"] == project and device["id"] == pending["device_id"]
                rejected = await owner.post(f"/projects/{other}/local-device/directory",
                                            json={"alias": "Field notes", "device_id": device["id"]})
                assert rejected.status_code == 409
                binding = f"/projects/{project}/workspaces/{pending['id']}"
                confirmed = await owner.post(binding + "/confirm", json={"expected_generation": pending["generation"]})
                assert confirmed.status_code == 200 and confirmed.json()["status"] == "active"
                repeated = await owner.post(route, json={"alias": "Field notes", "device_id": device["id"]})
                assert repeated.json()["binding"]["id"] == pending["id"]
                assert (await owner.delete(binding)).json()["status"] == "revoked"
                assert (await owner.delete(f"/me/devices/{device['id']}")).json()["status"] == "revoked"
                assert (await owner.get(base)).json() == {"device": None}
                assert picker.count == 3
