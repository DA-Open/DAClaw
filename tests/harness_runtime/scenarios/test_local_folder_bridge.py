"""Open a native folder into the original project and dialogue over loopback."""

import asyncio
import os
from pathlib import Path
from threading import Event

import httpx
import pytest

from harness import device_cli
from harness.contracts import TaskStatus, utcnow
from harness.runtime.models import ScriptedModelAdapter, result_step

from ..fakes import Clock
from ..unit.test_repositories import repos
from .folder_bridge_fixture import Chooser, bound_socket, serve
from .test_dialogue import send
from .test_h3b_devices import _assert_redacted, _reopen, _system
from .test_local_session_bridge import CONNECT, SESSION, _json_ok


pytestmark = pytest.mark.asyncio
SELECT = "/me/local-folder-selections"
OPEN = "/projects/open-local-folder"
ANSWER = "This is the existing project conversation."


def _open(api, selection, key, *, name=None, permission="read"):
    return api.post(OPEN, headers={"Idempotency-Key": key},
                    json={"selection_id": selection["selection_id"], "name": name or selection["alias"],
                          "permission": permission})


async def _selection(api):
    response = await _json_ok(api.post(SELECT, json={}))
    selection = response["selection"]
    assert selection is not None and selection["permission"] == "read"
    assert selection["expires_at"] and selection["access_expires_at"]
    return selection


async def _connect(api, *, explicit=False):
    result = await _json_ok(api.post(CONNECT, json={"explicit": explicit}))
    assert result["status"] == "connected"


async def _assert_empty(api, repos):
    assert (await _json_ok(api.get("/projects")))["items"] == []
    assert (await _json_ok(api.get("/me/devices")))["items"] == []
    async with repos.dialogue.transaction() as tx:
        for table in ("projects", "local_devices", "device_pairings", "workspace_bindings"):
            assert await tx.rows(table, {}) == []


async def test_native_folder_cancel_drop_response_and_open_original_conversation(repos, tmp_path):
    clock = Clock(utcnow())
    system = _system(tmp_path, repos, clock, model=ScriptedModelAdapter([result_step(ANSWER)]))
    directory = tmp_path / "Native project"
    directory.mkdir()
    sample = directory / "notes.txt"
    sample.write_text("fixture-local-sentinel", encoding="utf-8")
    picker = Chooser(None, directory, directory)
    async with system.lifespan():
        with bound_socket() as sock:
            async with serve(system, sock, tmp_path, picker) as (owner, peer, wire):
                assert (await _json_ok(owner.get("/dialogue/skills")))["local_folder_projects"] == 1
                assert "local_folder_projects" not in await _json_ok(peer.get("/dialogue/skills"))
                assert (await owner.post(SELECT, json={})).status_code in {404, 409}
                assert picker.count == 0
                await _connect(owner)
                assert (await peer.post(SELECT, json={})).status_code == 404
                assert (await owner.post(SELECT, json={"path": str(directory)})).status_code == 400
                assert await _json_ok(owner.post(SELECT, json={})) == {"selection": None}
                await _assert_empty(owner, repos)
                selected = await _selection(owner)
                assert selected["alias"] == directory.name and selected["existing_project"] is None
                await _assert_empty(owner, repos)
                assert (await _open(owner, selected, "folder-1", permission="write")).status_code == 400
                assert (await _open(peer, selected, "folder-1")).status_code == 404

                clock.advance(2)
                wire.drop_once.add(("POST", OPEN))
                with pytest.raises(httpx.RemoteProtocolError):
                    await _open(owner, selected, "folder-1", name="Quarterly notes")
                assert not wire.drop_once
                owned = (await _json_ok(owner.get("/projects")))["items"]
                assert len(owned) == 1
                first, second = await asyncio.gather(*(
                    _open(owner, selected, "folder-1", name="Quarterly notes") for _ in range(2)
                ))
                assert first.status_code == second.status_code == 200, (first.text, second.text)
                assert first.json() == second.json()
                _assert_redacted(first, str(directory), "fixture-local-sentinel", "device_token", "dara-device-", "dara-pair-")
                opened = first.json()
                project, binding = opened["project"], opened["binding"]
                assert project == {"id": owned[0]["id"], "name": "Quarterly notes"}
                assert binding["project_id"] == project["id"] and binding["status"] == "active"
                assert binding["permission"] == "read"
                assert binding["expires_at"] == selected["access_expires_at"]
                if os.name == "posix":
                    installation = tmp_path / "paired" / "folder-bridge.sqlite3"
                    assert installation.stat().st_mode & 0o077 == 0
                assert (await _open(owner, selected, "folder-1", name="Other meaning")).status_code == 409
                assert (await _json_ok(owner.get("/me/devices")))["items"][0]["id"] == binding["device_id"]
                assert (await peer.get(f"/projects/{project['id']}")).status_code == 404

                reselected = await _selection(owner)
                assert reselected["existing_project"] == project
                reopened = await _json_ok(_open(owner, reselected, "folder-2", name="Quarterly notes"))
                assert reopened == opened
                assert len((await _json_ok(owner.get("/projects")))["items"]) == 1
                assert len((await _json_ok(owner.get("/me/devices")))["items"]) == 1
                assert picker.count == 3
                assert sample.read_text(encoding="utf-8") == "fixture-local-sentinel"

                created = await owner.post("/conversations", json={"project_id": project["id"], "title": "Quarterly"})
                assert created.status_code == 201
                cid = created.json()["id"]
                assert (await send(owner, cid, "Check the existing conversation.", "folder-turn")).status_code == 202
                assert (await system.worker().run_once()).status is TaskStatus.SUCCEEDED
                items = (await _json_ok(owner.get(f"/conversations/{cid}/messages")))["items"]
                assert ANSWER in [item.get("text") for item in items]


async def test_folder_identity_survives_restart_and_revocation_is_not_reauthorization(repos, request, tmp_path):
    clock = Clock(utcnow())
    first = tmp_path / "north" / "Notes"
    first.mkdir(parents=True)
    second = tmp_path / "south" / "Notes"
    second.mkdir(parents=True)
    first_again = Path(str(first).swapcase()) if os.name == "nt" else first
    with bound_socket() as sock:
        port = sock.getsockname()[1]
        system = _system(tmp_path, repos, clock)
        async with system.lifespan(), serve(system, sock, tmp_path, Chooser(first)) as (owner, _, _):
            await _connect(owner)
            first_selection = await _selection(owner)
            original = await _json_ok(_open(owner, first_selection, "first-root"))

    async with _reopen(repos, request) as reopened_repos:
        with bound_socket(port) as sock:
            system = _system(tmp_path, reopened_repos, clock)
            picker = Chooser(first_again, second, first, second)
            async with system.lifespan(), serve(system, sock, tmp_path, picker) as (owner, _, _):
                await _connect(owner)
                assert (await _open(owner, first_selection, "first-root")).status_code in {404, 409, 410}
                second_selection = await _selection(owner)
                assert second_selection["existing_project"] == original["project"]
                assert await _json_ok(_open(owner, second_selection, "reopen-first",
                                             name=original["project"]["name"])) == original
                other_selection = await _selection(owner)
                assert other_selection["alias"] == first_selection["alias"]
                assert other_selection["existing_project"] is None
                assert (await _open(owner, other_selection, "first-root")).status_code == 409
                other = await _json_ok(_open(owner, other_selection, "second-root"))
                assert other["project"]["id"] != original["project"]["id"]
                assert other["binding"]["device_id"] != original["binding"]["device_id"]

                project, binding = original["project"]["id"], original["binding"]["id"]
                access = f"/projects/{project}/workspaces"
                revoked = await _json_ok(owner.delete(f"{access}/{binding}"))
                assert revoked["status"] == "revoked"
                prior = await owner.post(SELECT, json={})
                if prior.status_code == 200:
                    denied = await _open(owner, prior.json()["selection"], "after-revocation")
                else:
                    denied = prior
                assert denied.status_code in {404, 409}, denied.text
                assert len((await _json_ok(owner.get("/projects")))["items"]) == 2
                assert len((await _json_ok(owner.get("/me/devices")))["items"]) == 2
                assert {value["status"] for value in (await _json_ok(owner.get(access)))["items"]} == {"revoked"}

                device = other["binding"]["device_id"]
                assert (await _json_ok(owner.delete(f"/me/devices/{device}")))["status"] == "revoked"
                prior_device = await owner.post(SELECT, json={})
                if prior_device.status_code == 200:
                    denied = await _open(owner, prior_device.json()["selection"], "after-device-revocation")
                else:
                    denied = prior_device
                assert denied.status_code in {404, 409}, denied.text
                assert len((await _json_ok(owner.get("/projects")))["items"]) == 2
                assert len((await _json_ok(owner.get("/me/devices")))["items"]) == 2


async def test_disconnect_fences_inflight_selection_and_replaced_root(repos, tmp_path):
    root = tmp_path / "Protected"
    root.mkdir()
    started, release = asyncio.Event(), Event()
    loop = asyncio.get_running_loop()

    def delayed_selection():
        loop.call_soon_threadsafe(started.set)
        assert release.wait(8), "the isolated chooser did not receive release"
        return root

    picker = Chooser(delayed_selection, root, root, root)
    system = _system(tmp_path, repos, Clock(utcnow()))
    async with system.lifespan():
        with bound_socket() as sock:
            async with serve(system, sock, tmp_path, picker) as (owner, _, _):
                await _connect(owner)
                choosing = asyncio.create_task(owner.post(SELECT, json={}))
                try:
                    await asyncio.wait_for(started.wait(), timeout=5)
                    disconnected = await _json_ok(owner.delete(SESSION))
                    assert disconnected["status"] == "disconnected"
                finally:
                    release.set()
                stale = await choosing
                assert stale.status_code in {404, 409, 410} or stale.json() == {"selection": None}
                await _assert_empty(owner, repos)

                await _connect(owner, explicit=True)
                original = await _selection(owner)
                opened = await _json_ok(_open(owner, original, "claimed-root"))
                before_change = await _selection(owner)
                moved = root.with_name("previous-root")
                root.rename(moved)
                root.mkdir()
                rejected = await _open(owner, before_change, "obsolete-choice")
                assert rejected.status_code in {400, 404, 409}, rejected.text
                changed = await owner.post(SELECT, json={})
                if changed.status_code == 200:
                    rejected = await _open(owner, changed.json()["selection"], "different-identity")
                else:
                    rejected = changed
                assert rejected.status_code in {400, 404, 409}, rejected.text
                projects = (await _json_ok(owner.get("/projects")))["items"]
                assert [project["id"] for project in projects] == [opened["project"]["id"]]


async def test_confirm_retries_committed_receipt_when_local_mapping_first_fails(repos, tmp_path, monkeypatch):
    from scripts.harness import local_folder_projects

    directory = tmp_path / "Recovery notes"
    directory.mkdir()
    save_mapping = local_folder_projects._local_mapping
    attempts = []

    def fail_once(path, server, credential, row, selected, *, allow_port_change=False):
        attempts.append(path)
        if len(attempts) == 1:
            raise OSError("synthetic local disk write failure")
        return save_mapping(path, server, credential, row, selected, allow_port_change=allow_port_change)

    monkeypatch.setattr(local_folder_projects, "_local_mapping", fail_once)
    system = _system(tmp_path, repos, Clock(utcnow()))
    async with system.lifespan():
        with bound_socket() as sock:
            async with serve(system, sock, tmp_path, Chooser(directory)) as (owner, _, _):
                await _connect(owner)
                selection = await _selection(owner)
                failed = await _open(owner, selection, "retry-local-mapping")
                assert failed.status_code == 503, failed.text
                _assert_redacted(failed, str(directory), "synthetic local disk write failure", "dara-device-")
                project, = (await _json_ok(owner.get("/projects")))["items"]
                old_bridge = f"/projects/{project['id']}/local-device"
                assert await _json_ok(owner.get(old_bridge)) == {"device": None}
                async with repos.dialogue.transaction() as tx:
                    receipt, = await tx.rows("local_folder_open_receipts", {})
                    relation = await tx.get("local_folder_projects", receipt["folder_id"])
                assert relation["project_id"] == project["id"]

                recovered = await _json_ok(_open(owner, selection, "retry-local-mapping"))
                assert recovered["project"]["id"] == project["id"]
                assert recovered["binding"]["id"] == relation["binding_id"]
                assert len(attempts) == 2 and attempts[0] == attempts[1]
                state = device_cli._load_state(attempts[1])
                local, = state.selections
                root, _ = device_cli._selected_root(attempts[1], state, local.directory_id)
                assert root == directory
                credential = state.device_token.get_secret_value()
                actual = await _json_ok(owner.get("/personal-device/device/v1/status",
                                                headers={"Authorization": "Bearer " + credential}))
                assert actual["device"]["id"] == recovered["binding"]["device_id"]
                assert len((await _json_ok(owner.get("/projects")))["items"]) == 1
                assert len((await _json_ok(owner.get("/me/devices")))["items"]) == 1
                async with repos.dialogue.transaction() as tx:
                    assert await tx.rows("local_folder_open_receipts", {}) == [receipt]
