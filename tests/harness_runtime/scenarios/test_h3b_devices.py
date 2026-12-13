"""Contract checks for authenticated H3b-0 pairing, bindings and revocation."""
import asyncio
from contextlib import asynccontextmanager
from datetime import datetime

import httpx
import pytest

from harness.api.app import create_app
from harness.api.auth import TokenAuth, token_digest
from harness.app import build_system
from harness.config import HarnessConfig
from harness.runtime.models import ScriptedModelAdapter, result_step

from ..fakes import ACTOR, Clock
from ..unit.test_repositories import repos
from .test_dialogue import clients, send


pytestmark = pytest.mark.asyncio

PAIRINGS = "/me/devices/pairings"
PAIR = "/device/v1/pair"
DEVICE_STATUS = "/device/v1/status"
DIRECTORIES = "/device/v1/directories"
OTHER_SCOPE = "different-scope"
OLD_TEXT = "Dara can still answer ordinary messages."
DIRECTORY = "dir_" + "a" * 32
SECOND_DIRECTORY = "dir_" + "b" * 32

DEVICE_FIELDS = {"id", "name", "project_id", "generation", "status", "expires_at"}
WORKSPACE_FIELDS = {"id", "directory_id", "alias", "device_id", "project_id", "generation", "status", "expires_at"}


def _system(path, repos, clock, *, enabled=True, with_main=True, model=None):
    features = {scope: {"local_devices": True} for scope in (ACTOR.scope_id, OTHER_SCOPE)} if enabled else {}
    users = {scope: {"main": {"paths": [str(path)]}} for scope in (ACTOR.scope_id, OTHER_SCOPE)}
    if not with_main:
        users[ACTOR.scope_id] = {"proactive": {"paths": [str(path)]}}
    return build_system(
        HarnessConfig(artifact_root=path / "artifacts", data_version_root=path / "versions"),
        model or ScriptedModelAdapter(), repos=repos, clock=clock,
        policy_spec={"features": features, "users": users},
    )


@asynccontextmanager
async def _reopen(repos, request):
    if not hasattr(repos, "engine"):
        yield repos
        return
    from harness.storage.postgres import PgRepositories

    opened = PgRepositories.from_dsn(request.getfixturevalue("pg_dsn"))
    try:
        yield opened
    finally:
        await opened.close()


def _bearer(secret):
    return {"Authorization": f"Bearer {secret}"}


def _assert_redacted(response, *secrets):
    safe = all(secret not in response.text for secret in secrets)
    assert safe, "a restricted response exposed a credential or a local path"


async def _project(api, name="Notebook"):
    result = await api.post("/projects", json={"name": name})
    assert result.status_code == 201
    return result.json()["id"]


async def _issue(api, project, name="Research laptop"):
    result = await api.post(PAIRINGS, json={"project_id": project, "device_name": name})
    assert result.status_code == 201
    assert result.headers["Cache-Control"] == "no-store"
    pairing = result.json()
    assert set(pairing) == {"pairing_id", "code", "expires_at"}
    assert isinstance(pairing["code"], str) and bool(pairing["code"])
    return pairing


async def _exchange(api, pairing):
    response = await api.post(PAIR, headers=_bearer(pairing["code"]))
    assert response.status_code == 201
    assert response.headers["Cache-Control"] == "no-store"
    payload = response.json()
    assert set(payload) == {"device", "device_token"}
    assert set(payload["device"]) == DEVICE_FIELDS
    assert bool(payload["device_token"])
    return payload["device"], payload["device_token"]


async def _register(api, token, directory=DIRECTORY, alias="Lab tables"):
    response = await api.post(DIRECTORIES, headers=_bearer(token), json={"directory_id": directory, "alias": alias})
    assert response.status_code == 201
    assert set(response.json()) == WORKSPACE_FIELDS
    _assert_redacted(response, token)
    return response.json()


async def test_workspace_management_is_opt_in_and_old_dialogue_still_runs(repos, tmp_path):
    system = _system(tmp_path, repos, Clock(), enabled=False, model=ScriptedModelAdapter([result_step(OLD_TEXT)]))
    async with system.lifespan(), clients(system) as (api, _, __):
        catalogue = await api.get("/dialogue/skills")
        assert catalogue.status_code == 200
        assert "workspace_management" not in catalogue.json()
        assert catalogue.json()["foreground_tables"] == {"uploads": 1, "versions": 1}
        project = await _project(api)
        request = await api.post(PAIRINGS, json={"project_id": project, "device_name": "Default-off probe"})
        assert request.status_code == 404
        assert (await api.get(f"/projects/{project}/workspaces")).status_code == 404

        dialogue = await api.post("/conversations", json={})
        assert dialogue.status_code == 201
        cid = dialogue.json()["id"]
        queued = await send(api, cid, "ordinary reply", "ordinary-turn")
        assert queued.status_code == 202
        await system.worker().run_once()
        transcript = await api.get(f"/conversations/{cid}/messages")
        assert OLD_TEXT in [item["text"] for item in transcript.json()["items"]]


async def test_catalogue_only_advertises_the_local_bridge_for_the_enabled_request(repos, tmp_path):
    system = _system(tmp_path, repos, Clock())
    tokens = [
        {"sha256": token_digest("owner"), "scope_id": ACTOR.scope_id, "actor_id": ACTOR.actor_id},
        {"sha256": token_digest("peer"), "scope_id": ACTOR.scope_id, "actor_id": "peer"},
        {"sha256": token_digest("disabled"), "scope_id": "not-enabled", "actor_id": ACTOR.actor_id},
    ]
    app = create_app(system, TokenAuth(tokens))
    async with system.lifespan(), httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as api:
        async def catalogue(token):
            response = await api.get("/dialogue/skills", headers=_bearer(token))
            assert response.status_code == 200
            return response.json()

        default = await catalogue("owner")
        assert default["workspace_management"] == 1 and "local_device_bridge" not in default
        app.state.local_device_bridge = lambda request: request.state.actor.actor_id == ACTOR.actor_id
        assert (await catalogue("owner"))["local_device_bridge"] == 1
        peer = await catalogue("peer")
        assert peer["workspace_management"] == 1 and "local_device_bridge" not in peer
        disabled = await catalogue("disabled")
        assert "workspace_management" not in disabled and "local_device_bridge" not in disabled


async def test_pairing_is_owned_single_use_and_credentials_are_retained_only_as_digests(repos, tmp_path):
    system = _system(tmp_path, repos, Clock())
    async with system.lifespan(), clients(system) as (api, peer, other):
        project = await _project(api)
        assert (await api.get("/dialogue/skills")).json()["workspace_management"] == 1
        for nonowner in (peer, other):
            refused = await nonowner.post(PAIRINGS, json={"project_id": project, "device_name": "Wrong owner"})
            assert refused.status_code == 404
            assert (await nonowner.get(f"/projects/{project}/workspaces")).status_code == 404
        pairing = await _issue(api, project)
        code = pairing["code"]
        headers = _bearer(code)
        assert (await api.get("/me/devices", headers=headers)).status_code == 401
        assert (await api.get(DEVICE_STATUS, headers=headers)).status_code == 401
        assert (await api.get(DEVICE_STATUS)).status_code == 401
        assert (await api.post(PAIR)).status_code == 401

        device_app = create_app(system, TokenAuth([]))
        transport = httpx.ASGITransport(app=device_app, client=("192.0.2.2", 60000))
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as remote:
            insecure_exchange = await remote.post(PAIR, headers=headers)
            assert insecure_exchange.status_code == 401
            _assert_redacted(insecure_exchange, code)

        # Concurrent redemption has exactly one successful claimant on either store.
        responses = await asyncio.gather(api.post(PAIR, headers=headers), api.post(PAIR, headers=headers))
        assert sorted(response.status_code for response in responses) == [201, 409]
        accepted = next(response for response in responses if response.status_code == 201)
        assert accepted.headers["Cache-Control"] == "no-store"
        device, token = accepted.json()["device"], accepted.json()["device_token"]
        assert set(device) == DEVICE_FIELDS and device["project_id"] == project
        rejected = next(response for response in responses if response.status_code == 409)
        _assert_redacted(rejected, code, token)
        assert (await api.post(PAIR, headers=_bearer(token))).status_code == 401

        for route in ("/me/devices", f"/projects/{project}/workspaces", "/conversations/dara", "/dialogue/skills"):
            refused = await api.get(route, headers=_bearer(token))
            assert refused.status_code == 401
            _assert_redacted(refused, code, token)
        status = await api.get(DEVICE_STATUS, headers=_bearer(token))
        assert status.status_code == 200 and status.json() == {"device": device}
        _assert_redacted(status, code, token)
        async with httpx.AsyncClient(transport=transport, base_url="https://test") as remote:
            remote_status = await remote.get(DEVICE_STATUS, headers=_bearer(token))
            assert remote_status.status_code == 200 and remote_status.json() == {"device": device}
            _assert_redacted(remote_status, code, token)
        listing = await api.get("/me/devices")
        assert listing.status_code == 200 and listing.json() == {"items": [device]}
        _assert_redacted(listing, code, token)
        for nonowner in (peer, other):
            assert (await nonowner.get("/me/devices")).json() == {"items": []}
            assert (await nonowner.delete(f"/me/devices/{device['id']}")).status_code == 404

        async with repos.dialogue.transaction() as tx:
            pairing_row = await tx.get("device_pairings", pairing["pairing_id"])
            device_row = await tx.get("local_devices", device["id"])
        assert pairing_row["device_id"] == device["id"]
        assert pairing_row["code_digest"] == token_digest(code)
        assert device_row["credential_digest"] == token_digest(token)
        retained_digest_only = all(secret not in str((pairing_row, device_row)) for secret in (code, token))
        assert retained_digest_only, "a credential was kept in plaintext"


async def test_registration_confirmation_revocation_restart_and_fresh_binding(repos, request, tmp_path):
    clock = Clock()
    system = _system(tmp_path, repos, clock)
    async with system.lifespan(), clients(system) as (api, peer, other):
        project = await _project(api)
        peer_project = await _project(peer, "Peer project")
        device, token = await _exchange(api, await _issue(api, project))
        absent_from_server = "C:/owner-only/unshared/absolute-directory"
        for invalid in [
            {"directory_id": DIRECTORY, "alias": "Lab tables", "local_path": absent_from_server},
            {"directory_id": DIRECTORY, "alias": absent_from_server},
        ]:
            denied = await api.post(DIRECTORIES, json=invalid, headers=_bearer(token))
            assert denied.status_code == 400
            _assert_redacted(denied, token, absent_from_server)
        assert (await api.get(f"/projects/{project}/workspaces")).json() == {"items": []}

        pending = await _register(api, token)
        assert pending["status"] == "pending" and pending["generation"] == 1
        assert pending["project_id"] == project and pending["device_id"] == device["id"]
        assert pending == await _register(api, token)
        async with repos.dialogue.transaction() as tx:
            stored = await tx.get("workspace_bindings", pending["id"])
        assert stored["directory_id"] == DIRECTORY
        assert stored["alias"] == "Lab tables"
        unexposed_selection = absent_from_server not in str(stored) and token not in str(stored)
        assert unexposed_selection, "workspace persistence exposed a local path or credential"
        wrong_alias = await api.post(DIRECTORIES, headers=_bearer(token), json={"directory_id": DIRECTORY, "alias": "other"})
        assert wrong_alias.status_code == 409
        resource = f"/projects/{project}/workspaces/{pending['id']}"
        forged = f"/projects/{peer_project}/workspaces/{pending['id']}"
        authorization = {"expected_generation": 1}
        for caller, path in ((peer, resource), (other, resource), (peer, forged)):
            assert (await caller.post(path + "/confirm", json=authorization)).status_code == 404
            assert (await caller.delete(path)).status_code == 404
        assert (await api.post(resource + "/confirm", json={"expected_generation": 6})).status_code == 409
        activated = await api.post(resource + "/confirm", json=authorization)
        assert activated.status_code == 200
        confirmed = activated.json()
        assert set(confirmed) == WORKSPACE_FIELDS
        assert confirmed["status"] == "active" and confirmed["generation"] == 2
        assert (await api.post(resource + "/confirm", json=authorization)).json() == confirmed
        second = await _register(api, token, SECOND_DIRECTORY, "Second directory")

    # A new service gets its state from the shared memory store or an independent PG connection pool.
    async with _reopen(repos, request) as reopened:
        restarted = _system(tmp_path, reopened, clock)
        async with restarted.lifespan(), clients(restarted) as (api, _, __):
            assert (await api.get(DEVICE_STATUS, headers=_bearer(token))).json() == {"device": device}
            listing = await api.get(f"/projects/{project}/workspaces")
            by_id = {item["id"]: item for item in listing.json()["items"]}
            assert by_id == {confirmed["id"]: confirmed, second["id"]: second}

            removed = await api.delete(resource)
            assert removed.status_code == 200
            revoked = removed.json()
            assert revoked["status"] == "revoked" and revoked["generation"] == 3
            assert (await api.delete(resource)).json() == revoked
            assert (await api.post(resource + "/confirm", json=authorization)).status_code == 409
            assert (await api.get(DEVICE_STATUS, headers=_bearer(token))).status_code == 200
            assert await _register(api, token) == revoked
            after_directory_revoke = (await api.get(f"/projects/{project}/workspaces")).json()["items"]
            assert {item["id"]: item for item in after_directory_revoke} == {
                revoked["id"]: revoked, second["id"]: second,
            }
            rebound = await _register(api, token, "dir_" + "c" * 32)
            assert rebound["status"] == "pending" and rebound["id"] != pending["id"]

            removal = f"/me/devices/{device['id']}"
            deactivated = await api.delete(removal)
            assert deactivated.status_code == 200
            assert deactivated.json()["status"] == "revoked"
            assert deactivated.json()["generation"] == device["generation"] + 1
            assert (await api.delete(removal)).json() == deactivated.json()
            for call in (
                api.get(DEVICE_STATUS, headers=_bearer(token)),
                api.post(DIRECTORIES, headers=_bearer(token), json={"directory_id": SECOND_DIRECTORY, "alias": "Second directory"}),
            ):
                assert (await call).status_code == 401
            assert (await api.post(f"/projects/{project}/workspaces/{rebound['id']}/confirm",
                                   json=authorization)).status_code == 409
            visible = (await api.get(f"/projects/{project}/workspaces")).json()["items"]
            assert len(visible) == 3 and {item["status"] for item in visible} == {"revoked"}


async def test_pairing_pending_active_and_device_have_real_expiry_boundaries(repos, tmp_path):
    clock = Clock()
    system = _system(tmp_path, repos, clock)
    async with system.lifespan(), clients(system) as (api, _, __):
        project = await _project(api)
        old = await _issue(api, project)
        clock.now = datetime.fromisoformat(old["expires_at"])
        expired = await api.post(PAIR, headers=_bearer(old["code"]))
        assert expired.status_code == 401
        _assert_redacted(expired, old["code"])
        device, token = await _exchange(api, await _issue(api, project))
        old_pending = await _register(api, token)
        pending_path = f"/projects/{project}/workspaces/{old_pending['id']}/confirm"
        clock.now = datetime.fromisoformat(old_pending["expires_at"])
        assert (await api.post(pending_path, json={"expected_generation": 1})).status_code == 409
        retry = await _register(api, token)
        assert retry["id"] == old_pending["id"] and retry["status"] == "expired"

        pending = await _register(api, token, SECOND_DIRECTORY, "Another selection")
        resource = f"/projects/{project}/workspaces/{pending['id']}/confirm"
        activated = await api.post(resource, json={"expected_generation": 1})
        assert activated.status_code == 200
        clock.now = datetime.fromisoformat(activated.json()["expires_at"])
        assert (await api.post(resource, json={"expected_generation": 1})).status_code == 409
        records = (await api.get(f"/projects/{project}/workspaces")).json()["items"]
        assert {item["status"] for item in records} == {"expired"}
        assert (await api.get(DEVICE_STATUS, headers=_bearer(token))).status_code == 200

        clock.now = datetime.fromisoformat(device["expires_at"])
        assert (await api.get(DEVICE_STATUS, headers=_bearer(token))).status_code == 401


async def test_binding_needs_current_main_role_and_a_live_project(repos, tmp_path):
    clock = Clock()
    allowed = _system(tmp_path, repos, clock)
    async with allowed.lifespan(), clients(allowed) as (api, _, __):
        project = await _project(api)
        _, token = await _exchange(api, await _issue(api, project))
        pending = await _register(api, token)

    limited = _system(tmp_path, repos, clock, with_main=False)
    async with limited.lifespan(), clients(limited) as (api, _, __):
        catalogue = await api.get("/dialogue/skills")
        assert "workspace_management" not in catalogue.json()
        assert (await api.post(PAIRINGS, json={"project_id": project, "device_name": "Requires Main"})).status_code == 404
        assert (await api.post(f"/projects/{project}/workspaces/{pending['id']}/confirm",
                               json={"expected_generation": 1})).status_code == 404
        assert (await api.get(DEVICE_STATUS, headers=_bearer(token))).status_code == 401

    restored = _system(tmp_path, repos, clock)
    async with restored.lifespan(), clients(restored) as (api, _, __):
        assert (await api.get(DEVICE_STATUS, headers=_bearer(token))).status_code == 200
        deletion = await api.delete(f"/projects/{project}")
        assert deletion.status_code == 200
        assert (await api.get(DEVICE_STATUS, headers=_bearer(token))).status_code == 401
        listing = await api.get(f"/projects/{project}/workspaces")
        assert listing.status_code == 404
