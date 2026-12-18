"""Isolate the pinned Feishu long-connection SDK from the Harness process."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Sequence
from contextlib import suppress
from dataclasses import asdict, dataclass
from importlib.metadata import PackageNotFoundError, version
import json
import logging
import os
from pathlib import Path
from queue import Empty, Full, Queue
import re
import subprocess
import sys
from threading import Thread
from time import monotonic
from types import SimpleNamespace
from urllib.parse import urlsplit


SDK_VERSION = "1.5.3"
MAX_FRAME = 64 * 1024
MAX_TEXT = 8000
_CHILD_ACK_SECONDS = 2.0
_ID = re.compile(r"[A-Za-z0-9_.:-]{1,160}")
_OPTIONAL_ID = re.compile(r"[A-Za-z0-9_.:-]{0,160}")
_MESSAGE_EVENT = "im.message.receive_v1"
# December 31, 9999 23:59:59.999 UTC. Validate shape, not delivery time.
_MAX_CREATED_MS = 253402300799999
_UNAVAILABLE = 3


class _ProtocolError(ValueError):
    pass


class _ConnectionRejected(Exception):
    """The provider rejected the configured connection without a retryable result."""


@dataclass(frozen=True)
class SocketMessage:
    app_id: str
    event_id: str
    message_id: str
    chat_id: str
    chat_type: str
    message_type: str
    sender_type: str
    sender_open_id: str
    text: str
    created_ms: int

    def __post_init__(self):
        required = (self.app_id, self.event_id, self.message_id, self.chat_id,
                    self.chat_type, self.message_type, self.sender_type)
        if any(not isinstance(value, str) or not _ID.fullmatch(value) for value in required):
            raise _ProtocolError("invalid identifiers in event")
        if not isinstance(self.sender_open_id, str) or not _OPTIONAL_ID.fullmatch(self.sender_open_id):
            raise _ProtocolError("invalid sender in event")
        if (not isinstance(self.text, str) or not self.text.strip() or len(self.text) > MAX_TEXT
                or self.message_type != "text" or "\x00" in self.text):
            raise _ProtocolError("unsupported text in event")
        try:
            self.text.encode("utf-8")
        except UnicodeError:
            raise _ProtocolError("invalid event text encoding") from None
        if type(self.created_ms) is not int or not 0 < self.created_ms <= _MAX_CREATED_MS:
            raise _ProtocolError("invalid event creation time")


def _sdk_message(data, app_id: str) -> SocketMessage | None:
    # Event tokens, raw headers and vendor objects never cross the pipe.
    header = getattr(data, "header", None)
    event = getattr(data, "event", None)
    message = getattr(event, "message", None)
    sender = getattr(event, "sender", None)
    sender_id = getattr(sender, "sender_id", None)
    if (getattr(header, "app_id", None) != app_id
            or getattr(header, "event_type", None) != _MESSAGE_EVENT
            or getattr(message, "message_type", None) != "text"):
        return None
    content = getattr(message, "content", None)
    created = getattr(message, "create_time", None)
    if not isinstance(content, str) or len(content) > MAX_FRAME:
        return None
    if not isinstance(created, str) or re.fullmatch(r"[1-9][0-9]{0,14}", created) is None:
        return None
    try:
        body = json.loads(content)
        if not isinstance(body, dict):
            return None
        return SocketMessage(
            app_id=app_id, event_id=header.event_id, message_id=message.message_id,
            chat_id=message.chat_id, chat_type=message.chat_type, message_type=message.message_type,
            sender_type=getattr(sender, "sender_type", None), sender_open_id=getattr(sender_id, "open_id", None) or "",
            text=body.get("text"), created_ms=int(created),
        )
    except (ValueError, UnicodeError, RecursionError):
        return None


def _encode(value: dict) -> bytes:
    data = json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8") + b"\n"
    if len(data) > MAX_FRAME:
        raise _ProtocolError("oversized local frame")
    return data


def _decode(data: bytes) -> dict:
    if not data.endswith(b"\n") or len(data) > MAX_FRAME:
        raise _ProtocolError("truncated or oversized local frame")
    try:
        value = json.loads(data)
    except (ValueError, UnicodeError, RecursionError):
        raise _ProtocolError("invalid local frame") from None
    if not isinstance(value, dict):
        raise _ProtocolError("expected an object frame")
    return value


def _credentials(app_id, app_secret) -> None:
    if not isinstance(app_id, str) or not _ID.fullmatch(app_id):
        raise ValueError("invalid Feishu application identifier")
    if (not isinstance(app_secret, str) or not app_secret.strip() or len(app_secret) > 512
            or not app_secret.isprintable()):
        raise ValueError("invalid Feishu application secret")


def _child_command() -> tuple[str, ...]:
    # This works with the Windows package's explicit source root and -I.
    return sys.executable, "-I", "-B", str(Path(__file__).resolve()), "--child"


def _child_env() -> dict[str, str]:
    allowed = {"PATH", "SYSTEMROOT", "WINDIR", "TEMP", "TMP", "LANG", "LC_ALL"}
    return {name: value for name, value in os.environ.items() if name.upper() in allowed}


def _consume_cancelled(task: asyncio.Task) -> None:
    with suppress(asyncio.CancelledError, Exception):
        task.result()


class FeishuSocket:
    """One bounded transport per scheduler. Its caller owns authorization and app leases.

    Cancellation closes and reaps the subprocess. on_event returns literal True
    after a durable receipt or a deliberate permanent rejection. False, callback
    exceptions and timeouts request a provider retry.
    """

    def __init__(
        self,
        *,
        command: Sequence[str] | None = None,
        max_apps: int = 8,
        startup_timeout: float = 18.0,
        event_timeout: float = 1.4,
        retry_delays: tuple[float, ...] = (2.0, 5.0, 15.0),
        stable_after: float = 30.0,
    ) -> None:
        if not 1 <= max_apps <= 16 or not 0 < startup_timeout <= 60:
            raise ValueError("invalid Feishu connection limits")
        if not 0 < event_timeout < _CHILD_ACK_SECONDS or len(retry_delays) > 5 or not stable_after > 0:
            raise ValueError("invalid Feishu timeout or reconnect budget")
        if any(not 0 <= delay <= 300 for delay in retry_delays):
            raise ValueError("invalid Feishu reconnect delay")
        self._command = tuple(command) if command is not None else _child_command()
        self._max_apps = max_apps
        self._startup_timeout = startup_timeout
        self._event_timeout = event_timeout
        self._retry_delays = retry_delays
        self._stable_after = stable_after
        self._running: set[str] = set()

    async def run(
        self,
        app_id: str,
        app_secret: str,
        on_event: Callable[[SocketMessage], Awaitable[bool]],
        *,
        on_state: Callable[[str], None] | None = None,
    ) -> None:
        _credentials(app_id, app_secret)

        def state(value: str) -> None:
            if on_state is not None:
                on_state(value)

        if app_id in self._running or len(self._running) >= self._max_apps:
            state("unavailable")
            return
        self._running.add(app_id)
        try:
            retry = 0
            while True:
                state("connecting")
                retryable, connected_for = await self._serve(app_id, app_secret, on_event, state)
                if connected_for >= self._stable_after:
                    retry = 0
                if not retryable or retry >= len(self._retry_delays):
                    state("unavailable")
                    return
                state("retrying")
                await asyncio.sleep(self._retry_delays[retry])
                retry += 1
        except asyncio.CancelledError:
            state("stopped")
            raise
        finally:
            self._running.remove(app_id)

    async def _serve(self, app_id, app_secret, on_event, state) -> tuple[bool, float]:
        try:
            process = await asyncio.create_subprocess_exec(
                *self._command, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL, env=_child_env(), limit=MAX_FRAME,
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
            )
        except NotImplementedError:
            return False, 0.0
        except (OSError, ValueError):
            return True, 0.0
        active = None
        connected_at = None
        try:
            async with asyncio.timeout(self._startup_timeout):
                await self._send(process, {"op": "start", "app_id": app_id, "app_secret": app_secret})
                initial = await self._receive(process)
            if initial == {"op": "unavailable"}:
                return False, 0.0
            if initial != {"op": "online"}:
                raise _ProtocolError("expected connection state")
            connected_at = monotonic()
            state("connected")
            previous = 0
            while True:
                frame = await self._receive(process)
                sequence = frame.get("sequence")
                if (frame.get("op") != "event" or type(sequence) is not int or sequence <= previous
                        or not isinstance(frame.get("message"), dict)):
                    raise _ProtocolError("unexpected event frame")
                previous = sequence
                message = SocketMessage(**frame["message"])
                if message.app_id != app_id:
                    raise _ProtocolError("event belongs to another application")
                accepted = False
                if active is None or active.done():
                    active = asyncio.create_task(on_event(message))
                    active.add_done_callback(_consume_cancelled)
                    done, _ = await asyncio.wait((active,), timeout=self._event_timeout)
                    if done:
                        with suppress(asyncio.CancelledError, Exception):
                            accepted = active.result() is True
                    else:
                        active.cancel()
                async with asyncio.timeout(.2):
                    await self._send(process, {"op": "ack", "sequence": sequence, "ok": accepted})
        except (EOFError, OSError, TimeoutError, ValueError, TypeError):
            return True, monotonic() - connected_at if connected_at is not None else 0.0
        finally:
            if active is not None and not active.done():
                active.cancel()
            await asyncio.shield(self._reap(process))

    @staticmethod
    async def _send(process, value: dict) -> None:
        process.stdin.write(_encode(value))
        await process.stdin.drain()

    @staticmethod
    async def _receive(process) -> dict:
        data = await process.stdout.readline()
        if not data:
            raise EOFError("Feishu transport process exited")
        return _decode(data)

    @staticmethod
    async def _reap(process) -> None:
        async def discard_output():
            while await process.stdout.read(MAX_FRAME):
                pass

        drain = asyncio.create_task(discard_output())
        process.stdin.close()
        try:
            await asyncio.wait_for(process.wait(), 1)
        except TimeoutError:
            with suppress(ProcessLookupError):
                process.kill()
            await process.wait()
        finally:
            drain.cancel()
            with suppress(asyncio.CancelledError, OSError):
                await drain


def _child_write(value: dict) -> None:
    sys.stdout.buffer.write(_encode(value))
    sys.stdout.buffer.flush()


def _child_read() -> dict:
    data = sys.stdin.buffer.readline(MAX_FRAME + 1)
    if not data:
        raise EOFError
    return _decode(data)


def _read_acks(acks: Queue) -> None:
    while True:
        try:
            acks.put_nowait(_child_read())
        except EOFError:
            # No parent can authorize or acknowledge future events.
            os._exit(0)
        except (_ProtocolError, Full):
            os._exit(2)


def _direct_post(*args, **kwargs):
    # 1.5.3 calls requests.post without a timeout. This child-local
    # reference also prevents ambient proxy or netrc credential discovery.
    import requests
    with requests.Session() as session:
        session.trust_env = False
        return session.post(*args, **kwargs, timeout=(5, 5), allow_redirects=False)


async def _direct_connect(endpoint):
    import websockets
    from websockets.exceptions import InvalidStatus
    from websockets.legacy.exceptions import InvalidStatusCode

    try:
        return await websockets.connect(endpoint, proxy=None, open_timeout=8, close_timeout=1,
                                        max_queue=8, max_size=256 * 1024)
    except InvalidStatus as exc:
        response = exc.response
        if response.status_code == 403 and "handshake-status" not in response.headers:
            raise _ConnectionRejected("Feishu refused the connection") from None
        # lark-oapi 1.5.3 classifies Feishu handshake headers from the
        # old websockets exception shape. Preserve that classification.
        raise InvalidStatusCode(response.status_code, response.headers) from None


def _dispatch_message_events(dispatcher, payload):
    try:
        envelope = json.loads(payload)
    except (ValueError, UnicodeError, RecursionError):
        raise _ProtocolError("invalid event envelope") from None
    if isinstance(envelope, dict):
        header = envelope.get("header")
        if envelope.get("schema") and isinstance(header, dict):
            event_type = header.get("event_type")
            if event_type == _MESSAGE_EVENT:
                return dispatcher.do_without_validation(payload)
            if isinstance(event_type, str) and event_type:
                return None
        event = envelope.get("event")
        if envelope.get("uuid") and isinstance(event, dict) and isinstance(event.get("type"), str) and event["type"]:
            return None  # This bridge handles no schema v1 events.
    raise _ProtocolError("missing event identity")


def _sdk_client(app_id, app_secret, on_message):
    if version("lark-oapi") != SDK_VERSION:
        raise PackageNotFoundError("locked Feishu SDK not installed")
    import lark_oapi as lark
    from lark_oapi.ws import client as ws_client
    from websockets.legacy.exceptions import InvalidStatusCode

    # SDK 1.5.3 owns a module-global loop and has no public stop or ready
    # callback. The overrides observe its actual connect/receive lifecycle.
    # The SDK handles negotiation, frame validation, dispatch and ACK.
    logging.getLogger("Lark").disabled = True
    ws_client.requests = SimpleNamespace(post=_direct_post)
    ws_client.websockets = SimpleNamespace(connect=_direct_connect, InvalidStatusCode=InvalidStatusCode)

    class ObservedClient(lark.ws.Client):
        def _get_conn_url(self):
            endpoint = super()._get_conn_url()
            parsed = urlsplit(endpoint)
            if parsed.scheme != "wss" or not parsed.hostname or parsed.username or parsed.password:
                raise _ProtocolError("invalid Feishu connection URL")
            return endpoint

        async def _connect(self):
            try:
                await super()._connect()
            except ws_client.ClientException:
                raise _ConnectionRejected("Feishu refused the connection") from None
            _child_write({"op": "online"})

        async def _receive_message_loop(self):
            try:
                await super()._receive_message_loop()
            finally:
                # start() otherwise sleeps forever on a dead receive loop.
                os._exit(2)

    dispatcher = lark.EventDispatcherHandler.builder("", "").register_p2_im_message_receive_v1(on_message).build()
    filtered = SimpleNamespace(do_without_validation=lambda payload: _dispatch_message_events(dispatcher, payload))
    return ObservedClient(app_id, app_secret, event_handler=filtered, auto_reconnect=False)


def _child() -> int:
    start = _child_read()
    if start.get("op") != "start":
        return 2
    app_id, secret = start.get("app_id"), start.get("app_secret")
    _credentials(app_id, secret)
    acks = Queue(maxsize=4)
    Thread(target=_read_acks, args=(acks,), daemon=True).start()
    sequence = 0

    def receive(data) -> None:
        nonlocal sequence
        message = _sdk_message(data, app_id)
        if message is None:
            return
        sequence += 1
        deadline = monotonic() + _CHILD_ACK_SECONDS
        _child_write({"op": "event", "sequence": sequence, "message": asdict(message)})
        while monotonic() < deadline:
            try:
                ack = acks.get(timeout=max(0.0, deadline - monotonic()))
            except Empty:
                break
            if ack == {"op": "ack", "sequence": sequence, "ok": True}:
                return
            if ack.get("sequence") == sequence:
                break
        # The pinned SDK maps callback exceptions to a non-success frame.
        raise _ProtocolError("event was not acknowledged by Harness")

    asyncio.set_event_loop(asyncio.new_event_loop())
    try:
        client = _sdk_client(app_id, secret, receive)
    except (ImportError, PackageNotFoundError):
        _child_write({"op": "unavailable"})
        return _UNAVAILABLE
    try:
        client.start()
    except _ConnectionRejected:
        _child_write({"op": "unavailable"})
        return _UNAVAILABLE
    return 2


if __name__ == "__main__":
    try:
        code = _child() if sys.argv[1:] == ["--child"] else 2
    except Exception:
        # Provider exceptions can contain credential-bearing URLs or raw frames.
        code = 2
    os._exit(code)
