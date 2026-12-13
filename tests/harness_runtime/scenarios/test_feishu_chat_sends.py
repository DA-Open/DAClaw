"""Private conversation sends through the real Feishu HTTP connector and a fake provider."""

import asyncio
from base64 import urlsafe_b64encode
import json
from types import SimpleNamespace
from uuid import NAMESPACE_URL, uuid5

import httpx
import pytest

from harness.app import build_system
from harness.config import HarnessConfig
from harness.contracts import EventType
from harness.runtime.models import ScriptedModelAdapter
from harness.tools.connectors import feishu
from ..fakes import ACTOR, Clock
from ..unit.test_repositories import repos
from .test_account_feishu_bots import BASE, FakeFeishu
from .test_dialogue import clients, page
from .test_w4_http_ops import response_json

pytestmark = pytest.mark.asyncio
AUTH_URL = "/open-apis/auth/v3/tenant_access_token/internal"
SEND_URL = "/open-apis/im/v1/messages"
CONTENT = "  你好，飞书。\n第二行 🙂  "
BOT_NAME = "本次合成私聊"
RECIPIENT = "ou_fixture_private_address"
SECRET = "synthetic-app-secret-for-private-chat"


class FakeProvider:
    def __init__(self, monkeypatch):
        self.http = []
        self.messages = []
        self.outcome = "succeeded"
        self.auth_requested = asyncio.Event()
        self.release_auth = asyncio.Event()
        self.release_auth.set()
        self.send_requested = asyncio.Event()
        self.release_send = asyncio.Event()
        self.release_send.set()
        original = httpx.AsyncClient
        transport = httpx.MockTransport(self.handle)

        def client(**kwargs):
            assert kwargs == {"base_url": "https://open.feishu.cn", "timeout": 10.0, "trust_env": False}
            return original(**kwargs, transport=transport)

        # Only the production connector sees the fake transport. The normal
        # application and its account-verification path remain independent.
        monkeypatch.setattr(feishu, "httpx", SimpleNamespace(AsyncClient=client, RequestError=httpx.RequestError))

    async def handle(self, request):
        assert request.url.host == "open.feishu.cn"
        self.http.append(request.url.path)
        payload = json.loads(request.content)
        if request.url.path == AUTH_URL:
            assert payload == {"app_id": "cli_fixture", "app_secret": SECRET}
            self.auth_requested.set()
            await self.release_auth.wait()
            return httpx.Response(200, json={"code": 0, "tenant_access_token": "fixture-tenant-token"})
        assert request.url.path == SEND_URL
        assert request.url.params["receive_id_type"] == "open_id"
        assert request.headers["authorization"] == "Bearer fixture-tenant-token"
        self.messages.append(payload)
        self.send_requested.set()
        await self.release_send.wait()
        if self.outcome == "unknown":
            raise httpx.ReadTimeout("response lost after fixture accepted the message", request=request)
        if self.outcome == "failed":
            return httpx.Response(200, json={"code": 230001})
        return httpx.Response(200, json={"code": 0, "data": {"message_id": "om_fixture_receipt"}})


def setup(tmp_path, repos, clock):
    config = HarnessConfig(artifact_root=tmp_path / "artifacts", data_version_root=tmp_path / "versions",
                           actor_model_key=urlsafe_b64encode(b"f" * 32).decode())
    policy = {"tokens": [{"scope_id": ACTOR.scope_id, "actor_id": ACTOR.actor_id,
                          "feishu_recipient": "open_id:ou_deployment_placeholder", "personal_feishu": True}],
              "users": {}}
    system = build_system(config, ScriptedModelAdapter([]), repos=repos, policy_spec=policy, clock=clock)
    service = FakeFeishu()
    system.feishu_bots.client = service
    selection_time = clock().timestamp()
    system.feishu_bots.clock = lambda: selection_time
    return system, service


async def open_chat(api, *, dara=False):
    response = api.get("/conversations/dara") if dara else api.post("/conversations", json={"title": "私聊合成验收"})
    cid = (await response_json(response))["id"]
    return cid, "/conversations/" + cid + "/feishu-sends"


async def verify_bot(api, bot_client):
    rows = await response_json(api.post(BASE, json={"name": BOT_NAME, "app_id": "cli_fixture", "app_secret": SECRET,
                                                  "recipient": RECIPIENT}))
    assert rows["selected_id"] == "deployment"
    personal = next(row for row in rows["items"] if row["id"] != "deployment")
    assert not personal["verified"]
    key = BASE + "/" + personal["id"]
    await response_json(api.post(key + "/verify", json={"code": bot_client.messages[-1][1]}))
    return key


def preview(api, url, *, key="create-same", text=CONTENT):
    return api.post(url, json={"text": text}, headers={"Idempotency-Key": key})


def action(api, url, row, *, command="confirm", key="confirm-same", token=None):
    body = {"confirmation_token": token or row["confirmation_token"]} if command == "confirm" else {}
    return api.post(f"{url}/{row['id']}/{command}", json=body, headers={"Idempotency-Key": key})


async def test_feishu_chat_real_account_preview_exact_outgoing_and_history(tmp_path, repos, monkeypatch):
    clock = Clock()
    provider = FakeProvider(monkeypatch)
    system, bot_client = setup(tmp_path, repos, clock)
    async with system.lifespan(), clients(system) as (api, peer, other):
        cid, url = await open_chat(api)
        snapshot = await response_json(api.get(url))
        assert snapshot["items"] == [] and not snapshot["available"]
        assert (await preview(api, url)).status_code == 409
        assert provider.http == []
        await verify_bot(api, bot_client)

        response = await preview(api, url)
        assert response.headers["cache-control"] == "no-store"
        row = response.raise_for_status().json()
        assert row["status"] == "pending_confirmation" and row["text"] == CONTENT
        assert row["target"] == {"bot_name": BOT_NAME, "recipient_label": "已验证本人私聊 · Open ID …ress"}
        assert SECRET not in response.text and RECIPIENT not in response.text
        assert row == await response_json(preview(api, url))
        assert (await preview(api, url, text="修改文案")).status_code == 409
        assert (await action(api, url, row, token="t" * 43)).status_code == 400
        assert (await peer.get(url)).status_code == 404
        assert (await action(peer, url, row)).status_code == 404
        assert (await action(other, url, row)).status_code == 404
        _, second_url = await open_chat(api)
        assert (await action(api, second_url, row)).status_code == 404
        assert (await page(api, cid))["items"] == []
        assert provider.http == []

        returned = await response_json(action(api, url, row))
        assert returned["status"] == "succeeded" and returned["receipt_ref"] == "om_fixture_receipt"
        assert returned["confirmation_token"] is None
        assert returned == await response_json(action(api, url, row, key="new-key-still-same-confirmation"))
        assert returned == await response_json(preview(api, url))
        assert (await response_json(api.get(url)))["items"] == [returned]
        exact = await response_json(api.get(url, params={"send_id": row["id"]}))
        assert exact["items"] == [returned] and exact["before"] is None
        assert (await peer.get(url, params={"send_id": row["id"]})).status_code == 404
        assert (await api.get(second_url, params={"send_id": row["id"]})).status_code == 404
        assert (await page(api, cid))["items"] == []
        expected_uuid = str(uuid5(NAMESPACE_URL, f"daraos:chat-feishu-send:{row['id']}"))
        assert provider.http == [AUTH_URL, SEND_URL]
        assert len(provider.messages) == 1
        payload = provider.messages[0]
        assert payload["uuid"] == expected_uuid and payload["receive_id"] == RECIPIENT
        assert payload["msg_type"] == "text" and json.loads(payload["content"]) == {"text": CONTENT}
        events = await repos.events.list(ACTOR.scope_id)
        audit = [event.payload for event in events if event.source == "feishu_chat_send" and event.type == EventType.TOOL_ACTION]
        assert [event["status"] for event in audit] == ["pending_confirmation", "sending", "succeeded"]
        assert all("text" not in event and SECRET not in repr(event) and RECIPIENT not in repr(event) for event in audit)


async def test_feishu_chat_ambiguous_receipt_concurrency_and_restart_never_resend(tmp_path, repos, monkeypatch):
    clock = Clock()
    provider = FakeProvider(monkeypatch)
    provider.outcome = "unknown"
    system, bot_client = setup(tmp_path, repos, clock)
    async with system.lifespan(), clients(system) as (api, _, _):
        _, url = await open_chat(api)
        await verify_bot(api, bot_client)
        row = await response_json(preview(api, url))
        provider.release_send.clear()
        pending = asyncio.create_task(response_json(action(api, url, row)))
        try:
            await asyncio.wait_for(provider.send_requested.wait(), timeout=5)
            repeated = await response_json(action(api, url, row, key="during-sending"))
            assert repeated["status"] == "sending"
            assert (await response_json(action(api, url, row, command="cancel")))["status"] == "sending"
        finally:
            provider.release_send.set()
            uncertain = await pending
        assert uncertain["status"] == "unknown" and uncertain["receipt_ref"] is None
    clock.advance(3 * 3600)
    restarted, _ = setup(tmp_path, repos, clock)
    async with restarted.lifespan(), clients(restarted) as (api, _, _):
        assert (await response_json(api.get(url)))["items"] == [uncertain]
        assert await response_json(action(api, url, row)) == uncertain
        assert (await response_json(action(api, url, row, command="cancel"))) == uncertain
    assert provider.http == [AUTH_URL, SEND_URL]


async def test_feishu_chat_cancellation_expiry_reselection_and_in_flight_auth(tmp_path, repos, monkeypatch):
    clock = Clock()
    provider = FakeProvider(monkeypatch)
    system, bot_client = setup(tmp_path, repos, clock)
    async with system.lifespan(), clients(system) as (api, _, _):
        _, url = await open_chat(api)
        bot = await verify_bot(api, bot_client)
        cancelled = await response_json(preview(api, url, key="cancel"))
        assert (await response_json(action(api, url, cancelled, command="cancel")))["status"] == "cancelled"
        assert (await response_json(action(api, url, cancelled)))["status"] == "cancelled"
        expiring = await response_json(preview(api, url, key="expire"))
        clock.advance(301)
        assert (await response_json(action(api, url, expiring)))["status"] == "expired"
        revoked = await response_json(preview(api, url, key="selected-generation"))
        former_route = await system.feishu_bots.selected(ACTOR)
        await response_json(api.post(bot + "/disconnect"))
        await response_json(api.post(bot + "/select"))
        current_route = await system.feishu_bots.selected(ACTOR)
        assert former_route["selected_since"] == current_route["selected_since"]
        assert former_route["selection_generation"] != current_route["selection_generation"]
        assert (await response_json(action(api, url, revoked)))["status"] == "revoked"
        assert provider.http == []

        rechecked = await response_json(preview(api, url, key="recheck"))
        provider.release_auth.clear()
        pending = asyncio.create_task(response_json(action(api, url, rechecked)))
        try:
            await asyncio.wait_for(provider.auth_requested.wait(), timeout=5)
            await response_json(api.post(bot + "/disconnect"))
        finally:
            provider.release_auth.set()
            guarded = await pending
        assert guarded["status"] == "revoked"
        assert provider.http == [AUTH_URL]
        assert provider.messages == []
        latest = await response_json(api.get(url, params={"limit": 1}))
        assert latest["items"][0]["id"] == rechecked["id"] and latest["before"]
        older = await response_json(api.get(url, params={"before": latest["before"]}))
        assert [item["id"] for item in older["items"]] == [revoked["id"], expiring["id"], cancelled["id"]]


async def test_feishu_chat_known_failure_and_clear_are_not_a_resend_path(tmp_path, repos, monkeypatch):
    clock = Clock()
    provider = FakeProvider(monkeypatch)
    provider.outcome = "failed"
    system, bot_client = setup(tmp_path, repos, clock)
    async with system.lifespan(), clients(system) as (api, _, _):
        cid, url = await open_chat(api, dara=True)
        await verify_bot(api, bot_client)
        failed = await response_json(preview(api, url))
        result = await response_json(action(api, url, failed))
        assert result["status"] == "failed" and result["receipt_ref"] is None
        assert await response_json(action(api, url, failed)) == result
        pending = await response_json(preview(api, url, key="pending-at-clear"))
        await response_json(api.post(f"/conversations/{cid}/clear"))
        assert (await action(api, url, pending)).status_code == 404
        assert (await response_json(api.get(url)))["items"] == []
        assert provider.http == [AUTH_URL, SEND_URL]


async def test_feishu_chat_orphan_claim_after_process_loss_is_read_only(tmp_path, repos, monkeypatch):
    from harness.personal.feishu_chat import FeishuChatSends

    clock = Clock()
    provider = FakeProvider(monkeypatch)
    system, bot_client = setup(tmp_path, repos, clock)

    async def lost_process(*args):
        # Stop after the durable claim, before any provider response is known.
        raise asyncio.CancelledError

    async with system.lifespan(), clients(system) as (api, _, _):
        _, url = await open_chat(api)
        await verify_bot(api, bot_client)
        row = await response_json(preview(api, url))
        with monkeypatch.context() as crash:
            crash.setattr(FeishuChatSends, "_send_claimed", lost_process)
            assert (await action(api, url, row)).status_code == 500
        assert (await response_json(api.get(url)))["items"][0]["status"] == "sending"
    clock.advance(151)
    restarted, _ = setup(tmp_path, repos, clock)
    async with restarted.lifespan(), clients(restarted) as (api, _, _):
        receipt = (await response_json(api.get(url)))["items"][0]
        assert receipt["status"] == "unknown" and receipt["receipt_ref"] is None
        assert await response_json(action(api, url, row)) == receipt
    assert provider.http == []
