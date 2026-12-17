"""Real HTTP through the managed launcher and the website, with a synthetic Feishu response."""
import base64
from dataclasses import replace
from types import SimpleNamespace
from secrets import token_bytes
from secrets import token_urlsafe
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from fastapi import FastAPI, Request

from harness.api.app import create_app
from harness.api.auth import token_digest
from harness.api.desktop_login import DesktopAuth, DesktopLogin
from harness.api.feishu_login import FeishuLogin
from harness.contracts import InvalidTransition, utcnow
from harness.runtime.models.personal import PersonalModels
from scripts.harness import desktop_site
from scripts.harness.desktop_local_runtime import _managed_browser
from scripts.harness.local_personal_session import LoopbackPersonalSession
from scripts.harness.remote_folder_bridge import create_bridge

from ..fakes import ACTOR, Clock
from ..unit.test_repositories import repos
from .folder_bridge_fixture import Chooser, bound_socket
from .test_h3b_devices import _system
from .test_local_folder_bridge import _connect, _open, _selection
from .test_remote_local_folder_bridge import browser, build_files, listening


@pytest.mark.asyncio
async def test_shared_login_preserves_identity_and_isolates_authority(repos, tmp_path, monkeypatch):
    system = _system(tmp_path, repos, Clock(utcnow()))
    system.config = replace(system.config, remote_local_folders=True)
    assets, folder = build_files(tmp_path)
    opened = []
    monkeypatch.setattr(desktop_site, "open_site", opened.append)
    with bound_socket() as server, bound_socket() as shell:
        origin = f"http://127.0.0.1:{server.getsockname()[1]}"
        home = f"http://127.0.0.1:{shell.getsockname()[1]}"
        login = FeishuLogin("app", "fixture", origin, tmp_path / "login.sqlite", {"bound": ACTOR})

        async def identity(code, verifier):
            return code

        login.identity = identity
        state = tmp_path / "site"
        digest = desktop_site.enroll(state, ACTOR, origin, origin)
        login.desktop = DesktopLogin(login, ACTOR, digest)
        owner, local = token_urlsafe(), token_urlsafe()
        auth = DesktopAuth([dict(sha256=token_digest(owner), **ACTOR.model_dump())], login.desktop)
        system.personal_models = PersonalModels(system.dialogue.store, base64.urlsafe_b64encode(token_bytes(32)).decode())
        api = create_app(system, auth, web_login=login)
        router = LoopbackPersonalSession(api, api, owner, tmp_path / "sessions.sqlite",
                                         urlsplit(origin).netloc, web_login=True)
        async def proxy(scope, receive, send):
            if scope["type"] == "http":
                scope = scope | {"path": scope["path"].removeprefix("/api/harness")}
            await router(scope, receive, send)

        async with system.lifespan(), listening(proxy, server), httpx.AsyncClient(trust_env=False) as client:
            site = desktop_site.DesktopSite(state, client)
            bridge = create_bridge(origin, ACTOR, tmp_path / "folders", home, assets, chooser=Chooser(folder))
            managed = _managed_browser(bridge, api, local, home, None, site=site)
            async with listening(managed, shell), browser(home, local) as desktop, \
                    httpx.AsyncClient(base_url=origin + "/api/harness", trust_env=False, headers={"Origin": origin}) as web:
                assert (await desktop.get("/me/session")).status_code == 401
                assert (await client.get(home + "/api/harness/me/session")).status_code == 403
                assert (await client.get(home + "/api/harness/auth/feishu/session")).json()["site"] == origin
                assert (await desktop.post("/auth/feishu/start")).json()["pending"]
                assert not login.desktop.active()
                approve = opened[0]

                async def sign_in(code):
                    start = (await web.get(approve)).headers["location"]
                    provider = (await web.get(start)).headers["location"]
                    state = parse_qs(urlsplit(provider).query)["state"][0]
                    result = await web.get("/auth/feishu/callback", params={"code": code, "state": state})
                    assert result.headers["location"] == opened[0]

                await sign_in("wrong")
                assert "账号不匹配" in (await web.post(approve)).text
                assert not await site.active()
                await web.post("/auth/feishu/logout")
                await sign_in("bound")
                form = await web.get(approve)
                assert "确认登录" in form.text
                assert form.headers["referrer-policy"] == "same-origin"
                assert (await web.post(approve, headers={"Origin": "null"})).status_code == 403
                assert (await web.post(approve, headers={"Origin": "https://other.example"})).status_code == 403
                assert not await site.active()
                assert "已登录" in (await web.post(approve)).text
                assert "请求已结束" in (await web.post(approve)).text
                assert (await desktop.get("/me/session")).json() == (await web.get("/me/session")).json() == {
                    "account_id": ACTOR.account_id, "login_method": "feishu"}
                assert (await web.get("/local-folder/v1/capabilities")).status_code == 403
                assert (await web.get("/dialogue/skills")).json().get("local_session") is None
                provider = FastAPI()
                calls = []

                @provider.post("/chat/completions")
                async def complete(request: Request):
                    calls.append(await request.json())
                    assert request.headers["authorization"] == "Bearer " + config["api_key"]
                    return dict(id="fixture", model="demo-model", object="chat.completion", created=1,
                                choices=[dict(index=0, finish_reason="stop", message=dict(role="assistant", content="ok"))])

                @provider.get("/models")
                async def models():
                    return {"data": [{"id": "demo-model"}]}

                with bound_socket() as model_socket:
                    async with listening(provider, model_socket) as endpoint:
                        system.personal_models.test_endpoint = endpoint
                        config = dict(base_url=endpoint, api_key=token_urlsafe())
                        assert (await desktop.post("/me/model/list", json=config)).json() == {"items": ["demo-model"]}
                        result = await desktop.post("/me/model/profiles", json=dict(config, name="Work", model="demo-model"))
                        assert result.is_success
                        profiles = await web.get("/me/model/profiles")
                        assert profiles.json() == (await desktop.get("/me/model/profiles")).json()
                        assert profiles.json()["items"][0]["model"] == "demo-model"
                        assert config["api_key"] not in profiles.text
                        profile_id = profiles.json()["active_id"]
                        assert (await web.post("/me/model/evaluation", json={"profile_id": profile_id})).status_code == 403
                        assert (await desktop.post("/me/model/evaluation", json={"profile_id": profile_id})).status_code == 404
                        lab = desktop_site.DesktopEvaluations(ACTOR, tmp_path / "lab", site, features=None)
                        board = await lab.board(desktop=True)
                        assert board["default_profile"] == profile_id and board["model"] == "demo-model"
                        assert config["api_key"] not in str(board)
                        pin = await site.evaluation(ACTOR, profile_id)
                        assert pin["recipient"] == "127.0.0.1"
                        assert set(pin) == {"model", "revision", "recipient"}
                        plan = SimpleNamespace(public=dict(suite="gaia2-cli", profile_id=profile_id,
                                                           model="demo-model", effort="medium"),
                                               account_binding=pin["revision"], dependencies={})
                        async with lab._case_model(plan) as (deps, dispatch):
                            token = await dispatch()
                            assert token != config["api_key"]
                            target = deps["DARA_EVAL_DESKTOP_RELAY"] + "/chat/completions"
                            payload = dict(model="demo-model", reasoning_effort="medium",
                                           messages=[dict(role="user", content="fixture")])
                            assert (await client.post(target, json=payload)).status_code == 403
                            reply = await client.post(target, json=payload, headers={"Authorization": "Bearer " + token})
                            assert reply.json()["choices"][0]["message"]["content"] == "ok"
                            assert calls == [dict(payload, max_tokens=4096)]
                        changed = await web.patch("/me/model/profiles/" + profile_id,
                                                  json=dict(name="Work", base_url=endpoint, model="other-model"))
                        assert changed.is_success
                        with pytest.raises(InvalidTransition):
                            await lab._authorized(plan)
                        await lab.close()
                await _connect(desktop)
                selection = await _selection(desktop)
                result = await _open(desktop, selection, "site-open")
                assert result.status_code in (200, 201), result.text
                assert result.json()["project"]["id"] in (await web.get("/projects")).text
                assert (await desktop.post("/auth/feishu/logout")).status_code == 200
                assert (await desktop.get("/me/session")).status_code == 401
                assert (await web.get("/me/session")).status_code == 200
