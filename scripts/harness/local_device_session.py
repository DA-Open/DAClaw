"""Opt-in app-level reachability for the owner of a loopback device bridge."""

import asyncio
from contextlib import closing
from hmac import compare_digest, digest
import os
from pathlib import Path
import re
from secrets import token_bytes, token_hex
import sqlite3
import stat
from urllib.parse import urlsplit

from fastapi import Request
from fastapi.responses import JSONResponse, PlainTextResponse, Response
import httpx
from pydantic import BaseModel, ConfigDict, StrictBool

from harness.contracts import InvalidTransition, NotFound


LOCAL_BRIDGE_PROBE = ("GET", "/device/v1/local-bridge-probe")
_NONCE = re.compile(r"[a-f0-9]{48}")
_HEADERS = {"Cache-Control": "no-store"}


class ConnectRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    explicit: StrictBool = False


class HostState:
    """Private installation data. It contains no document roots or browser tokens."""

    def __init__(self, folder: Path):
        self.path = folder / "folder-bridge.sqlite3"

    def _connect(self, *, read_only=False):
        if not read_only:
            self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        parent = self.path.parent.lstat()
        if (not stat.S_ISDIR(parent.st_mode) or getattr(parent, "st_file_attributes", 0) & 0x400
                or (os.name == "posix" and parent.st_mode & 0o022)):
            raise InvalidTransition("本机连接记录必须保存在私有目录中。")
        if not read_only:
            try:
                descriptor = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            except FileExistsError:
                pass
            else:
                os.close(descriptor)
        info = self.path.lstat()
        if (not stat.S_ISREG(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400
                or (os.name == "posix" and info.st_mode & 0o077)):
            raise InvalidTransition("本机连接记录必须为当前用户私有。")
        if read_only:
            return closing(sqlite3.connect(self.path.absolute().as_uri() + "?mode=ro", uri=True, timeout=3))
        return closing(sqlite3.connect(self.path, timeout=3))

    def automatic(self, owner_key):
        if not self.path.exists():
            return True
        with self._connect() as db:
            db.execute("CREATE TABLE IF NOT EXISTS disconnects (owner TEXT PRIMARY KEY)")
            return db.execute("SELECT 1 FROM disconnects WHERE owner = ?", (owner_key,)).fetchone() is None

    def set_automatic(self, owner_key, enabled):
        with self._connect() as db, db:
            db.execute("CREATE TABLE IF NOT EXISTS disconnects (owner TEXT PRIMARY KEY)")
            if enabled:
                db.execute("DELETE FROM disconnects WHERE owner = ?", (owner_key,))
            else:
                db.execute("INSERT OR IGNORE INTO disconnects VALUES (?)", (owner_key,))

    def identity_key(self):
        with self._connect() as db, db:
            db.execute("CREATE TABLE IF NOT EXISTS installation (id INTEGER PRIMARY KEY CHECK (id = 1), secret BLOB NOT NULL)")
            db.execute("INSERT OR IGNORE INTO installation VALUES (1, ?)", (token_bytes(32),))
            return db.execute("SELECT secret FROM installation WHERE id = 1").fetchone()[0]

    def existing_identity_key(self):
        if not self.path.exists():
            return None
        with self._connect(read_only=True) as db:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE name='installation' AND type='table'").fetchone():
                return None
            row = db.execute("SELECT secret FROM installation WHERE id = 1").fetchone()
            return row[0] if row else None


class LocalDeviceSession:
    def __init__(self, owner, host_state, server, clock):
        self.owner = owner
        self.host_state = host_state
        self.server = server
        self.clock = clock
        self.lock = asyncio.Lock()
        self.epoch = 0
        self.status = "disconnected"
        self.verified_at = None
        self.probe_secret = token_bytes(32)
        self.authority = urlsplit(server).netloc

    def _proof(self, purpose, nonce):
        return digest(self.probe_secret, (purpose + nonce).encode("ascii"), "sha256").hex()

    async def _live(self):
        nonce = token_hex(24)
        try:
            async with httpx.AsyncClient(timeout=2, trust_env=False) as client:
                result = await client.get(self.server + LOCAL_BRIDGE_PROBE[1], headers={
                    "X-Dara-Bridge-Nonce": nonce,
                    "X-Dara-Bridge-Proof": self._proof("challenge", nonce),
                })
            return result.status_code == 200 and compare_digest(
                result.content, self._proof("response", nonce).encode("ascii"),
            )
        except httpx.HTTPError:
            return False

    def probe_response(self, request):
        nonce = request.headers.get("x-dara-bridge-nonce", "")
        if (request.client is None or request.client.host != "127.0.0.1"
                or request.headers.get("host") != self.authority or not _NONCE.fullmatch(nonce)
                or not compare_digest(request.headers.get("x-dara-bridge-proof", "").encode("latin-1"),
                                      self._proof("challenge", nonce).encode("ascii"))):
            return Response(status_code=404, headers=_HEADERS)
        return PlainTextResponse(self._proof("response", nonce), headers=_HEADERS)

    async def _automatic(self):
        return await asyncio.to_thread(self.host_state.automatic, self.owner)

    def _view(self, auto):
        return JSONResponse({"status": self.status, "auto_connect": auto, "verified_at": self.verified_at}, headers=_HEADERS)

    def _reset(self, status):
        self.epoch += 1
        self.status = status
        self.verified_at = None

    async def _refresh(self):
        if await self._live():
            self.status = "connected"
            self.verified_at = self.clock().isoformat()
        else:
            self._reset("unavailable")

    async def view(self):
        async with self.lock:
            if self.status == "connected":
                await self._refresh()
            return self._view(await self._automatic())

    async def connect(self, explicit):
        async with self.lock:
            auto = await self._automatic()
            if not auto and not explicit:
                return self._view(False)
            if explicit and not auto:
                await asyncio.to_thread(self.host_state.set_automatic, self.owner, True)
            await self._refresh()
            return self._view(True)

    async def disconnect(self, *, manual):
        async with self.lock:
            self._reset("disconnected")
            if manual:
                await asyncio.to_thread(self.host_state.set_automatic, self.owner, False)
            return self._view(await self._automatic())

    async def require_live(self):
        # Callers serialize this check with disconnect. Picker I/O stays outside the lock.
        if self.status == "connected":
            await self._refresh()
        if self.status != "connected":
            raise InvalidTransition("请先连接本机。")
        return self.epoch

    async def legacy_selection_epoch(self):
        if not await self._automatic():
            raise InvalidTransition("本机已断开，请在设置中重新连接。")
        return self.epoch


def install_local_session(app, *, owner_key, folder, server, clock, available):
    parts = urlsplit(server)
    if parts.scheme != "http" or parts.hostname != "127.0.0.1" or not parts.port or (
        parts.username or parts.password or parts.query or parts.fragment
    ):
        raise ValueError("the personal device bridge requires an explicit loopback HTTP address")
    session = LocalDeviceSession(owner_key, HostState(folder), server.rstrip("/"), clock)

    def authorize(request):
        if not available(request):
            raise NotFound("此入口仅限本人版网页。")

    @app.middleware("http")
    async def local_bridge_probe(request, call_next):
        if (request.method, request.url.path) == LOCAL_BRIDGE_PROBE:
            return session.probe_response(request)
        return await call_next(request)

    @app.get("/me/local-session")
    async def app_local_status(request: Request):
        authorize(request)
        return await session.view()

    @app.post("/me/local-session/connect")
    async def app_local_connect(request: Request, data: ConnectRequest):
        authorize(request)
        return await session.connect(data.explicit)

    @app.delete("/me/local-session")
    async def app_local_disconnect(request: Request, reason: str = "manual"):
        authorize(request)
        if reason not in {"manual", "logout"}:
            raise InvalidTransition("未知的连接操作。")
        return await session.disconnect(manual=reason == "manual")

    app.state.local_session_available = available
    return session
