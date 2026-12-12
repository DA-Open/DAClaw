"""Exercise the website cookie and normal API authentication with only Feishu identity lookup stubbed."""
from urllib.parse import parse_qs, urlsplit
import json

from fastapi import Request
import httpx
import pytest

from harness.api.app import create_app
from harness.api.auth import TokenAuth, token_digest
from harness.api.feishu_login import COOKIE_PATH, ROOT, FeishuLogin
from harness.app import build_system
from harness.config import HarnessConfig
from harness.contracts import Actor
from harness.runtime.models import ScriptedModelAdapter
from harness.storage.memory import InMemoryRepositories
from harness.personal.web_page import PageSnapshot

ORIGIN = "https://dara.test"
BASE = COOKIE_PATH + ROOT
OWNER = Actor(scope_id="existing", actor_id="owner")


def site(tmp_path, system=None):
    login = FeishuLogin("cli_test", "fixture", ORIGIN, tmp_path / "sessions", {"ou_a": OWNER})

    async def identity(code, verifier):
        assert len(verifier) >= 43
        return {"owner-code": "ou_a", "second-code": "ou_b"}[code]

    login.identity = identity
    system = system or build_system(HarnessConfig(artifact_root=tmp_path / "artifacts"), ScriptedModelAdapter([]))
    auth = TokenAuth([{"sha256": token_digest("fixture-bearer"), **OWNER.model_dump()}])
    api = create_app(system, auth, web_login=login)

    @api.api_route("/who", methods=["GET", "POST"])
    async def who(request: Request):
        return request.state.actor

    # Production reverse proxy strips the prefix before passing the path to Harness.
    async def upstream(scope, receive, send):
        await api(scope | {"path": scope["path"].removeprefix(COOKIE_PATH)}, receive, send)
    return httpx.ASGITransport(app=upstream)


async def start(browser):
    response = await browser.get(BASE + "/start")
    target = urlsplit(response.headers["location"])
    query = parse_qs(target.query)
    assert target.netloc == "accounts.feishu.cn" and query["code_challenge_method"] == ["S256"]
    assert query["redirect_uri"] == [ORIGIN + BASE + "/callback"]
    return query["state"][0]


@pytest.mark.asyncio
async def test_login_existing_new_restart_and_signout(tmp_path):
    transport = site(tmp_path)
    who = COOKIE_PATH + "/who"
    async with (httpx.AsyncClient(transport=transport, base_url=ORIGIN) as a,
                httpx.AsyncClient(transport=transport, base_url=ORIGIN) as b):
        assert (await a.get(who)).status_code == 401
        state = await start(a)
        params = {"state": state, "code": "owner-code"}
        assert (await b.get(BASE + "/callback", params=params)).headers["location"].endswith("?login=expired")
        response = await a.get(BASE + "/callback", params=params)
        assert response.headers["location"] == ORIGIN + "/"
        assert (await a.get(who)).json() == OWNER.model_dump()
        assert (await a.get(BASE + "/callback", params=params)).headers["location"].endswith("?login=expired")
        assert (await a.post(who, headers={"Origin": "https://unrelated.test"})).status_code == 403
        assert (await a.post(who, headers={"Origin": ORIGIN})).status_code == 200
        await b.get(BASE + "/callback", params={"state": await start(b), "code": "second-code"})
        second = (await b.get(who)).json()
        assert second["scope_id"] != OWNER.scope_id and second["actor_id"] != OWNER.actor_id
        assert (await b.get(who, headers={"Authorization": "Bearer fixture-bearer"})).json() == OWNER.model_dump()
        async with httpx.AsyncClient(transport=site(tmp_path), base_url=ORIGIN, cookies=b.cookies) as reopened:
            assert (await reopened.get(who)).json() == second
            assert (await reopened.post(BASE + "/logout", headers={"Origin": ORIGIN})).status_code == 200
        assert (await b.get(who)).status_code == 401
        await b.get(BASE + "/callback", params={"state": await start(b), "code": "second-code"})
        assert (await b.get(who)).json() == second
        assert (await a.get(who)).json() == OWNER.model_dump()


@pytest.mark.asyncio
async def test_new_account_can_only_run_web_watches_after_account_grant(tmp_path):
    repos = InMemoryRepositories()
    policy = tmp_path / "policy.yaml"
    config = HarnessConfig(artifact_root=tmp_path / "artifacts", policy_file=policy)
    entries = [{"sha256": token_digest("fixture-bearer"), **OWNER.model_dump()}]

    def server(account_ids):
        policy.write_text(json.dumps({"tokens": entries, "web_watch_accounts": account_ids}), encoding="utf-8")
        system = build_system(config, ScriptedModelAdapter([]), repos=repos)
        return system, site(tmp_path, system)

    watches = COOKIE_PATH + "/me/web-watches"
    session = COOKIE_PATH + "/me/session"
    bots = COOKIE_PATH + "/me/feishu/bots"
    rule = {"name": "实验室公告", "url": "https://example.org/news", "interval_minutes": 15}
    _, transport = server([])
    async with httpx.AsyncClient(transport=transport, base_url=ORIGIN, headers={"Origin": ORIGIN}) as browser:
        await browser.get(BASE + "/callback", params={"state": await start(browser), "code": "owner-code"})
        assert (await browser.get(session)).json() == {"login_method": "feishu", "account_id": OWNER.account_id}
        assert (await browser.get(session, headers={"Authorization": "Bearer fixture-bearer"})).json()["login_method"] == "bearer"
        owner_rule = (await browser.post(watches, json=rule)).json()
        assert owner_rule["last_status"] == "pending"
        assert (await browser.post(BASE + "/logout")).status_code == 200
        assert (await browser.get(session)).status_code == 401
        await browser.get(BASE + "/callback", params={"state": await start(browser), "code": "second-code"})
        peer_id = (await browser.get(session)).json()["account_id"]
        assert peer_id != OWNER.account_id
        availability = (await browser.get(watches)).json()
        assert availability["can_schedule"] is False and availability["items"] == []
        denied = await browser.post(watches, json=rule)
        assert denied.status_code == 403 and denied.json()["message"] == availability["unavailable_reason"]
        cookies = browser.cookies

    system, transport = server([peer_id])
    async with httpx.AsyncClient(transport=transport, base_url=ORIGIN, cookies=cookies, headers={"Origin": ORIGIN}) as peer:
        assert (await peer.get(watches)).json()["can_schedule"] is True
        assert not (await peer.get(bots)).json()["enabled"]
        assert (await peer.delete(watches + "/" + owner_rule["id"])).status_code == 404
        peer_rule = (await peer.post(watches, json=rule)).json()
        async def read_page(url):
            assert url == rule["url"]
            return PageSnapshot("公告", "开学日程", "b" * 64)
        system.scheduler.web_watches.reader = read_page
        await system.scheduler.web_watches.tick()
        checked, = (await peer.get(watches)).json()["items"]
        assert checked["id"] == peer_rule["id"] and checked["last_status"] == "baseline"

    _, transport = server([])
    async with httpx.AsyncClient(transport=transport, base_url=ORIGIN, cookies=cookies, headers={"Origin": ORIGIN}) as peer:
        path = watches + "/" + peer_rule["id"]
        assert (await peer.patch(path, json={"paused": True})).status_code == 200
        assert (await peer.patch(path, json={"paused": False})).status_code == 403
        assert (await peer.delete(path)).status_code == 200
