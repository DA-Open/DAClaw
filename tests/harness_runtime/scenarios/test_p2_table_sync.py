"""The device publishes only a confirmed source via the original H3a transaction."""

import asyncio
from hashlib import sha256
from uuid import uuid4

import pytest

from harness.app import build_system
from harness.config import HarnessConfig
from harness.dialogue_attachments import TABLE_LIMIT
from harness.runtime.models import ScriptedModelAdapter

from ..fakes import ACTOR
from ..unit.test_repositories import repos
from .test_dialogue import clients
from .test_h3a_foreground_tables import CSV, UPLOAD
from .test_h3b_devices import _bearer, _exchange, _issue, _project, _register


pytestmark = pytest.mark.asyncio
ROUTE = "/device/v1/table-syncs"


def _system(path, repos, *, enabled=True):
    return build_system(HarnessConfig(artifact_root=path / "artifacts", data_version_root=path / "versions"),
                        ScriptedModelAdapter(), repos=repos, policy_spec={
                            "users": {ACTOR.scope_id: {"main": {"paths": [str(path)]}}},
                            "features": {ACTOR.scope_id: {"local_devices": True, "table_sync": enabled}},
                        })


async def _owner_workspace(api, project):
    device, token = await _exchange(api, await _issue(api, project))
    workspace = await _register(api, token)
    confirm = await api.post(f"/projects/{project}/workspaces/{workspace['id']}/confirm",
                             json={"expected_generation": workspace["generation"]})
    assert confirm.status_code == 200, confirm.text
    return device, token, confirm.json()


async def _prepare(api, *, filename="seats.csv"):
    project = await _project(api)
    upload = await api.post(f"/foreground/projects/{project}/uploads", **(UPLOAD | {"params": {"filename": filename}}))
    assert upload.status_code == 201, upload.text
    source = upload.json()
    device, token, workspace = await _owner_workspace(api, project)
    payload = {
        "project_id": project, "source_id": source["source_id"], "workspace_binding_id": workspace["id"],
        "directory_id": workspace["directory_id"], "expected_revision": source["revision"],
        "format": "csv", "selection_id": "selection_" + uuid4().hex,
    }
    return device, token, payload


def _auth(token, actor="first"):
    return _bearer(token) | {"X-Dara-User-Authorization": "Bearer " + actor}


async def _bind(api, token, payload):
    response = await api.post(ROUTE + "/register", headers=_auth(token), json=payload)
    assert response.status_code == 201, response.text
    return response.json()


async def _publish(api, token, binding, sequence, revision, content):
    headers = _auth(token) | {"Idempotency-Key": str(sequence), "Expected-Revision": str(revision),
                             "X-Dara-Sync-ID": binding["id"]}
    return await api.put(ROUTE + "/versions", headers=headers, content=content)


async def _check(api, token, binding, **extras):
    response = await api.post(ROUTE + "/check", headers=_auth(token), json={"sync_id": binding["id"]} | extras)
    assert response.status_code == 200, response.text
    return response.json()


async def test_table_sync_source_and_cas_share_original_project_publication(repos, tmp_path):
    system = _system(tmp_path, repos)
    async with system.lifespan(), clients(system) as (api, peer, _):
        assert (await api.get("/dialogue/skills")).json()["table_sync"] == 1
        _, token, payload = await _prepare(api)
        assert (await api.post(ROUTE + "/register", headers=_bearer(token), json=payload)).status_code == 401
        assert (await api.post(ROUTE + "/register", headers=_auth(token, "same-scope"), json=payload)).status_code == 404
        assert (await api.post(ROUTE + "/register", headers=_auth(token),
                               json=payload | {"format": "xlsx"})).status_code == 409
        assert (await api.post(ROUTE + "/register", headers=_auth(token),
                               json=payload | {"filename": "/private/data.csv"})).status_code == 400
        binding = await _bind(api, token, payload)
        assert await _bind(api, token, payload) == binding
        project, source, initial = binding["project_id"], binding["source_id"], binding["revision"]
        _, another_token, workspace = await _owner_workspace(api, project)
        another = payload | {"workspace_binding_id": workspace["id"], "selection_id": "selection_" + uuid4().hex}
        assert (await api.post(ROUTE + "/register", headers=_auth(another_token), json=another)).status_code == 409
        assert (await api.post(ROUTE + "/check", headers=_auth(another_token), json={"sync_id": binding["id"]})).status_code == 404
        assert (await peer.get(f"/projects/{project}/table-syncs")).status_code == 404
        different_project = await _project(api, "Other")
        assert (await api.post(ROUTE + "/register", headers=_auth(token),
                               json=payload | {"project_id": different_project})).status_code == 404

        same = await _publish(api, token, binding, 1, initial, CSV)
        assert same.status_code == 202 and same.json()["outcome"] == "no_change"
        assert same.json()["revision"] == initial
        b = b"seats\n55\n"
        changed = await _publish(api, token, binding, 2, initial, b)
        assert changed.status_code == 202, changed.text
        newer = changed.json()
        assert newer["revision"] > initial and newer["sha256"] == sha256(b).hexdigest()
        replay = await _publish(api, token, binding, 2, initial, b)
        assert replay.json() == newer | {"replayed": True}
        assert (await _publish(api, token, binding, 2, initial, CSV)).status_code == 409
        assert (await _publish(api, token, binding, 3, initial, CSV)).status_code == 409

        again = await _publish(api, token, binding, 3, newer["revision"], CSV)
        assert again.status_code == 202 and again.json()["revision"] > newer["revision"]
        external = await api.put(f"/foreground/projects/{project}/sources/{source}/versions",
                                 headers={"Idempotency-Key": "human", "Expected-Revision": str(again.json()["revision"])},
                                 content=b"seats\n77\n")
        assert external.status_code == 202
        assert (await _check(api, token, binding))["status"] == "conflict"
        assert (await _publish(api, token, binding, 4, again.json()["revision"], b)).status_code == 409
        assert (await _publish(api, token, binding, 4, external.json()["revision"], b)).status_code == 409
        revoked = await api.delete(f"/projects/{project}/table-syncs/{binding['id']}")
        assert revoked.status_code == 200 and revoked.json()["status"] == "revoked"
        assert (await _publish(api, token, binding, 2, initial, b)).status_code == 404
        # The original project's backing file and its receipt remain readable.
        urls = f"/projects/{project}/sources"
        row, = (await api.get(urls)).json()["items"]
        assert row["revision"] == external.json()["revision"]
        assert (await api.get(f"{urls}/{source}/lineage")).json()["version_event"] == external.json()["event_id"]


async def test_table_sync_reconciles_lost_receipt_and_fences_an_inflight_obsolete_request(repos, tmp_path):
    system = _system(tmp_path, repos)
    async with system.lifespan(), clients(system) as (api, _, _):
        _, token, payload = await _prepare(api)
        binding = await _bind(api, token, payload)
        initial = binding["revision"]
        successful = await _publish(api, token, binding, 1, initial, b"seats\n9\n")
        assert successful.status_code == 202, successful.text
        known = await _check(api, token, binding, pending_sequence=1, retire_uncommitted=True)
        assert known["sequence"] == 1 and known["pending_receipt"] == successful.json() | {"replayed": True}
        original_revision = known["revision"]
        reading, finish = asyncio.Event(), asyncio.Event()

        async def original_bytes():
            reading.set()
            await finish.wait()
            yield b"seats\n88091\n"

        old = asyncio.create_task(_publish(api, token, binding, 2, original_revision, original_bytes()))
        try:
            await asyncio.wait_for(reading.wait(), 5)
            retired = await _check(api, token, binding, pending_sequence=2, retire_uncommitted=True)
            assert retired["sequence"] == 2 and retired["pending_receipt"] is None
            assert retired["current_revision"] == original_revision
            assert await _check(api, token, binding, pending_sequence=2, retire_uncommitted=True) == retired
            newest = await _publish(api, token, binding, 3, original_revision, b"seats\n17\n")
            assert newest.status_code == 202, newest.text
        finally:
            finish.set()
            obsolete = await old
        assert obsolete.status_code == 409
        assert (await _check(api, token, binding, pending_sequence=2))["pending_receipt"] is None
        assert (await _check(api, token, binding))["revision"] == newest.json()["revision"]


@pytest.mark.parametrize("revoke", ["workspace", "device", "sync"])
async def test_revoking_grant_while_table_bytes_are_inflight_blocks_commit(repos, tmp_path, revoke):
    system = _system(tmp_path, repos)
    async with system.lifespan(), clients(system) as (api, _, _):
        device, token, payload = await _prepare(api)
        binding = await _bind(api, token, payload)
        project, initial = binding["project_id"], binding["revision"]
        too_large = await _publish(api, token, binding, 1, initial, b"1" * (TABLE_LIMIT + 1))
        assert too_large.status_code == 400
        entered, finish = asyncio.Event(), asyncio.Event()

        async def body():
            entered.set()
            await finish.wait()
            yield b"seats\n55\n"

        request = asyncio.create_task(_publish(api, token, binding, 1, initial, body()))
        try:
            await asyncio.wait_for(entered.wait(), 5)
            path = {
                "workspace": f"/projects/{project}/workspaces/{payload['workspace_binding_id']}",
                "device": f"/me/devices/{device['id']}",
                "sync": f"/projects/{project}/table-syncs/{binding['id']}",
            }[revoke]
            assert (await api.delete(path)).status_code == 200
        finally:
            finish.set()
            result = await request
        assert result.status_code == 404
        row, = (await api.get(f"/projects/{project}/sources")).json()["items"]
        assert row["revision"] == initial


async def test_default_off_keeps_ordinary_source_versions_and_pairing(repos, tmp_path):
    system = _system(tmp_path, repos, enabled=False)
    async with system.lifespan(), clients(system) as (api, _, _):
        catalogue = (await api.get("/dialogue/skills")).json()
        assert "table_sync" not in catalogue and catalogue["workspace_management"] == 1
        _, token, payload = await _prepare(api)
        assert (await api.post(ROUTE + "/register", headers=_auth(token), json=payload)).status_code in {401, 404}
        change = await api.put(f"/foreground/projects/{payload['project_id']}/sources/{payload['source_id']}/versions",
                               headers={"Idempotency-Key": "ordinary", "Expected-Revision": str(payload["expected_revision"])},
                               content=b"seats\n18\n")
        assert change.status_code == 202, change.text
