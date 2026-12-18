"""Web sign-in with a Feishu application. Provider tokens are used only during the callback."""
from __future__ import annotations

import base64
from contextlib import closing
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
import time
from urllib.parse import urlencode, urlsplit

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, RedirectResponse
import httpx

from ..contracts import Actor

ROOT = "/auth/feishu"
PUBLIC = {ROOT + suffix for suffix in ("/start", "/callback", "/session", "/logout")}
COOKIE = "dara_web_session"
DESKTOP_RETURN = "dara_desktop_return"
FLOW = "dara_feishu_flow"
COOKIE_PATH = "/api/harness"
SESSION_SECONDS = 30 * 86400
PRIVATE_HEADERS = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"}


def digest(value):
    return sha256(value.encode()).hexdigest()


def configured_login():
    keys = ("APP_ID", "APP_SECRET", "ORIGIN", "DATABASE")
    values = [os.getenv("DARAOS_LOGIN_FEISHU_" + key) for key in keys]
    if not any(values):
        return None
    if not all(values):
        raise ValueError("Feishu login requires APP_ID, APP_SECRET, ORIGIN and DATABASE")
    app_id, secret, origin, database = values
    bindings = {}
    path = os.getenv("DARAOS_LOGIN_FEISHU_BINDINGS")
    if path:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        if data["app_id"] != app_id:
            raise ValueError("login bindings belong to a different Feishu application")
        bindings = {key: Actor(**actor) for key, actor in data["accounts"].items()}
    return FeishuLogin(app_id, secret, origin, database, bindings)


async def verified_open_id(app_id, secret, callback, code, verifier):
    async with httpx.AsyncClient(timeout=12) as client:
        token = await client.post("https://open.feishu.cn/open-apis/authen/v2/oauth/token", json={
            "grant_type": "authorization_code", "client_id": app_id, "client_secret": secret,
            "redirect_uri": callback, "code": code, "code_verifier": verifier,
        })
        token.raise_for_status()
        access = token.json()["access_token"]
        if not isinstance(access, str) or not access:
            raise ValueError("missing user token")
        info = await client.get("https://open.feishu.cn/open-apis/authen/v1/user_info",
                                headers={"Authorization": "Bearer " + access})
        info.raise_for_status()
        result = info.json()
        if result["code"] != 0 or not re.fullmatch(r"ou_[a-zA-Z0-9_-]{1,128}", result["data"]["open_id"]):
            raise ValueError("missing verified user")
        return result["data"]["open_id"]

class FeishuLogin:
    def __init__(self, app_id, secret, origin, database, bindings):
        self.origin = origin.rstrip("/")
        url = urlsplit(self.origin)
        local = url.scheme == "http" and url.hostname in {"localhost", "127.0.0.1", "::1"}
        if not url.hostname or url.username is not None or url.password is not None or url.path or url.query or url.fragment or (url.scheme != "https" and not local):
            raise ValueError("login origin must be an HTTPS origin or loopback HTTP")
        self.desktop = None
        self.secure = not local
        self.authority = url.netloc
        self.app_id = app_id
        self.secret = secret
        self.callback = self.origin + COOKIE_PATH + ROOT + "/callback"
        self.database = Path(database)
        self.bindings = dict(bindings)
        with closing(sqlite3.connect(self.database)) as db, db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS login_flows (
                    state TEXT PRIMARY KEY, browser TEXT NOT NULL, expires INTEGER NOT NULL);
                CREATE TABLE IF NOT EXISTS login_sessions (
                    token TEXT PRIMARY KEY, app TEXT NOT NULL, scope TEXT NOT NULL,
                    actor TEXT NOT NULL, expires INTEGER NOT NULL);
            """)

    def actor(self, request):
        value = request.cookies.get(COOKIE)
        if not value or request.headers.get("host") != self.authority:
            return None
        with closing(sqlite3.connect(self.database)) as db:
            row = db.execute("SELECT scope, actor FROM login_sessions WHERE token=? AND app=? AND expires>?",
                             (digest(value), self.app_id, int(time.time()))).fetchone()
        return Actor(scope_id=row[0], actor_id=row[1]) if row else None

    def cookie(self, response, name, value, seconds, same_site):
        response.set_cookie(name, value, path=COOKIE_PATH, httponly=True, secure=self.secure,
                            samesite=same_site, max_age=seconds)

    async def identity(self, code, verifier):
        return await verified_open_id(self.app_id, self.secret, self.callback, code, verifier)

    def router(self):
        routes = APIRouter(prefix=ROOT)
        if self.desktop:
            self.desktop.install(routes)

        @routes.get("/session")
        async def status(request: Request):
            remembered = bool(self.actor(request))
            result = {"enabled": True, "remembered": remembered}
            if self.desktop:
                result["shared"] = True
            response = JSONResponse(result, headers=PRIVATE_HEADERS)
            if not remembered and COOKIE in request.cookies:
                self.cookie(response, COOKIE, "", 0, "lax")
            return response

        @routes.get("/start")
        async def start(request: Request):
            if request.headers.get("host") != self.authority:
                return JSONResponse({"message": "请从已配置的 DaraOS 网址登录。"}, status_code=400)
            state, verifier = secrets.token_urlsafe(32), secrets.token_urlsafe(48)
            now = int(time.time())
            with closing(sqlite3.connect(self.database)) as db, db:
                db.execute("DELETE FROM login_flows WHERE expires<=?", (now,))
                db.execute("INSERT INTO login_flows VALUES(?, ?, ?)", (digest(state), digest(verifier), now + 600))
            challenge = base64.urlsafe_b64encode(sha256(verifier.encode()).digest()).decode().rstrip("=")
            query = urlencode({"client_id": self.app_id, "response_type": "code", "redirect_uri": self.callback,
                               "state": state, "code_challenge": challenge, "code_challenge_method": "S256"})
            response = RedirectResponse("https://accounts.feishu.cn/open-apis/authen/v1/authorize?" + query,
                                        status_code=303, headers=PRIVATE_HEADERS)
            self.cookie(response, FLOW, verifier, 600, "lax")
            target = request.query_params.get("desktop", "")
            if self.desktop and re.fullmatch("[a-f0-9]{48}", target):
                self.cookie(response, DESKTOP_RETURN, digest(state) + "." + target, 600, "lax")
            return response

        @routes.get("/callback")
        async def callback(request: Request):
            params = request.query_params
            verifier = request.cookies.get(FLOW, "")
            if request.headers.get("host") != self.authority:
                return JSONResponse({"message": "登录回调地址不匹配。"}, status_code=400)
            now = int(time.time())
            with closing(sqlite3.connect(self.database)) as db, db:
                claimed = db.execute("DELETE FROM login_flows WHERE state=? AND browser=? AND expires>?",
                                     (digest(params.get("state", "")), digest(verifier), now)).rowcount
            def finish(reason=""):
                path = "/" + ("?login=" + reason if reason else "")
                flow, _, target = request.cookies.get(DESKTOP_RETURN, "").partition(".")
                if (self.desktop and not reason and flow == digest(params.get("state", ""))
                        and re.fullmatch("[a-f0-9]{48}", target)):
                    path = COOKIE_PATH + ROOT + "/desktop?request=" + target
                response = RedirectResponse(self.origin + path, status_code=303, headers=PRIVATE_HEADERS)
                if self.desktop:
                    self.cookie(response, DESKTOP_RETURN, "", 0, "lax")
                self.cookie(response, FLOW, "", 0, "lax")
                return response

            if not claimed:
                return finish("expired")
            if params.get("error") or not params.get("code"):
                return finish("cancelled")
            try:
                open_id = await self.identity(params["code"], verifier)
            except (httpx.HTTPError, ValueError, TypeError, KeyError):
                return finish("failed")
            actor = self.bindings.get(open_id)
            if actor is None:
                identity = "fs_" + digest(self.app_id + "/" + open_id)
                actor = Actor(scope_id=identity, actor_id=identity)
            token = secrets.token_urlsafe(32)
            with closing(sqlite3.connect(self.database)) as db, db:
                db.execute("DELETE FROM login_sessions WHERE expires<=? OR token=?",
                           (now, digest(request.cookies.get(COOKIE, ""))))
                db.execute("INSERT INTO login_sessions VALUES(?, ?, ?, ?, ?)",
                           (digest(token), self.app_id, actor.scope_id, actor.actor_id, now + SESSION_SECONDS))
            response = finish()
            self.cookie(response, COOKIE, token, SESSION_SECONDS, "lax")
            return response

        @routes.post("/logout")
        async def logout(request: Request):
            if request.headers.get("origin") != self.origin or request.headers.get("host") != self.authority:
                return JSONResponse({"message": "请从当前网站退出账号。"}, status_code=403)
            with closing(sqlite3.connect(self.database)) as db, db:
                db.execute("DELETE FROM login_sessions WHERE token=?", (digest(request.cookies.get(COOKIE, "")),))
            response = JSONResponse({"remembered": False}, headers=PRIVATE_HEADERS)
            self.cookie(response, COOKIE, "", 0, "lax")
            return response

        return routes
