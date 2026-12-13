"""Offline process and provider-frame tests for the inbound socket boundary."""

import asyncio
from dataclasses import asdict
from importlib.metadata import PackageNotFoundError, version
import json
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest

from harness import feishu_socket


def provider_message(**changes):
    message = SimpleNamespace(message_id="om_fixture", chat_id="oc_fixture", chat_type="p2p",
                              message_type="text", content='{"text":"春江测试"}', create_time="1797200000123")
    message.__dict__.update(changes)
    return SimpleNamespace(
        header=SimpleNamespace(event_id="ev_fixture", app_id="cli_fixture",
                               event_type="im.message.receive_v1", token="raw-token"),
        event=SimpleNamespace(message=message,
                              sender=SimpleNamespace(sender_type="user", sender_id=SimpleNamespace(open_id="ou_owner"))),
    )


def test_normalizes_only_official_text_fields_and_strict_message_clock():
    data = provider_message()
    message = feishu_socket._sdk_message(data, "cli_fixture")
    assert asdict(message) == {
        "app_id": "cli_fixture", "event_id": "ev_fixture", "message_id": "om_fixture", "chat_id": "oc_fixture",
        "chat_type": "p2p", "message_type": "text", "sender_type": "user", "sender_open_id": "ou_owner",
        "text": "春江测试", "created_ms": 1797200000123,
    }
    assert feishu_socket._sdk_message(data, "cli_other") is None
    assert feishu_socket._sdk_message(provider_message(message_type="image"), "cli_fixture") is None
    assert feishu_socket._sdk_message(provider_message(content='{"text":"\\ud800"}'), "cli_fixture") is None
    assert feishu_socket._sdk_message(provider_message(content=json.dumps({"text": "界" * 8001})), "cli_fixture") is None
    for bad in (None, "", True, 1797200000123, "0", "-1", "abc", "1.0", "253402300800000"):
        assert feishu_socket._sdk_message(provider_message(create_time=bad), "cli_fixture") is None


_SCRIPT = r"""
import json
import os
from pathlib import Path
import sys
import time

result = Path(sys.argv[1])
mode = sys.argv[2]
def send(value):
    print(json.dumps(value), flush=True)
def read():
    return json.loads(sys.stdin.readline())
start = read()
assert start["op"] == "start" and start["app_secret"] == "synthetic-in-stdin-only"
assert start["app_secret"] not in repr(sys.argv)
assert start["app_secret"] not in os.environ.values()
if mode == "no-sdk":
    send({"op": "unavailable"})
    sys.exit(3)
if mode == "no-connect":
    time.sleep(30)
    sys.exit(2)
if mode == "stable-reconnect":
    count = int(result.read_text()) if result.exists() else 0
    if count == 5:
        send({"op": "unavailable"})
        sys.exit(3)
    result.write_text(str(count + 1))
    send({"op": "online"})
    time.sleep(.20)
    sys.exit(2)
send({"op": "online"})
if mode == "too-large":
    print("X" * 160_000, flush=True)
    sys.exit(2)
acks = []
for i in range(1, 5):
    message = {
        "app_id": "cli_other" if mode == "bad-app" else start["app_id"],
        "event_id": "ev_fixture", "message_id": "om_fixture", "chat_id": "oc_fixture",
        "chat_type": "p2p", "message_type": "text", "sender_type": "user", "sender_open_id": "ou_owner",
        "text": "case " + str(i), "created_ms": 1797200000123,
    }
    send({"op": "event", "sequence": i, "message": message})
    acks.append(read())
result.write_text(json.dumps(acks), encoding="utf-8")
sys.stdin.buffer.read()
result.with_suffix(".closed").touch()
"""


def fake_socket(tmp_path, mode="normal", **options):
    script = tmp_path / "sdk_socket_fake.py"
    script.write_text(_SCRIPT, encoding="utf-8")
    result = tmp_path / "ack.json"
    return (feishu_socket.FeishuSocket(
        command=[sys.executable, "-I", "-B", str(script), str(result), mode], **options), result)


async def wait_for_file(path):
    async with asyncio.timeout(5):
        while not path.exists():
            await asyncio.sleep(.02)


@pytest.mark.asyncio
async def test_subprocess_keeps_secret_private_rejects_transient_events_and_reaps(tmp_path, monkeypatch):
    monkeypatch.setenv("OTHER_SERVICE_SECRET", "synthetic-in-stdin-only")
    socket, result = fake_socket(tmp_path, retry_delays=(), event_timeout=.12, max_apps=1)
    states, delivered, rejected = [], [], []

    async def receive(message):
        delivered.append(message.text)
        if message.text == "case 2":
            return False
        if message.text == "case 3":
            raise RuntimeError("temporary receipt store failure")
        if message.text == "case 4":
            await asyncio.Event().wait()
        return True

    running = asyncio.create_task(socket.run("cli_fixture", "synthetic-in-stdin-only", receive, on_state=states.append))
    try:
        await wait_for_file(result)
        await socket.run("cli_fixture", "synthetic-in-stdin-only", receive, on_state=rejected.append)
        await socket.run("cli_another", "synthetic-in-stdin-only", receive, on_state=rejected.append)
        assert rejected == ["unavailable", "unavailable"]
        assert json.loads(result.read_text(encoding="utf-8")) == [
            {"op": "ack", "sequence": i, "ok": i == 1} for i in range(1, 5)
        ]
        assert delivered == ["case 1", "case 2", "case 3", "case 4"]
    finally:
        running.cancel()
        with pytest.raises(asyncio.CancelledError):
            await running
    assert states == ["connecting", "connected", "stopped"]
    assert result.with_suffix(".closed").exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("mode,expected", [
    ("no-sdk", ["connecting", "unavailable"]),
    ("no-connect", ["connecting", "retrying", "connecting", "unavailable"]),
    ("bad-app", ["connecting", "connected", "retrying", "connecting", "connected", "unavailable"]),
    ("too-large", ["connecting", "connected", "retrying", "connecting", "connected", "unavailable"]),
])
async def test_invalid_child_or_connection_exhausts_one_bounded_reconnect(tmp_path, mode, expected):
    socket, result = fake_socket(tmp_path, mode, startup_timeout=.5, retry_delays=(.01,))
    states, received = [], []

    async def receive(message):
        received.append(message)
        return True

    async with asyncio.timeout(6):
        await socket.run("cli_fixture", "synthetic-in-stdin-only", receive, on_state=states.append)
    assert not received and not result.exists()
    assert states == expected


@pytest.mark.asyncio
async def test_five_stable_disconnections_each_restore_the_short_retry_budget(tmp_path):
    socket, result = fake_socket(tmp_path, "stable-reconnect", stable_after=.06,
                                 retry_delays=(.01, .2, .4))
    states = []

    async def receive(message):
        raise AssertionError("synthetic connection sends no messages")

    async with asyncio.timeout(8):
        await socket.run("cli_fixture", "synthetic-in-stdin-only", receive, on_state=states.append)
    assert int(result.read_text()) == 5
    assert states == ["connecting", "connected", "retrying"] * 5 + ["connecting", "unavailable"]


def _sdk_installed():
    try:
        return version("lark-oapi") == "1.5.3"
    except PackageNotFoundError:
        return False


@pytest.mark.skipif(not _sdk_installed(), reason="requires the locked Feishu extra")
def test_real_sdk_decodes_p2_message_acks_other_events_and_retries_callback_error(monkeypatch):
    from lark_oapi.ws import client as sdk
    from lark_oapi.ws.pb.pbbp2_pb2 import Frame

    # Controlled protocol frames enter the real pinned dispatch and ACK paths.
    # Neither connection setup nor the HTTP endpoint negotiation is invoked.
    replied = []
    observed = []
    monkeypatch.setattr(sdk, "requests", sdk.requests)
    monkeypatch.setattr(sdk, "websockets", sdk.websockets)
    monkeypatch.setattr(sdk.logger, "disabled", sdk.logger.disabled)
    monkeypatch.setattr(sdk.logger, "level", sdk.logger.level)

    def callback(data):
        result = feishu_socket._sdk_message(data, "cli_fixture")
        assert result is not None
        observed.append(result)
        if len(observed) > 1:
            raise RuntimeError("synthetic retryable receipt failure")

    async def write(data):
        frame = Frame.FromString(data)
        replied.append(json.loads(frame.payload)["code"])

    message = {
        "schema": "2.0", "header": {"event_id": "ev_fixture", "app_id": "cli_fixture",
                                    "event_type": "im.message.receive_v1", "token": ""},
        "event": {
            "sender": {"sender_type": "user", "sender_id": {"open_id": "ou_owner"}},
            "message": {"message_id": "om_fixture", "chat_id": "oc_fixture", "chat_type": "p2p",
                        "message_type": "text", "content": '{"text":"春江测试"}', "create_time": "1797200000123"},
        },
    }
    other = {"schema": "2.0", "header": {"event_type": "im.message.message_read_v1"},
             "event": {"message_id": "om_unsubscribed"}}
    v1 = {"uuid": "fixture", "event": {"type": "leave_chat"}}
    frames = [json.dumps(event, ensure_ascii=False).encode() for event in (message, other, v1, message)]
    frames.append(b"not a valid event")

    async def check():
        client = feishu_socket._sdk_client("cli_fixture", "synthetic-in-stdin-only", callback)
        monkeypatch.setattr(client, "_write_message", write)
        for frame_data in frames:
            frame = Frame(SeqID=1, LogID=1, service=1, method=1, payload=frame_data)
            for key, value in {"type": "event", "message_id": "proto", "sum": "1", "seq": "0", "trace_id": "trace"}.items():
                header = frame.headers.add()
                header.key, header.value = key, value
            await client._handle_data_frame(frame)

    asyncio.run(check())
    assert [value.text for value in observed] == ["春江测试", "春江测试"]
    assert all(value.created_ms == 1797200000123 for value in observed)
    assert replied == [200, 200, 200, 500, 500]


_SDK_PROCESS = r"""
import asyncio
import json
import os
from pathlib import Path
import sys
from types import SimpleNamespace

source, dependencies, result, refusal = sys.argv[1:]
sys.path[:0] = [source, dependencies]
from harness import feishu_socket

setup = feishu_socket._sdk_client
events = []
replies = []
complete = asyncio.Event()

class WebSocket:
    async def recv(self):
        if events:
            return events.pop(0)
        await complete.wait()
        raise ConnectionError("synthetic receive stop")

    async def send(self, data):
        from lark_oapi.ws.pb.pbbp2_pb2 import Frame
        frame = Frame.FromString(data)
        if frame.payload:
            replies.append(json.loads(frame.payload)["code"])
        if len(replies) == 2:
            Path(result).write_text(json.dumps(replies), encoding="utf-8")
            complete.set()

    async def close(self):
        pass

def connect(path):
    assert path == "wss://sdk-fixture.invalid/ws?device_id=1&service_id=1"
    async def handshake():
        return WebSocket()
    return handshake()

def endpoint(url, headers, json):
    assert url == "https://open.feishu.cn/callback/ws/endpoint"
    assert json == {"AppID": "cli_fixture", "AppSecret": "synthetic-in-stdin-only"}
    return SimpleNamespace(status_code=200, content=b'{"code":0,"data":{"URL":"wss://sdk-fixture.invalid/ws?device_id=1&service_id=1"}}')

def client(app, secret, handler):
    instance = setup(app, secret, handler)
    from lark_oapi.ws import client as sdk
    from lark_oapi.ws.pb.pbbp2_pb2 import Frame
    sdk.requests = SimpleNamespace(post=endpoint)
    if refusal != "none":
        import websockets
        from websockets.datastructures import Headers
        from websockets.exceptions import InvalidStatus
        from websockets.http11 import Response
        async def rejected(*args, **kwargs):
            if refusal == "forbidden":
                headers = Headers({"handshake-status": "403", "handshake-msg": "fixture forbidden"})
                status = 403
            else:
                headers = Headers({"handshake-status": "514", "handshake-autherrcode": "1000040350",
                                   "handshake-msg": "fixture limit"})
                status = 514
            raise InvalidStatus(Response(status, "Rejected fixture", headers))
        websockets.connect = rejected
    else:
        sdk.websockets.connect = connect
    for index in range(2):
        data = {
            "schema": "2.0",
            "header": {"event_id": "ev_fixture", "app_id": app, "event_type": "im.message.receive_v1", "token": "raw"},
            "event": {"sender": {"sender_type": "user", "sender_id": {"open_id": "ou_owner"}},
                      "message": {"message_id": "om_fixture_" + str(index), "chat_id": "oc_fixture",
                                  "chat_type": "p2p", "message_type": "text",
                                  "content": '{"text":"SDK callback"}', "create_time": "1797200000123"}},
        }
        frame = Frame(SeqID=1, LogID=1, service=1, method=1, payload=json.dumps(data).encode())
        for key, value in {"type":"event", "message_id":"proto", "sum":"1", "seq":"0", "trace_id":"trace"}.items():
            header = frame.headers.add()
            header.key, header.value = key, value
        events.append(frame.SerializeToString())
    return instance

feishu_socket._sdk_client = client
# The same child entry as the installed runtime, with vendor network calls replaced.
os._exit(feishu_socket._child())
"""


@pytest.mark.asyncio
@pytest.mark.skipif(not _sdk_installed(), reason="requires the locked Feishu extra")
@pytest.mark.parametrize("refusal", ["none", "forbidden", "connection-limit"])
async def test_official_sdk_child_process_runs_connection_dispatch_and_ack_without_network(tmp_path, refusal):
    import lark_oapi

    script = tmp_path / "sdk_harness_process.py"
    script.write_text(_SDK_PROCESS, encoding="utf-8")
    source = Path(feishu_socket.__file__).resolve().parents[1]
    dependencies = Path(lark_oapi.__file__).resolve().parents[1]
    result = tmp_path / "official_acks.json"
    command = (sys.executable, "-I", "-B", str(script), str(source), str(dependencies), str(result), refusal)
    socket = feishu_socket.FeishuSocket(command=command, retry_delays=(.01,) if refusal != "none" else ())
    states, received = [], []

    async def durable_receipt(message):
        received.append(message)
        return message.message_id == "om_fixture_0"

    async with asyncio.timeout(25):
        await socket.run("cli_fixture", "synthetic-in-stdin-only", durable_receipt, on_state=states.append)
    if refusal != "none":
        assert not received and not result.exists()
        assert states == ["connecting", "unavailable"]
        return
    assert json.loads(result.read_text(encoding="utf-8")) == [200, 500]
    assert [event.message_id for event in received] == ["om_fixture_0", "om_fixture_1"]
    assert all(event.created_ms == 1797200000123 for event in received)
    assert states == ["connecting", "connected", "unavailable"]
