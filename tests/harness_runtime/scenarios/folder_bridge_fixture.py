"""An isolated, real loopback server with the personal browser/device route split."""

import asyncio
from collections import deque
from contextlib import asynccontextmanager, contextmanager
from secrets import token_urlsafe
import socket

import httpx
import uvicorn

from harness.api.app import create_app
from harness.api.auth import TokenAuth, token_digest
from scripts.harness.local_personal_session import LoopbackPersonalSession

from ..fakes import ACTOR


class Chooser:
    def __init__(self, *choices):
        self.choices = deque(choices)
        self.count = 0

    def __call__(self):
        self.count += 1
        choice = self.choices.popleft()
        return choice() if callable(choice) else choice


class Wire:
    def __init__(self, app):
        self.app = app
        self.calls = []
        self.reject = set()
        self.drop_once = set()

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        key = (scope["method"], scope["path"])
        self.calls.append(key)
        if key in self.reject:
            await send({"type": "http.response.start", "status": 503, "headers": [(b"content-length", b"0")]})
            await send({"type": "http.response.body", "body": b""})
            return
        if key not in self.drop_once:
            return await self.app(scope, receive, send)
        self.drop_once.remove(key)

        async def send_without_body(message):
            # Keep the headers, then let Uvicorn close the socket before the
            # client gets the body. The actual operation has already committed.
            if message["type"] == "http.response.start":
                assert message["status"] < 300
                await send(message)

        await self.app(scope, receive, send_without_body)


@contextmanager
def bound_socket(port=0):
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(("127.0.0.1", port))
        sock.listen(32)
        yield sock


@asynccontextmanager
async def serve(system, listener, folder, chooser, *, installed=True):
    credentials = [token_urlsafe() for _ in range(2)]
    tokens = [
        {"sha256": token_digest(token), "scope_id": ACTOR.scope_id, "actor_id": actor}
        for token, actor in zip(credentials, (ACTOR.actor_id, "peer"), strict=True)
    ]
    host = f"127.0.0.1:{listener.getsockname()[1]}"
    origin = "http://" + host
    auth = TokenAuth(tokens)
    personal = create_app(system, auth)
    if installed:
        from scripts.harness.personal_device_bridge import install

        install(personal, system, ACTOR, folder / "paired", host=host,
                server=origin + "/personal-device", chooser=chooser)
    # Both actors share the API so a bridge route itself must verify ownership.
    wire = Wire(LoopbackPersonalSession(personal, personal, credentials[0],
                                        folder / "browser.sqlite", host, web_login=True))
    options = uvicorn.Config(wire, access_log=False, log_level="critical", lifespan="off", ws="none")
    server = uvicorn.Server(options)
    running = asyncio.create_task(server.serve(sockets=[listener]))
    try:
        async with asyncio.timeout(8):
            while not server.started:
                if running.done():
                    raise RuntimeError("loopback test server stopped before startup")
                await asyncio.sleep(0.02)
        headers = {"Origin": origin, "Sec-Fetch-Site": "same-origin"}
        async with (
            httpx.AsyncClient(base_url=origin, trust_env=False, timeout=10,
                              headers=headers | {"Authorization": "Bearer " + credentials[0]}) as owner,
            httpx.AsyncClient(base_url=origin, trust_env=False, timeout=10,
                              headers=headers | {"Authorization": "Bearer " + credentials[1]}) as peer,
        ):
            yield owner, peer, wire
    finally:
        server.should_exit = True
        async with asyncio.timeout(10):
            await running
