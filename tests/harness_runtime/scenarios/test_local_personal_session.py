"""Loopback browser persistence and isolation across authenticated accounts."""
import asyncio
from contextlib import closing
import sqlite3
import time

from fastapi import FastAPI, Request
import httpx
import pytest

from harness.api.app import create_app
from harness.api.auth import TokenAuth, token_digest
from harness.api.feishu_login import COOKIE, FeishuLogin
from harness.contracts import TaskStatus
from harness.runtime.models import ScriptedModelAdapter, result_step
from harness.storage.memory import InMemoryRepositories
from scripts.harness.desktop_local_runtime import _managed_browser
from scripts.harness.local_personal_session import LoopbackPersonalSession, mint_pairing_code

from ..fakes import ACTOR, Clock
from .test_h3b_devices import DIRECTORIES, DIRECTORY, DEVICE_STATUS, PAIR, _bearer, _issue, _project
from .test_h3b2_workspace_waits import DETAIL, _leave, _system


ORIGIN = "http://127.0.0.1:5187"
PREFIX = "/api/harness"
ROUTE = PREFIX + "/me/browser-session"
OWNER = {"authorization": "Bearer owner-fixture"}
DEMO = {"authorization": "Bearer shared-fixture"}
BROWSER = {"sec-fetch-site": "same-origin"}
MUTATION = BROWSER | {"origin": ORIGIN}


def downstream(name):
    app = FastAPI()

    @app.api_route("/example", methods=["GET", "POST"])
    async def example(request: Request):
        return {"name": name, "owner_header": request.headers.get("authorization") == OWNER["authorization"]}

    return app


def preview(database):
    personal = LoopbackPersonalSession(downstream("shared"), downstream("owner"), "owner-fixture", database, "127.0.0.1:5187")

    async def app(scope, receive, send):
        await personal(scope | {"path": scope["path"].removeprefix(PREFIX)}, receive, send)

    return httpx.ASGITransport(app=app)


@pytest.mark.asyncio
async def test_browser_session_persists_and_explicit_shared_login_still_wins(tmp_path):
    database = tmp_path / "sessions.sqlite"
    base_url = ORIGIN.replace("http:", "https:")
    async with httpx.AsyncClient(transport=preview(database), base_url=base_url, headers=BROWSER) as first:
        assert (await first.get(ROUTE, headers=OWNER)).json() == {"available": True, "remembered": False, "pairing": False}
        answer = await first.post(ROUTE, headers=OWNER | MUTATION)
        assert answer.json() == {"available": True, "remembered": True}
        assert all(flag in answer.headers["set-cookie"] for flag in ("HttpOnly", "SameSite=Strict", "Secure"))
        cookies = first.cookies
    async with httpx.AsyncClient(transport=preview(database), base_url=base_url, headers=BROWSER, cookies=cookies) as second:
        verified = await second.get(PREFIX + "/example")
        assert verified.json() == {"name": "owner", "owner_header": True}
        demo = await second.get(PREFIX + "/example", headers=DEMO)
        assert demo.json() == {"name": "shared", "owner_header": False}
        assert (await second.get(PREFIX + "/personal-device/example", headers=OWNER)).status_code == 404
        assert (await second.get(ROUTE, headers=DEMO)).json() == {"available": False, "remembered": False, "pairing": True}
        assert (await second.delete(ROUTE, headers=MUTATION)).json()["remembered"] is False
    async with httpx.AsyncClient(transport=preview(database), base_url=base_url, headers=BROWSER, cookies=cookies) as stale:
        assert (await stale.get(PREFIX + "/example")).json()["name"] == "shared"


@pytest.mark.asyncio
async def test_browser_session_requires_verified_owner_and_local_origin_for_writes(tmp_path):
    database = tmp_path / "sessions.sqlite"
    base_url = ORIGIN.replace("http:", "https:")
    async with httpx.AsyncClient(transport=preview(database), base_url=base_url, headers=BROWSER) as client:
        assert (await client.post(ROUTE, headers=DEMO | MUTATION)).status_code == 403
        assert (await client.post(ROUTE, headers=OWNER | {"origin": "https://else.invalid"})).status_code == 403
        granted = await client.post(ROUTE, headers=OWNER | MUTATION)
        assert granted.status_code == 200
        assert (await client.post(PREFIX + "/example", headers={"origin": "https://else.invalid"})).status_code == 403
        assert (await client.get(PREFIX + "/example", headers={"sec-fetch-site": "cross-site"})).json()["name"] == "shared"
        assert (await client.post(PREFIX + "/example", headers=MUTATION)).json()["name"] == "owner"

@pytest.mark.asyncio
async def test_pairing_is_local_explicit_and_single_use(tmp_path):
    database = tmp_path / "sessions.sqlite"
    base_url = ORIGIN.replace("http:", "https:")
    uri = PREFIX + "/me/browser-pairing"
    abandoned = mint_pairing_code(database)
    async with httpx.AsyncClient(transport=preview(database), base_url=base_url, headers=BROWSER) as first, \
            httpx.AsyncClient(transport=preview(database), base_url=base_url, headers=BROWSER) as second:
        assert (await first.post(uri + "/code", headers=DEMO | MUTATION)).status_code == 403
        fresh = (await first.post(uri + "/code", headers=OWNER | MUTATION)).json()["code"]
        assert (await first.post(uri, json={"code": abandoned}, headers=MUTATION)).status_code == 401
        assert (await first.post(uri, json={"code": fresh}, headers=DEMO | MUTATION)).status_code == 403
        assert (await first.post(uri, json={"code": fresh}, headers={"origin": "https://else.invalid"})).status_code == 403

        results = await asyncio.gather(first.post(uri, json={"code": fresh}, headers=MUTATION),
                                       second.post(uri, json={"code": fresh}, headers=MUTATION))
        assert sorted(response.status_code for response in results) == [200, 401]
        for browser, result in zip((first, second), results, strict=True):
            identity = await browser.get(PREFIX + "/example")
            assert identity.json()["name"] == ("owner" if result.status_code == 200 else "shared")



@pytest.mark.asyncio
async def test_managed_desktop_and_paired_browser_share_project_without_device_routes(tmp_path):
    repos = InMemoryRepositories()
    model = ScriptedModelAdapter([result_step("A shared reply")], repeat_last=True)
    system = _system(tmp_path, repos, Clock(), model)
    auth = TokenAuth([{"sha256": token_digest("owner-fixture"), "scope_id": ACTOR.scope_id, "actor_id": ACTOR.actor_id}])
    api = create_app(system, auth)
    shell = FastAPI()
    shell.mount(PREFIX, api)
    listener = _managed_browser(shell, api, "owner-fixture", ORIGIN, tmp_path / "managed-browser.sqlite")
    transport = httpx.ASGITransport(app=listener)
    pairing = PREFIX + "/me/browser-pairing"
    projects = PREFIX + "/projects"
    # Chromium accepts Secure cookies on loopback HTTP. The HTTP client's
    # cookie jar needs HTTPS here, even though the app checks the HTTP origin.
    url = ORIGIN.replace("http:", "https:")
    async with (
        system.lifespan(),
        httpx.AsyncClient(transport=transport, base_url=url, headers=MUTATION | OWNER) as desktop,
        httpx.AsyncClient(transport=transport, base_url=url, headers=MUTATION) as browser,
        httpx.AsyncClient(transport=transport, base_url=url, headers=MUTATION) as other,
    ):
        desktop_id = (await desktop.post(projects, json={"name": "Desktop fixture"})).json()["id"]
        assert (await browser.get(projects)).status_code == 401
        assert (await browser.get(ROUTE)).json()["pairing"] is True
        assert (await browser.post(pairing + "/code")).status_code == 403
        code = (await desktop.post(pairing + "/code")).json()["code"]
        assert (await browser.post(pairing, json={"code": code}, headers={"Origin": "http://else.invalid"})).status_code == 403
        assert (await browser.post(pairing, json={"code": code})).status_code == 200
        assert (await other.post(pairing, json={"code": code})).status_code == 401
        assert (await browser.post(pairing + "/code")).status_code == 403
        assert (await browser.get(ROUTE)).json()["pairing_admin"] is False
        assert (await browser.get(projects + "/" + desktop_id)).status_code == 200
        browser_id = (await browser.post(projects, json={"name": "Browser fixture"})).json()["id"]
        assert (await desktop.get(projects + "/" + browser_id)).status_code == 200
        conversations = PREFIX + "/conversations"
        created = await desktop.post(conversations, json={"project_id": desktop_id, "title": "Shared conversation"})
        messages = conversations + "/" + created.json()["id"] + "/messages"
        for sender, receiver, question in ((desktop, browser, "From the desktop"), (browser, desktop, "From the browser")):
            submission = await sender.post(messages, json={"text": question}, headers={"Idempotency-Key": question})
            assert submission.status_code == 202
            assert (await system.worker().run_once()).status is TaskStatus.SUCCEEDED
            visible = (await receiver.get(messages)).json()["items"]
            assert {item["text"] for item in visible} >= {question, "A shared reply"}
        blocked = await browser.post(messages, json={"text": "No local handoff",
            "workspace_binding_id": "workspace_" + "0" * 32}, headers={"Idempotency-Key": "no-handoff"})
        assert blocked.status_code == 404 and "requires the desktop" in blocked.text
        assert (await browser.get(PREFIX + "/me/session")).json()["login_method"] == "local_session"
        desktop_skills = (await desktop.get(PREFIX + "/dialogue/skills")).json()
        browser_skills = (await browser.get(PREFIX + "/dialogue/skills")).json()
        assert desktop_skills["workspace_management"] == 1 and "workspace_management" not in browser_skills
        assert (await desktop.get(PREFIX + "/me/devices")).status_code == 200
        for private in ("/me/devices", "/me/local-session", "/device/v1/status", f"/projects/{desktop_id}/workspaces"):
            assert (await browser.get(PREFIX + private)).status_code == 404
        assert (await browser.get(projects, headers={"Authorization": "Bearer unrelated"})).status_code == 401
        assert (await browser.delete(ROUTE)).status_code == 200
        assert (await browser.get(projects)).status_code == 401
        assert (await desktop.get(projects + "/" + browser_id)).status_code == 200


@pytest.mark.asyncio
async def test_personal_device_alias_routes_only_device_calls_with_original_auth(tmp_path):
    owner_dir, shared_dir = tmp_path / "owner", tmp_path / "shared"
    owner_dir.mkdir()
    shared_dir.mkdir()
    clock = Clock()
    owner = _system(owner_dir, InMemoryRepositories(), clock)
    shared = _system(shared_dir, InMemoryRepositories(), clock)
    principal = {"scope_id": ACTOR.scope_id, "actor_id": ACTOR.actor_id}
    owner_auth = TokenAuth([{"sha256": token_digest("owner-fixture"), **principal},
                            {"sha256": token_digest("peer-fixture"), **(principal | {"actor_id": "peer"})}])
    shared_auth = TokenAuth([{"sha256": token_digest("shared-fixture"), **principal}])
    login_database = tmp_path / "oauth.sqlite"
    login = FeishuLogin("fixture", "fixture", ORIGIN, login_database, {})
    with closing(sqlite3.connect(login_database)) as db, db:
        db.execute("INSERT INTO login_sessions VALUES (?, ?, ?, ?, ?)",
                   (token_digest("signed-in-fixture"), "fixture", ACTOR.scope_id, ACTOR.actor_id, int(time.time()) + 600))
    cookie = {"Cookie": COOKIE + "=signed-in-fixture"}
    app = LoopbackPersonalSession(
        create_app(shared, shared_auth), create_app(owner, owner_auth, web_login=login), "owner-fixture",
        tmp_path / "browser.sqlite", "127.0.0.1:5187", web_login=True,
    )
    alias = "/personal-device"
    cli_base = "http://127.0.0.1:8190"
    async with (
        owner.lifespan(), shared.lifespan(),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=ORIGIN,
                          headers=cookie | {"Origin": ORIGIN}) as browser,
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=cli_base) as cli,
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app, client=("203.0.113.5", 4190)),
                          base_url=cli_base) as nonlocal_client,
    ):
        owner_id = await _project(browser, "Personal project")
        assert (await browser.get("/me/session")).json()["login_method"] == "feishu"
        pairing = await _issue(browser, owner_id)
        assert (await cli.post(PAIR, headers=_bearer(pairing["code"]))).status_code == 401
        assert (await browser.post(alias + PAIR)).status_code == 401
        paired = await cli.post(alias + PAIR, headers=_bearer(pairing["code"]))
        assert paired.status_code == 201
        assert (await cli.post(alias + PAIR, headers=_bearer(pairing["code"]))).status_code == 409
        credentials = _bearer(paired.json()["device_token"])
        assert (await cli.get(DEVICE_STATUS, headers=credentials)).status_code == 401
        assert (await cli.get(alias + DEVICE_STATUS, headers=credentials)).json()["device"]["project_id"] == owner_id
        assert (await cli.get(alias + DEVICE_STATUS, headers=OWNER)).status_code == 401
        assert (await nonlocal_client.get(alias + DEVICE_STATUS, headers=credentials)).status_code == 401

        proposal = await cli.post(alias + DIRECTORIES, headers=credentials, json={"directory_id": DIRECTORY, "alias": "Lab"})
        assert proposal.status_code == 201
        binding = proposal.json()
        assert (await browser.post(f"/projects/{owner_id}/workspaces/{binding['id']}/confirm",
                                   json={"expected_generation": binding["generation"]})).status_code == 200
        conversation = await browser.post("/conversations", json={"project_id": owner_id})
        assert conversation.status_code == 201
        wait = await _leave(browser, conversation.json()["id"], binding, "owner-wait")
        details = {"wait_id": wait["workspace_wait"]["id"]}
        assert (await browser.post(alias + DETAIL, headers=credentials, json=details)).status_code == 401
        assert (await cli.post(alias + DETAIL, headers=credentials | {"X-Dara-User-Authorization": "Bearer peer-fixture"},
                               json=details)).status_code == 404
        result = await cli.post(alias + DETAIL, headers=credentials | {"X-Dara-User-Authorization": OWNER["authorization"]},
                                json=details)
        assert result.status_code == 200 and result.json()["receipt"] == wait

        for path in (alias, alias + "/healthz", alias + "/projects", alias + "/device/v1/unknown"):
            assert (await browser.get(path, headers=OWNER)).status_code == 404
        assert (await cli.post(alias + DEVICE_STATUS, headers=credentials)).status_code == 404
        assert (await browser.get("/projects", headers=DEMO)).json()["items"] == []
        shared_project = await cli.post("/projects", headers=DEMO, json={"name": "Shared project"})
        assert shared_project.status_code == 201
        shared_pairing = await cli.post("/me/devices/pairings", headers=DEMO,
                                       json={"project_id": shared_project.json()["id"], "device_name": "Shared laptop"})
        assert shared_pairing.status_code == 201
        shared_code = _bearer(shared_pairing.json()["code"])
        assert (await cli.post(alias + PAIR, headers=shared_code)).status_code == 401
        assert (await cli.post(PAIR, headers=shared_code)).status_code == 201
