"""Read Feishu bot status and prove access to a bot's private chat during setup."""

import json
import re
from uuid import NAMESPACE_URL, uuid5

import httpx


def private_recipient(address: str) -> tuple[str, str]:
    """Accept only individual Feishu destinations that can receive a verification code."""
    kind, separator, value = address.strip().partition(":")
    if not separator:
        value = kind
        kind = "email" if "@" in value else "open_id"
    if kind == "open_id" and re.fullmatch(r"ou_[A-Za-z0-9_-]{1,128}", value):
        return kind, value
    if kind == "email" and len(value) <= 254 and re.fullmatch(r"[^@\s:<>]+@[^@\s:<>]+\.[^@\s:<>]+", value):
        return kind, value
    raise ValueError("请填写飞书账号使用的邮箱，或你在此应用中的个人 Open ID。")


class FeishuAccountClient:
    def __init__(self, *, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self.transport = transport

    def _client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(base_url="https://open.feishu.cn", timeout=10,
                                 follow_redirects=False, trust_env=False, transport=self.transport)

    @staticmethod
    async def _request(client, method, path, rejection, **kwargs):
        try:
            response = await client.request(method, path, **kwargs)
        except httpx.RequestError:
            raise ConnectionError("暂时无法连接飞书，请稍后再试。") from None
        if response.status_code == 429 or response.status_code >= 500:
            raise ConnectionError("飞书服务暂时繁忙，请稍后再试。")
        try:
            data = response.json()
        except ValueError:
            raise ConnectionError("飞书返回了无法识别的响应，请稍后再试。") from None
        if not response.is_success or not isinstance(data, dict) or data.get("code") != 0:
            raise ValueError(rejection)
        return data

    async def _headers(self, client, app_id, app_secret):
        data = await self._request(
            client, "POST", "/open-apis/auth/v3/tenant_access_token/internal",
            "飞书未接受应用凭据，请核对 App ID 和 App Secret。",
            json={"app_id": app_id, "app_secret": app_secret},
        )
        token = data.get("tenant_access_token")
        if not isinstance(token, str) or not token:
            raise ValueError("飞书未返回应用访问凭据。")
        return {"Authorization": "Bearer " + token}

    async def probe(self, app_id: str, app_secret: str) -> str:
        async with self._client() as client:
            headers = await self._headers(client, app_id, app_secret)
            data = await self._request(client, "GET", "/open-apis/bot/v3/info",
                                       "无法获取机器人信息，请检查应用的机器人能力是否已发布。", headers=headers)
        bot = data.get("bot")
        if not isinstance(bot, dict) or bot.get("activate_status") != 2:
            raise ValueError("飞书显示此机器人尚未启用。")
        name = bot.get("app_name")
        if not isinstance(name, str) or not name.strip():
            raise ValueError("飞书未返回机器人名称。")
        return name.strip()

    async def send_verification(self, app_id: str, app_secret: str, recipient: str,
                                code: str, verification_id: str) -> None:
        kind, destination = private_recipient(recipient)
        if not re.fullmatch(r"[0-9]{6}", code) or not verification_id:
            raise ValueError("验证码无效，请重新获取。")
        async with self._client() as client:
            headers = await self._headers(client, app_id, app_secret)
            data = await self._request(
                client, "POST", "/open-apis/im/v1/messages",
                "验证码未送达，请核对飞书收件账号、机器人可用范围和发消息权限。",
                params={"receive_id_type": kind}, headers=headers,
                json={"receive_id": destination, "msg_type": "text",
                      "uuid": str(uuid5(NAMESPACE_URL, "daraos:feishu:verify:" + verification_id)),
                      "content": json.dumps({"text": f"DaraOS 机器人连接验证码：{code}。请在发起连接的 DaraOS 网页中填写。"},
                                            ensure_ascii=False)},
            )
        receipt = data.get("data")
        if not isinstance(receipt, dict) or not receipt.get("message_id"):
            raise ConnectionError("飞书尚未确认验证码已送达。")
