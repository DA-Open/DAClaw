"""Optional desktop client for the local Feishu site. Never start a second database."""
import asyncio
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import sys

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response
import httpx

from harness.api import errors, research_evaluations
from harness.api.auth import token_digest
from harness.api.desktop_login import DesktopAuth, DesktopLogin
from harness.contracts import Actor, InvalidTransition
from harness.evaluation_profile import product_profile
from scripts.harness.desktop_evaluations import DesktopEvaluations
from scripts.harness.desktop_runtime_state import _data_protection, private_directory
from scripts.harness.remote_folder_bridge import create_bridge

PREFIX = "/api/harness/auth/feishu"
ACCESS = "/auth/feishu/desktop/access"
NO_STORE = {"Cache-Control": "no-store"}


def _origin(value):
    if not re.fullmatch(r"http://127[.]0[.]0[.]1:[1-9][0-9]{0,4}", value) or int(value.split(":")[-1]) > 65535:
        raise ValueError("expected a loopback service")
    return value


def enroll(folder: Path, owner: Actor, web: str, api: str):
    """Called once by the local installer. Only the digest goes to the site's operator."""
    private_directory(folder)
    key = "dara-native-" + secrets.token_hex(32)
    profile = dict(web=_origin(web), api=_origin(api), scope_id=owner.scope_id, actor_id=owner.actor_id,
                   installation=_data_protection(key.encode(), protect=True).hex())
    path = folder / "desktop-site.json"
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as output:
        json.dump(profile, output)
    return token_digest(key)


def configure_local_site(login, entries, folder: Path, api: str):
    """Provision one locally managed desktop, pinned to this site's sole bound owner."""
    if len(login.bindings) != 1 or not folder.is_absolute():
        raise ValueError("choose one bound Feishu identity and an absolute desktop directory")
    owner, = login.bindings.values()
    site_path = folder / "desktop-site.json"
    digest_path = login.database.with_suffix(".desktop-sha256")
    if not digest_path.exists():
        digest = enroll(folder, owner, login.origin, api)
        with digest_path.open("x", encoding="ascii") as out:
            out.write(digest)
    profile = json.loads(site_path.read_text(encoding="utf-8"))
    if (profile["scope_id"], profile["actor_id"], profile["web"], profile["api"]) != (
            owner.scope_id, owner.actor_id, login.origin, api):
        raise ValueError("existing desktop belongs to a different site")
    login.desktop = DesktopLogin(login, owner, digest_path.read_text(encoding="ascii").strip())
    return DesktopAuth(entries, login.desktop)


def open_site(url):
    if sys.platform == "win32":
        os.startfile(url)
    elif sys.platform == "darwin":
        subprocess.run(["/usr/bin/open", url], check=True, timeout=10)
    else:
        raise OSError("unsupported desktop")


class DesktopSite:
    def __init__(self, folder, client):
        data = json.loads((folder / "desktop-site.json").read_text(encoding="utf-8"))
        self.web, self.api = _origin(data["web"]), _origin(data["api"])
        self.owner = Actor(scope_id=data["scope_id"], actor_id=data["actor_id"])
        key = _data_protection(bytes.fromhex(data["installation"]), protect=False).decode("ascii")
        if not re.fullmatch(r"dara-native-[0-9a-f]{64}", key):
            raise ValueError("invalid enrollment")
        self._auth = "Bearer " + key
        self.client = client

    def authorize(self, scope):
        headers = [(k, v) for k, v in scope["headers"] if k not in (b"authorization", b"cookie", b"x-dara-user-authorization")]
        return scope | {"headers": headers + [(b"authorization", self._auth.encode("ascii"))]}

    async def request(self, method, path=ACCESS):
        response = await self.client.request(method, self.api + path, headers={"Authorization": self._auth})
        response.raise_for_status()
        return response.json()

    async def active(self):
        try:
            return (await self.request("GET")).get("approved") is True
        except (httpx.HTTPError, ValueError):
            return False

    async def profiles(self, actor):
        if actor != self.owner:
            raise InvalidTransition("账号已变更。")
        return await self.request("GET", "/me/model/profiles")

    async def evaluation(self, actor, profile_id, **params):
        if actor != self.owner:
            raise InvalidTransition("账号已变更。")
        try:
            response = await self.client.post(self.api + "/me/model/evaluation",
                headers={"Authorization": self._auth}, json=dict(profile_id=profile_id, **params), timeout=50)
            response.raise_for_status()
            return response.json()
        except (httpx.HTTPError, ValueError):
            raise InvalidTransition("无法使用所选账号模型，请检查配置并重新确认。") from None

    async def browser(self, path, scope, receive, send):
        # The temporary bridge URL is never a second browser login.
        response = (JSONResponse({"enabled": True, "site": self.web}, headers=NO_STORE)
                    if path == PREFIX + "/session" and scope["method"] == "GET" else Response(status_code=403))
        await response(scope, receive, send)

    async def handle(self, path, scope, receive, send):
        method = scope["method"]
        try:
            if path == PREFIX + "/session" and method == "GET":
                result = {"enabled": True, "desktop": True, "remembered": await self.active()}
            elif path == PREFIX + "/start" and method == "POST":
                code = (await self.request("POST"))["request"]
                if not re.fullmatch("[a-f0-9]{48}", code):
                    raise ValueError
                await asyncio.to_thread(open_site, self.web + PREFIX + "/desktop?request=" + code)
                result = {"pending": True}
            elif path == PREFIX + "/logout" and method == "POST":
                await self.request("DELETE")
                result = {"remembered": False}
            elif path == "/api/harness/me/browser-session":
                result = {"available": False, "remembered": False}
            elif (path.startswith("/api/harness/me/browser-pairing") or path.startswith(PREFIX + "/")
                  or path.startswith("/api/harness/me/model/evaluation")):
                await Response(status_code=404)(scope, receive, send)
                return True
            elif path == "/api/harness/research/evaluations/workbench" and not await self.active():
                await Response(status_code=401)(scope, receive, send)
                return True
            else:
                return False
            response = JSONResponse(result, headers=NO_STORE)
        except (httpx.HTTPError, OSError, ValueError, KeyError, subprocess.SubprocessError):
            response = JSONResponse({"message": "请先启动本机的 DaraOS 网页服务，再重试飞书登录。"},
                                    status_code=503, headers=NO_STORE)
        await response(scope, receive, send)
        return True


class SiteWorkbench:
    def __init__(self, site, lab):
        self.site, self.local = site, lab

    async def workbench(self, actor, *, desktop):
        board = await self.local.board(desktop=desktop)
        published = await self.site.request("GET", "/research/evaluations/workbench")
        known = {row["id"] for row in board["results"]}
        board["results"].extend(row for row in published["results"] if row["id"] not in known)
        board["results"].sort(key=lambda row: row["updated_at"], reverse=True)
        return board


async def serve_shared(folder, web_dist, token, nonce, stop, evaluation_key):
    from scripts.harness.desktop_local_runtime import _listener, _managed_browser, _origin as socket_origin, _server

    async with httpx.AsyncClient(trust_env=False, timeout=8, follow_redirects=False) as client:
        site = DesktopSite(folder, client)
        lab = DesktopEvaluations(site.owner, folder / "evaluations", site,
                                 features=product_profile(None, None), environment_key=evaluation_key)
        private_directory(folder / "device")
        api = FastAPI()
        errors.install(api)
        api.include_router(research_evaluations.routes(SiteWorkbench(site, lab)))

        @api.middleware("http")
        async def identity(request: Request, call_next):
            request.state.actor = site.owner
            return await call_next(request)

        with _listener() as sock:
            origin = socket_origin(sock)
            bridge = create_bridge(site.api, site.owner, folder / "device", origin, web_dist)
            managed = _managed_browser(bridge, api, token, origin, None, lab, site)
            server = _server(managed)
            serving = asyncio.create_task(server.serve(sockets=[sock]))
            shutdown = asyncio.create_task(stop.wait())
            try:
                async with asyncio.timeout(20):
                    while not server.started:
                        if serving.done() or stop.is_set():
                            return
                        await asyncio.sleep(.05)
                print("DARA_DESKTOP_READY " + json.dumps({"origin": origin, "nonce": nonce}), flush=True)
                await asyncio.wait({serving, shutdown}, return_when=asyncio.FIRST_COMPLETED)
            finally:
                server.should_exit = True
                shutdown.cancel()
                await lab.close()
                await asyncio.gather(serving, shutdown, return_exceptions=True)
