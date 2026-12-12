"""Loopback browser persistence and isolation across authenticated accounts."""
import asyncio

from fastapi import FastAPI, Request
import httpx
import pytest

from scripts.harness.local_personal_session import LoopbackPersonalSession, mint_pairing_code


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
