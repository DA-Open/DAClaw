"""Live application-level connection without a project, device or directory."""

import asyncio
from datetime import datetime
from threading import Event

import pytest

from harness.contracts import utcnow

from ..fakes import Clock
from ..unit.test_repositories import repos
from .folder_bridge_fixture import Chooser, bound_socket, serve
from .test_h3b_devices import _project, _system


pytestmark = pytest.mark.asyncio
SESSION = "/me/local-session"
CONNECT = SESSION + "/connect"
PING = ("GET", "/personal-device/device/v1/local-bridge-probe")


async def _json_ok(response):
    result = await response
    assert result.status_code == 200, result.text
    return result.json()


async def test_local_session_live_checks_and_disconnect_survive_reload_and_restart(repos, tmp_path):
    system = _system(tmp_path, repos, Clock(utcnow()))
    picker = Chooser()
    automatic, explicit = {"explicit": False}, {"explicit": True}
    async with system.lifespan():
        with bound_socket() as sock:
            port = sock.getsockname()[1]
            async with serve(system, sock, tmp_path, picker) as (owner, peer, wire):
                skills = await _json_ok(owner.get("/dialogue/skills"))
                assert skills["local_session"] == 1
                assert "local_session" not in await _json_ok(peer.get("/dialogue/skills"))
                assert PING not in wire.calls
                assert (await peer.get(SESSION)).status_code == 404
                assert (await peer.post(CONNECT, json=explicit)).status_code == 404
                assert (await owner.post(CONNECT, headers={"Origin": "https://example.invalid"}, json=explicit)).status_code == 404
                assert (await _json_ok(owner.get(SESSION)))["status"] == "disconnected"
                assert (await _json_ok(owner.get("/projects")))["items"] == []
                assert (await _json_ok(owner.get("/me/devices")))["items"] == []

                connected = await _json_ok(owner.post(CONNECT, json=automatic))
                assert connected["status"] == "connected" and connected["auto_connect"] is True
                assert datetime.fromisoformat(connected["verified_at"]).tzinfo is not None
                assert wire.calls.count(PING) == 1
                assert (await _json_ok(owner.get(SESSION)))["status"] == "connected"
                assert wire.calls.count(PING) == 2

                wire.reject.add(PING)
                unavailable = await _json_ok(owner.get(SESSION))
                assert unavailable["status"] == "unavailable"
                assert wire.calls.count(PING) == 3
                wire.reject.remove(PING)
                assert (await _json_ok(owner.post(CONNECT, json=explicit)))["status"] == "connected"
                assert wire.calls.count(PING) == 4

                signed_out = await _json_ok(owner.delete(SESSION, params={"reason": "logout"}))
                assert signed_out["status"] == "disconnected" and signed_out["auto_connect"] is True
                assert (await _json_ok(owner.post(CONNECT, json=automatic)))["status"] == "connected"
                assert wire.calls.count(PING) == 5
                disconnected = await _json_ok(owner.delete(SESSION))
                assert disconnected["status"] == "disconnected" and disconnected["auto_connect"] is False
                assert await _json_ok(owner.get(SESSION)) == disconnected
                assert await _json_ok(owner.post(CONNECT, json=automatic)) == disconnected
                assert wire.calls.count(PING) == 5

        with bound_socket(port) as sock:
            async with serve(system, sock, tmp_path, picker) as (owner, peer, wire):
                assert (await _json_ok(owner.get(SESSION)))["auto_connect"] is False
                assert (await _json_ok(owner.post(CONNECT, json=automatic)))["status"] == "disconnected"
                assert PING not in wire.calls
                assert (await _json_ok(owner.post(CONNECT, json=explicit)))["status"] == "connected"
                assert wire.calls.count(PING) == 1
                assert (await peer.get(SESSION)).status_code == 404
                assert (await _json_ok(owner.get("/projects")))["items"] == []
                assert (await _json_ok(owner.get("/me/devices")))["items"] == []
                assert picker.count == 0
                async with repos.dialogue.transaction() as tx:
                    for table in ("projects", "local_devices", "device_pairings", "workspace_bindings"):
                        assert await tx.rows(table, {}) == []


async def test_disconnect_fences_legacy_picker_but_preserves_existing_management(repos, tmp_path):
    system = _system(tmp_path, repos, Clock(utcnow()))
    directory = tmp_path / "legacy choice"
    directory.mkdir()
    started, release = asyncio.Event(), Event()
    loop = asyncio.get_running_loop()

    def delayed_pick():
        loop.call_soon_threadsafe(started.set)
        assert release.wait(8), "the isolated chooser did not receive release"
        return directory

    picker = Chooser(delayed_pick, directory)
    async with system.lifespan():
        with bound_socket() as sock:
            async with serve(system, sock, tmp_path, picker) as (owner, _, wire):
                project = await _project(owner, "Existing project")
                base = f"/projects/{project}/local-device"
                route, offer = base + "/directory", {"alias": "Legacy chooser"}
                assert (await _json_ok(owner.post(CONNECT, json={"explicit": True})))["status"] == "connected"
                request = asyncio.create_task(owner.post(route, json=offer))
                try:
                    await asyncio.wait_for(started.wait(), timeout=5)
                    assert (await _json_ok(owner.delete(SESSION)))["status"] == "disconnected"
                finally:
                    release.set()
                stale = await request
                assert stale.status_code in {404, 409} or stale.json() == {"binding": None}
                assert (await owner.post(route, json=offer)).status_code == 409
                assert picker.count == 1
                assert ("POST", "/personal-device/device/v1/directories") not in wire.calls
                assert await _json_ok(owner.get(base)) == {"device": None}
                async with repos.dialogue.transaction() as tx:
                    for table in ("local_devices", "device_pairings", "workspace_bindings"):
                        assert await tx.rows(table, {}) == []

                assert (await _json_ok(owner.post(CONNECT, json={"explicit": True})))["status"] == "connected"
                registered = (await _json_ok(owner.post(route, json=offer)))["binding"]
                binding = f"/projects/{project}/workspaces/{registered['id']}"
                confirmed = await _json_ok(owner.post(binding + "/confirm",
                                                     json={"expected_generation": registered["generation"]}))
                assert confirmed["status"] == "active"
                assert picker.count == 2
                await _json_ok(owner.delete(SESSION))
                assert (await _json_ok(owner.get(base)))["device"]["id"] == registered["device_id"]
                assert (await _json_ok(owner.delete(binding)))["status"] == "revoked"
                assert (await _json_ok(owner.delete(f"/me/devices/{registered['device_id']}")))["status"] == "revoked"
