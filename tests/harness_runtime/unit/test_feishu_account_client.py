import json

import httpx
import pytest

from harness.tools.connectors.feishu_account import FeishuAccountClient, private_recipient


def remote(handler):
    def respond(request):
        assert request.url.host == "open.feishu.cn"
        if request.url.path.endswith("/tenant_access_token/internal"):
            return httpx.Response(200, json={"code": 0, "tenant_access_token": "test-only"})
        assert request.headers["authorization"] == "Bearer test-only"
        return handler(request)
    return FeishuAccountClient(transport=httpx.MockTransport(respond))


@pytest.mark.asyncio
async def test_token_success_does_not_make_disabled_bot_online():
    client = remote(lambda _: httpx.Response(200, json={"code": 0, "bot": {"activate_status": 1, "app_name": "Test"}}))
    with pytest.raises(ValueError, match="尚未启用"):
        await client.probe("app", "secret")


@pytest.mark.asyncio
@pytest.mark.parametrize("destination,kind,value", [
    ("email:example@example.com", "email", "example@example.com"), ("ou_alpha", "open_id", "ou_alpha"),
])
async def test_verification_is_a_private_dm_with_stable_provider_uuid(destination, kind, value):
    uuids = []
    def receive(request):
        assert request.url.path == "/open-apis/im/v1/messages"
        assert request.url.params["receive_id_type"] == kind
        payload = json.loads(request.content)
        assert payload["receive_id"] == value
        assert "123456" in json.loads(payload["content"])["text"]
        uuids.append(payload["uuid"])
        return httpx.Response(200, json={"code": 0, "data": {"message_id": "message"}})
    client = remote(receive)
    for _ in range(2):
        await client.send_verification("app", "secret", destination, "123456", "challenge-id")
    assert uuids[0] == uuids[1]


def test_group_cannot_receive_an_account_verification_code():
    with pytest.raises(ValueError):
        private_recipient("chat_id:oc_group")


@pytest.mark.asyncio
async def test_provider_redirect_does_not_forward_app_secret():
    def redirect(request):
        assert request.url.host == "open.feishu.cn"
        return httpx.Response(307, headers={"location": "https://other.invalid/"})
    client = FeishuAccountClient(transport=httpx.MockTransport(redirect))
    with pytest.raises((ValueError, ConnectionError)):
        await client.probe("app", "secret")
