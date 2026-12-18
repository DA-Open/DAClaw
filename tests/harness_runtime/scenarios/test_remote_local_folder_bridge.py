"""The desktop bridge and the Harness authority use separate HTTP listeners."""

import asyncio
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import timedelta
import json
import mimetypes
import os
from secrets import token_urlsafe
from types import SimpleNamespace

import httpx
import pytest
import uvicorn

from harness.api.app import create_app
from harness.api.auth import TokenAuth, token_digest
from harness.contracts import utcnow
from scripts.harness import local_folder_tree
from scripts.harness.desktop_local_runtime import _managed_browser
from scripts.harness.remote_folder_bridge import create_bridge

from ..fakes import ACTOR, Clock
from ..unit.test_repositories import repos
from .folder_bridge_fixture import Chooser, Wire, bound_socket, serve
from .test_h3b_devices import _system
from .test_local_folder_bridge import OPEN, SELECT, _connect, _open, _selection
from .test_local_session_bridge import PING, _json_ok

pytestmark = pytest.mark.asyncio
AUTHORITY = "/local-folder/v1"


@asynccontextmanager
async def listening(app, listen):
    host = f"http://127.0.0.1:{listen.getsockname()[1]}"
    options = uvicorn.Config(app, access_log=False, log_level="critical", ws="none")
    server = uvicorn.Server(options)
    task = asyncio.create_task(server.serve(sockets=[listen]))
    try:
        async with asyncio.timeout(8):
            while not server.started:
                if task.done():
                    task.result()
                    raise RuntimeError("test listener exited before startup")
                await asyncio.sleep(0.02)
        yield host
    finally:
        server.should_exit = True
        async with asyncio.timeout(10):
            await task


def credentials():
    items = [(ACTOR.actor_id, ACTOR.scope_id), ("different_owner", ACTOR.scope_id), ("same_name", "another_scope")]
    secrets = [token_urlsafe() for _ in items]
    auth = TokenAuth([{"sha256": token_digest(secret), "scope_id": scope, "actor_id": actor}
                      for secret, (actor, scope) in zip(secrets, items, strict=True)])
    return auth, secrets


def browser(origin, token):
    return httpx.AsyncClient(base_url=origin + "/api/harness", trust_env=False, timeout=12, headers={
        "Origin": origin, "Sec-Fetch-Site": "same-origin", "Authorization": "Bearer " + token,
    })


def build_files(tmp_path):
    web = tmp_path / "web"
    (web / "assets").mkdir(parents=True)
    (web / "assets" / "index.js").write_text("export {};", encoding="utf-8")
    (web / "fonts").mkdir()
    (web / "fonts" / "sample.woff2").write_bytes(b"font-fixture")
    (web / "daraos-wordmark-gradient.png").write_bytes(b"brand-fixture")
    (web / "index.html").write_text("isolated-app-asset", encoding="utf-8")
    folder = tmp_path / "用户合成项目"
    folder.mkdir()
    (folder / "测试.md").write_text("local-only-synthetic-text", encoding="utf-8")
    return web, folder


async def test_managed_desktop_keeps_the_authenticated_native_folder_bridge(repos, tmp_path, monkeypatch):
    revealed = []
    if os.name != "nt":
        monkeypatch.setattr(local_folder_tree, "sys", SimpleNamespace(platform="darwin"))
        monkeypatch.setattr(local_folder_tree, "_mac_open_folder", revealed.append)
        monkeypatch.setenv("DARA_ENABLE_LOCAL_FOLDER_WRITES", "1")
        monkeypatch.setenv("DARA_ENABLE_LOCAL_FOLDER_REPORT_EXPORTS", "1")
    system = _system(tmp_path, repos, Clock(utcnow()))
    system.config = replace(system.config, remote_local_folders=True)
    auth, tokens = credentials()
    web, folder = build_files(tmp_path)
    picker = Chooser(folder)
    api = create_app(system, auth)
    async with system.lifespan():
        with bound_socket() as server_socket, bound_socket() as bridge_socket:
            async with listening(api, server_socket) as upstream:
                origin = f"http://127.0.0.1:{bridge_socket.getsockname()[1]}"
                bridge = create_bridge(upstream, ACTOR, tmp_path / "paired", origin, web, chooser=picker)
                managed = _managed_browser(bridge, api, tokens[0], origin, tmp_path / "browser.sqlite")
                async with listening(managed, bridge_socket), browser(origin, tokens[0]) as desktop, \
                        httpx.AsyncClient(base_url=origin, trust_env=False, headers={
                            "Origin": origin, "Sec-Fetch-Site": "same-origin",
                        }) as paired:
                    await _connect(desktop)
                    selection = await _selection(desktop)
                    opened = await _json_ok(_open(desktop, selection, "managed-folder"))
                    base = "/projects/" + opened["project"]["id"] + "/local-folder"
                    path = base + "/preview?path=测试.md"
                    assert (await _json_ok(desktop.get(path)))["text"] == "local-only-synthetic-text"
                    if os.name != "nt":
                        view = await _json_ok(desktop.get(base))
                        assert view["can_reveal"] is True and not view.get("can_request_write")
                        assert not any(view.get(key) for key in
                                       ("can_request_move", "can_request_recycle", "can_request_revision"))
                        assert (await _json_ok(desktop.post(base + "/reveal", json={})))["opened"] is True
                        assert revealed == [folder]
                        caps = await _json_ok(desktop.get("/dialogue/skills"))
                        assert "local_csv_export" not in caps
                        assert (await desktop.post(base + "/writes/access", json={})).status_code == 404
                    pairing = "/me/browser-pairing"
                    code = (await _json_ok(desktop.post(pairing + "/code")))["code"]
                    granted = await paired.post("/api/harness" + pairing, json={"code": code})
                    assert granted.status_code == 200
                    # httpx only emits Secure cookies on HTTPS. Replay this
                    # fixture's granted cookie on its isolated loopback listener.
                    paired.headers["Cookie"] = granted.headers["Set-Cookie"].split(";", 1)[0]
                    assert (await paired.get("/api/harness/projects")).status_code == 200
                    assert (await paired.get("/api/harness" + path)).status_code == 404
                    assert (await paired.post("/api/harness" + SELECT, json={})).status_code == 404
                    assert (await paired.get(PING[1])).status_code == 404
                    forged = {"X-Dara-Bridge-Nonce": "0" * 48, "X-Dara-Bridge-Proof": "0" * 64}
                    assert (await paired.get(PING[1], headers=forged)).status_code == 404
                    assert (await paired.post(PING[1], headers=forged)).status_code == 404
                    assert (await paired.get("/personal-device/device/v1/status")).status_code == 404
                    assert picker.count == 1


async def test_remote_open_retry_read_renew_and_revoke(repos, tmp_path, monkeypatch):
    types = mimetypes.guess_type
    monkeypatch.setattr(mimetypes, "guess_type", lambda name, *args, **kwargs: (
        ("text/plain", None) if name.endswith(".js") else types(name, *args, **kwargs)
    ))
    now = utcnow()
    server_clock = Clock(now)
    local_clock = Clock(now)
    system = _system(tmp_path, repos, server_clock)
    system.config = replace(system.config, remote_local_folders=True)
    auth, tokens = credentials()
    web, folder = build_files(tmp_path)
    picker = Chooser(folder, folder, folder)
    private = tmp_path / "paired"
    async with system.lifespan():
        with bound_socket() as server_socket, bound_socket() as bridge_socket:
            wire = Wire(create_app(system, auth))
            async with listening(wire, server_socket) as upstream:
                origin = f"http://127.0.0.1:{bridge_socket.getsockname()[1]}"
                app = create_bridge(upstream, ACTOR, private, origin, web, chooser=picker, clock=local_clock)
                async with listening(app, bridge_socket), browser(origin, tokens[0]) as api:
                    asset = await api.get(origin + "/assets/index.js")
                    assert asset.headers["Content-Type"].startswith("text/javascript")
                    assert asset.headers["X-Content-Type-Options"] == "nosniff"
                    public_image = await api.get(origin + "/daraos-wordmark-gradient.png")
                    assert public_image.headers["Content-Type"] == "image/png"
                    assert public_image.content == b"brand-fixture"
                    assert (await api.get(origin + "/fonts/sample.woff2")).content == b"font-fixture"
                    assert (await api.get(origin + "/fonts/unknown.woff2")).status_code == 404
                    assert (await api.get(origin + "/chat/an-existing-project")).text == "isolated-app-asset"
                    skills = await _json_ok(api.get("/dialogue/skills"))
                    assert {"local_folder_projects", "local_folder_tree", "local_folder_renewal"} <= skills.keys()
                    for other in tokens[1:]:
                        async with browser(origin, other) as peer:
                            assert (await peer.post(SELECT, json={})).status_code == 404
                    assert "local_folder_tree" not in await _json_ok(api.get(
                        "/dialogue/skills", headers={"Sec-Fetch-Site": "cross-site"}))
                    assert picker.count == 0
                    await _connect(api)
                    local_clock.advance(-3)
                    selected = await _selection(api)
                    wire.drop_once.add(("POST", AUTHORITY + "/open"))
                    first = await _open(api, selected, "lost-open")
                    assert first.status_code == 503
                    opened = await _json_ok(_open(api, selected, "lost-open"))
                    project, binding = opened["project"], opened["binding"]
                    path = "/projects/" + project["id"] + "/local-folder"
                    assert binding["expires_at"] == selected["access_expires_at"]
                    assert (await _open(api, selected, "lost-open", name="不同")).status_code == 409
                    assert len((await _json_ok(api.get("/projects")))["items"]) == 1
                    result = await _json_ok(api.get(path + "/preview", params={"path": "测试.md"}))
                    assert result["text"] == "local-only-synthetic-text"
                    assert (await api.get(AUTHORITY + "/capabilities")).status_code == 404
                    async with repos.dialogue.transaction() as tx:
                        for table in ("local_folder_projects", "local_folder_open_receipts", "workspace_bindings"):
                            rows = json.dumps(await tx.rows(table, {}), default=str, ensure_ascii=False)
                            assert str(folder) not in rows and result["text"] not in rows

                    # A delayed selection, already timed out by server time, does not start
                    # a fresh grant even if the installation's clock is behind.
                    local_clock.advance(-600)
                    stale = await _selection(api)
                    assert (await _open(api, stale, "old-selection")).status_code == 409
                    assert len((await _json_ok(api.get("/projects")))["items"]) == 1
                    local_clock.advance(603)
                    server_clock.advance(timedelta(days=8).total_seconds())
                    assert (await _json_ok(api.get(path)))["status"] == "expired"
                    assert (await api.get(path + "/preview", params={"path": "测试.md"})).status_code == 409
                    renewal_path = path + "/renew"
                    expected = await _json_ok(api.get(renewal_path))
                    assert expected == {"device_generation": 1, "binding_generation": 2}
                    data = expected | {"confirm": True}
                    headers = {"Idempotency-Key": "lost-renew"}
                    wire.drop_once.add(("POST", f"{AUTHORITY}/projects/{project['id']}/renew"))
                    assert (await api.post(renewal_path, json=data, headers=headers)).status_code == 503
                    assert await _json_ok(api.post(renewal_path, json=data, headers=headers)) == {"status": "available"}
                    assert (await api.post(renewal_path, json=data, headers={"Idempotency-Key": "different"})).status_code == 409
                    assert (await _json_ok(api.get(path + "/preview", params={"path": "测试.md"})))["text"] == result["text"]
                    async with repos.dialogue.transaction() as tx:
                        renewed = await tx.get("workspace_bindings", binding["id"])
                    assert renewed["generation"] == 3
                    await system.local_devices.revoke_device(ACTOR, binding["device_id"])
                    assert (await _json_ok(api.get(path)))["status"] == "revoked"
                    assert (await api.post(renewal_path, json=data, headers=headers)).status_code == 409


async def test_existing_personal_folder_survives_bridge_restart_and_mode_switch(repos, tmp_path):
    now = utcnow()
    clock = Clock(now)
    system = _system(tmp_path, repos, clock)
    auth, tokens = credentials()
    web, folder = build_files(tmp_path)
    picker = Chooser(folder, folder, folder)
    private = tmp_path / "paired"
    async with system.lifespan():
        with bound_socket() as original:
            port = original.getsockname()[1]
            async with serve(system, original, tmp_path, picker) as (legacy, _, __):
                await _connect(legacy)
                opened = await _json_ok(_open(legacy, await _selection(legacy), "f2-existing"))
                project = opened["project"]
        system.config = replace(system.config, remote_local_folders=True)
        with bound_socket() as server_socket:
            async with listening(create_app(system, auth), server_socket) as upstream:
                origin = f"http://127.0.0.1:{port}"
                path = f"/projects/{project['id']}/local-folder"
                for restart in (False, True):
                    with bound_socket(port) as bridge_socket:
                        app = create_bridge(upstream, ACTOR, private, origin, web, chooser=picker, clock=clock)
                        async with listening(app, bridge_socket), browser(origin, tokens[0]) as api:
                            await _connect(api)
                            assert (await _json_ok(api.get(path)))["status"] == "available"
                            if not restart:
                                selected = await _selection(api)
                                assert selected["existing_project"] == project
                                assert (await _json_ok(_open(api, selected, "remote-existing")))["project"] == project
                            else:
                                folder.rename(tmp_path / "moved")
                                folder.mkdir()
                                assert (await _json_ok(api.get(path)))["status"] == "root_changed"
                                assert (await api.post(SELECT, json={})).status_code == 409
                            assert len((await _json_ok(api.get("/projects")))["items"]) == 1
