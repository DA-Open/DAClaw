"""Sign an installed, same-machine desktop into the owner's Feishu account.

The deployment enrolls a random installation key by digest. The browser sees
only a one-time request id. A desktop cannot choose the account it acts as.
"""
from contextlib import closing
import hmac
import re
import secrets
import sqlite3
import time

from fastapi import Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

from .auth import TokenAuth, Unauthenticated, token_digest

DEVICE_ONLY = re.compile(
    r"/(?:personal-device|device/v1|local-folder/v1|me/(?:devices|local-[^/]+)|"
    r"projects/(?:open-local-folder|[^/]+/(?:local-[^/]+|workspaces|table-syncs)))"
    r"(?:/|$)"
)
HEADERS = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer",
           "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'none'; form-action 'self'"}


def _page(title, detail, button="", *, status=200):
    # Chromium omits the expected Origin on form POST with no-referrer.
    headers = {**HEADERS, "Referrer-Policy": "same-origin"} if button else HEADERS
    form = f'<form method="post"><button>{button}</button></form>' if button else ""
    return HTMLResponse(f"""<!doctype html><html lang="zh"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>DaraOS · 桌面登录</title>
<style>body{{font:16px/1.7 system-ui;background:#f7f7fc;color:#242035;padding:8vh 16px}}
main{{max-width:420px;margin:auto;background:white;padding:32px;border-radius:20px}}
button{{background:#5342d9;color:white;border:0;padding:12px 20px;border-radius:10px;font:inherit}}
strong{{color:#5342d9}}</style><main><strong>DaraOS</strong><h2>{title}</h2>
<p>{detail}</p>{form}</main></html>""", headers=headers, status_code=status)


class DesktopLogin:
    device_only = staticmethod(DEVICE_ONLY.match)

    def __init__(self, login, owner, installation_digest):
        if owner not in login.bindings.values() or not re.fullmatch("[a-f0-9]{64}", installation_digest):
            raise ValueError("desktop enrollment requires a bound account")
        self.login, self.owner, self.key = login, owner, installation_digest
        self.binding = token_digest("\0".join((login.app_id, login.origin, owner.scope_id, owner.actor_id, self.key)))
        with closing(self.db()) as db, db:
            db.execute("""CREATE TABLE IF NOT EXISTS desktop_access (
                binding TEXT PRIMARY KEY, challenge TEXT UNIQUE, expires INTEGER NOT NULL, approved INTEGER NOT NULL)""")

    def db(self):
        return sqlite3.connect(self.login.database, timeout=2)

    def enrolled(self, value):
        return value.startswith("Bearer dara-native-") and hmac.compare_digest(token_digest(value[7:]), self.key)

    def active(self):
        with closing(self.db()) as db:
            return bool(db.execute("SELECT 1 FROM desktop_access WHERE binding=? AND approved=1 AND expires>?",
                                   (self.binding, int(time.time()))).fetchone())

    def install(self, routes):
        @routes.api_route("/desktop/access", methods=["GET", "POST", "DELETE"])
        async def access(request: Request):
            if (not request.client or request.client.host != "127.0.0.1" or "origin" in request.headers
                    or "cookie" in request.headers or not self.enrolled(request.headers.get("authorization", ""))):
                return JSONResponse({}, status_code=403, headers=HEADERS)
            if request.method == "GET":
                return JSONResponse({"approved": self.active()}, headers=HEADERS)
            with closing(self.db()) as db, db:
                db.execute("DELETE FROM desktop_access WHERE binding=?", (self.binding,))
                if request.method == "DELETE":
                    return JSONResponse({"approved": False}, headers=HEADERS)
                code = secrets.token_hex(24)
                db.execute("INSERT INTO desktop_access VALUES(?,?,?,0)", (self.binding, code, int(time.time()) + 300))
            return JSONResponse({"request": code}, headers=HEADERS)

        @routes.api_route("/desktop", methods=["GET", "POST"])
        async def approve(request: Request):
            code = request.query_params.get("request", "")
            if request.headers.get("host") != self.login.authority or not re.fullmatch("[a-f0-9]{48}", code):
                return _page("登录链接无效", "请回到桌面应用重新发起登录。", status=400)
            now = int(time.time())
            condition = "WHERE binding=? AND challenge=? AND approved=0 AND expires>?"
            args = self.binding, code, now
            expired = _page("请求已结束", "请回到桌面应用重新发起登录。")
            with closing(self.db()) as db:
                if not db.execute("SELECT 1 FROM desktop_access " + condition, args).fetchone():
                    return expired
            actor = self.login.actor(request)
            if not actor and request.method == "GET":
                return RedirectResponse(self.login.origin + "/api/harness/auth/feishu/start?desktop=" + code,
                                        status_code=303, headers=HEADERS)
            if actor != self.owner:
                return _page("账号不匹配", "请使用这台设备绑定的飞书账号登录后重试。")
            if request.method == "GET":
                return _page("在本机登录 DaraOS？", "桌面应用将使用当前飞书账号的对话、项目和模型。文件夹仍需单独授权。若非本人操作，请关闭此页。", "确认登录桌面应用")
            if request.headers.get("origin") != self.login.origin:
                return _page("无法确认登录来源", "请从桌面应用重新打开浏览器，在原页面确认登录。", status=403)
            with closing(self.db()) as db, db:
                if not db.execute("UPDATE desktop_access SET approved=1, challenge=NULL, expires=? " + condition,
                                  (now + 30 * 86400, *args)).rowcount:
                    return expired
            return _page("已登录桌面应用", "现在可以返回 DaraOS，关闭此页面。")


class DesktopAuth(TokenAuth):
    def __init__(self, entries, desktop):
        super().__init__(entries)
        self.desktop = desktop

    def actor(self, authorization):
        if self.desktop.enrolled(authorization or ""):
            if not self.desktop.active():
                raise Unauthenticated("请先通过飞书登录桌面应用。")
            return self.desktop.owner
        return super().actor(authorization)
