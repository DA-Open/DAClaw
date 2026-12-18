"""Opt-in browser sessions for the loopback preview's verified personal account."""
from __future__ import annotations

import json
from contextlib import closing
from hmac import compare_digest
from http.cookies import CookieError, SimpleCookie
from pathlib import Path
import re
import secrets
import sqlite3
import time

from harness.api.auth import token_digest
from harness.api.device_exports import EXPORT_CALLS
from harness.api.fixed_jobs import FIXED_JOB_CALLS
from harness.api.local_devices import DEVICE_CALLS, EVIDENCE_CALLS, PAIR_CALL, WAIT_CALLS
from harness.api.table_sync import SYNC_CALLS
from harness.api.workspace_pages import SNAPSHOT_CALLS
from .local_device_session import LOCAL_BRIDGE_PROBE


_PAIRING_ALPHABET = "23456789ABCDEFGHJKLMNPQRSTUVWXYZ"
_PAIRING_PATTERN = re.compile(r"[23456789ABCDEFGHJKLMNPQRSTUVWXYZ]{8}")
_PERSONAL_DEVICE_PREFIX = "/personal-device"
_PERSONAL_DEVICE_CALLS = (
    {PAIR_CALL} | DEVICE_CALLS | EVIDENCE_CALLS | WAIT_CALLS | SYNC_CALLS | SNAPSHOT_CALLS | EXPORT_CALLS | FIXED_JOB_CALLS
    | {LOCAL_BRIDGE_PROBE}
)


def _prepare(database):
    with closing(sqlite3.connect(database)) as db, db:
        db.execute("CREATE TABLE IF NOT EXISTS browser_sessions (digest TEXT PRIMARY KEY, expires INTEGER NOT NULL)")
        db.execute("CREATE TABLE IF NOT EXISTS browser_pairing_codes (digest TEXT PRIMARY KEY, expires INTEGER NOT NULL, attempts INTEGER NOT NULL DEFAULT 0)")


def mint_pairing_code(database: Path) -> str:
    """Run only from the local Windows user account, outside HTTP."""
    _prepare(database)
    code = "".join(secrets.choice(_PAIRING_ALPHABET) for _ in range(8))
    with closing(sqlite3.connect(database)) as db, db:
        db.execute("DELETE FROM browser_pairing_codes")
        db.execute("INSERT INTO browser_pairing_codes(digest, expires) VALUES(?, ?)", (token_digest(code), int(time.time()) + 300))
    return code


class LoopbackPersonalSession:
    cookie = "dara_personal_session"
    lifetime = 90 * 24 * 60 * 60
    endpoint = "/me/browser-session"
    safe_methods = {"GET", "HEAD", "OPTIONS"}

    def __init__(self, normal, personal, bearer: str, database: Path, authority: str, *,
                 web_login=False, browser_can_mint=True):
        self.web_login = web_login
        self.browser_can_mint = browser_can_mint
        self.normal = normal
        self.personal = personal
        self.bearer = bearer
        self.fingerprint = token_digest(bearer)
        self.database = database
        self.authority = authority.encode("ascii")
        self.origin = b"http://" + self.authority
        _prepare(self.database)

    def _session(self, headers):
        parsed = SimpleCookie()
        try:
            parsed.load(headers.get(b"cookie", b"").decode("latin-1"))
        except CookieError:
            return None
        item = parsed.get(self.cookie)
        return item.value if item is not None and re.fullmatch(r"[A-Za-z0-9_-]{43}", item.value) else None

    def _known(self, value):
        if value is None:
            return False
        with closing(sqlite3.connect(self.database)) as db, db:
            result = db.execute("SELECT 1 FROM browser_sessions WHERE digest=? AND expires>?",
                                (token_digest(value), int(time.time()))).fetchone()
        return result is not None

    def _persist(self, value):
        now = int(time.time())
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute("DELETE FROM browser_sessions WHERE expires<=?", (now,))
            db.execute("INSERT OR REPLACE INTO browser_sessions(digest, expires) VALUES(?, ?)",
                       (token_digest(value), now + self.lifetime))

    def _revoke(self, value):
        if value is not None:
            with closing(sqlite3.connect(self.database)) as db, db:
                db.execute("DELETE FROM browser_sessions WHERE digest=?", (token_digest(value),))

    def _cookie_header(self, value, max_age):
        return (f"{self.cookie}={value}; Path=/api/harness; HttpOnly; Secure; SameSite=Strict; Max-Age={max_age}").encode("ascii")

    @staticmethod
    async def _respond(send, status, values, cookie=None):
        headers = [(b"content-type", b"application/json"), (b"cache-control", b"no-store")]
        if cookie is not None:
            headers.append((b"set-cookie", cookie))
        await send({"type": "http.response.start", "status": status, "headers": headers})
        await send({"type": "http.response.body", "body": json.dumps(values).encode()})

    async def _manage(self, send, method, *, valid_origin, explicit, by_cookie, value, valid):
        if method == "GET":
            if by_cookie:
                self._persist(value)
            values = {"available": explicit or by_cookie, "remembered": by_cookie or (explicit and valid), "pairing": not explicit}
            if not self.browser_can_mint:
                values["pairing_admin"] = explicit
            await self._respond(send, 200, values,
                                self._cookie_header(value, self.lifetime) if by_cookie else None)
        elif not valid_origin:
            await self._respond(send, 403, {"message": "请从本机 DaraOS 页面操作。"})
        elif method == "POST" and explicit:
            if not valid:
                value = secrets.token_urlsafe(32)
            self._persist(value)
            await self._respond(send, 200, {"available": True, "remembered": True},
                                self._cookie_header(value, self.lifetime))
        elif method == "DELETE":
            self._revoke(value)
            await self._respond(send, 200, {"available": explicit, "remembered": False}, self._cookie_header("", 0))
        else:
            await self._respond(send, 403, {"message": "请先连接已核验的本人账号。"})

    async def _pair(self, receive, send):
        body = b""
        while True:
            packet = await receive()
            if packet["type"] == "http.disconnect":
                return
            body += packet["body"]
            if len(body) > 256:
                await self._respond(send, 400, {"message": "配对码格式无效。"})
                return
            if not packet.get("more_body"):
                break
        try:
            submitted = json.loads(body)
            code = submitted.get("code") if isinstance(submitted, dict) else None
        except (UnicodeError, ValueError):
            code = None
        code = code.strip().upper().replace("-", "") if isinstance(code, str) else ""
        if not _PAIRING_PATTERN.fullmatch(code):
            await self._respond(send, 400, {"message": "请输入 8 位本人配对码。"})
            return

        now = int(time.time())
        with closing(sqlite3.connect(self.database)) as db, db:
            claimed = db.execute("DELETE FROM browser_pairing_codes WHERE digest=? AND expires>? AND attempts<8",
                                 (token_digest(code), now)).rowcount
            if not claimed:
                db.execute("UPDATE browser_pairing_codes SET attempts=attempts+1 WHERE expires>? AND attempts<8", (now,))
            else:
                value = secrets.token_urlsafe(32)
                db.execute("DELETE FROM browser_sessions WHERE expires<=?", (now,))
                db.execute("INSERT INTO browser_sessions(digest, expires) VALUES(?, ?)",
                           (token_digest(value), now + self.lifetime))
        if not claimed:
            await self._respond(send, 401, {"message": "配对码无效、已使用或已过期，请从本人网页生成新码。"})
            return
        await self._respond(send, 200, {"available": True, "remembered": True}, self._cookie_header(value, self.lifetime))

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.normal(scope, receive, send)
            return
        path = scope["path"]
        if self.web_login and (path == _PERSONAL_DEVICE_PREFIX or path.startswith(_PERSONAL_DEVICE_PREFIX + "/")):
            device_path = path.removeprefix(_PERSONAL_DEVICE_PREFIX)
            if (scope["method"], device_path) not in _PERSONAL_DEVICE_CALLS:
                await self._respond(send, 404, {"message": "未找到设备接口。"})
                return
            # The device API still owns transport checks and both credentials.
            headers = [(name, value) for name, value in scope["headers"] if name != b"cookie"]
            await self.personal(
                scope | {"path": device_path, "raw_path": device_path.encode("ascii"), "headers": headers},
                receive, send,
            )
            return
        headers = dict(scope["headers"])
        auth = headers.get(b"authorization", b"")
        explicit = auth.startswith(b"Bearer ") and compare_digest(token_digest(auth[7:].decode("latin-1")), self.fingerprint)
        local_browser = headers.get(b"host") == self.authority and headers.get(b"sec-fetch-site") in {b"same-origin", b"none"}
        valid_origin = local_browser and headers.get(b"origin") == self.origin
        value = self._session(headers) if local_browser else None
        valid = self._known(value)
        by_cookie = valid and not auth
        method = scope["method"]
        # The managed preview routes browser login to the private database. Its API
        # validates the OAuth session itself; never translate this cookie into the owner bearer.
        native = b"Bearer dara-native-"
        if self.web_login and (auth.startswith(native) or headers.get(b"x-dara-user-authorization", b"").startswith(native)
                               or scope["path"].startswith("/auth/feishu/") or
                               (not auth and not scope["path"].startswith("/me/browser-") and
                                re.search(rb"(?:^|;\s*)dara_web_session=", headers.get(b"cookie", b"")))):
            await self.personal(scope, receive, send)
        elif scope["path"] == "/me/browser-pairing/code" and local_browser:
            if method == "POST" and valid_origin and (explicit or by_cookie and self.browser_can_mint):
                await self._respond(send, 200, {"code": mint_pairing_code(self.database)})
            else:
                await self._respond(send, 403, {"message": "请在已连接的本人网页生成配对码。"})
        elif scope["path"] == "/me/browser-pairing" and local_browser:
            if method == "POST" and valid_origin and not auth:
                await self._pair(receive, send)
            else:
                await self._respond(send, 403, {"message": "请切换到登录页，从本机 DaraOS 页面配对。"})
        elif scope["path"] == self.endpoint and local_browser:
            await self._manage(send, method, valid_origin=valid_origin, explicit=explicit, by_cookie=by_cookie,
                               value=value, valid=valid)
        elif explicit:
            await self.personal(scope, receive, send)
        elif not by_cookie:
            await self.normal(scope, receive, send)
        elif method not in self.safe_methods and not valid_origin:
            await self._respond(send, 403, {"message": "请从本机 DaraOS 页面操作。"})
        else:
            token = (b"authorization", b"Bearer " + self.bearer.encode("ascii"))
            await self.personal(scope | {"headers": [*scope["headers"], token], "dara.login_method": "local_session"}, receive, send)
