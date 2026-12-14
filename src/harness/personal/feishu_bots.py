"""Account-owned Feishu bots. Only a verified private chat may become a delivery route."""

from contextlib import asynccontextmanager
from datetime import datetime, timezone
from hashlib import sha256
from hmac import compare_digest
import json
import os
import re
import secrets
import time
from uuid import uuid4

from cryptography.exceptions import InvalidTag

from ..contracts import InvalidRequest, InvalidTransition, NotFound
from ..tools.connectors.feishu_account import FeishuAccountClient, private_recipient


DEPLOYMENT = "deployment"


class FeishuBots:
    def __init__(self, personal_models, *, actor_bindings, app_id=None, app_secret=None,
                 managed_accounts=(), client=None, clock=time.time, store=None):
        self.vault = personal_models
        self.store = store or (personal_models.store if personal_models else None)
        self.bindings = actor_bindings or {}
        self.accounts = frozenset(managed_accounts)
        self.app_id = app_id
        self._deployment_secret = app_secret
        self.client = client or FeishuAccountClient()
        self.clock = clock

    def _bound(self, actor):
        return bool(self.bindings.get(actor.scope_id, {}).get(actor.actor_id))

    def manages(self, actor):
        return self._bound(actor) or (actor.scope_id, actor.actor_id) in self.accounts

    def _require(self, actor):
        if not self.manages(actor):
            raise InvalidTransition("请使用自己的 DaraOS 账号管理机器人。")
        if not self.vault:
            raise InvalidTransition("服务尚未配置账号凭据存储。")

    @staticmethod
    def _aad(actor):
        return json.dumps(["dara-feishu-bots-v1", actor.scope_id, actor.actor_id]).encode()

    def _decode(self, actor, envelope):
        if not envelope:
            return {"deployment": True, "selected": DEPLOYMENT if self._bound(actor) else None,
                    "bots": {}, "requests": []}
        if not self.vault:
            raise InvalidTransition("服务尚未加载此账号的机器人凭据密钥。")
        try:
            return json.loads(self.vault.cipher.decrypt(envelope[:12], envelope[12:], self._aad(actor)))
        except (InvalidTag, ValueError, TypeError):
            raise InvalidTransition("无法读取已保存的机器人，请检查服务器的账号凭据密钥。") from None

    async def _read(self, actor):
        row = await self.store.profile(actor) if self.store and self.manages(actor) else {}
        return self._decode(actor, row.get("feishu_envelope"))

    @asynccontextmanager
    async def _edit(self, actor):
        self._require(actor)
        async with self.vault.store.transaction() as tx:
            await tx.lock_scope(actor.scope_id)
            state = self._decode(actor, (await tx.profile(actor, {})).get("feishu_envelope"))
            yield state
            nonce = os.urandom(12)
            blob = self.vault.cipher.encrypt(nonce, json.dumps(state).encode(), self._aad(actor))
            await tx.profile(actor, {"feishu_envelope": nonce + blob})

    def _item(self, state, actor, bot_id):
        if bot_id == DEPLOYMENT and self._bound(actor) and state["deployment"]:
            return {"id": DEPLOYMENT, "app_id": self.app_id or "", "name": "已绑定的机器人",
                    "verified": True}
        bot = state["bots"].get(bot_id)
        if not bot:
            raise NotFound("找不到这个机器人。")
        return bot

    def _select(self, state, bot_id):
        if state["selected"] != bot_id:
            previous = state["bots"].get(state["selected"])
            if previous is not None:
                previous.pop("inbound_generation", None)
                previous.pop("inbound_since", None)
            state["selected_since"] = datetime.fromtimestamp(self.clock(), tz=timezone.utc).isoformat()
            state["selection_generation"] = str(uuid4())
            state["selected"] = bot_id

    async def selected(self, actor):
        state = await self._read(actor)
        key = state["selected"]
        if not key or not self.manages(actor):
            return None
        if key == DEPLOYMENT:
            if self._bound(actor) and state["deployment"]:
                return {"id": key, "selected_since": state.get("selected_since"),
                        "selection_generation": state.get("selection_generation")}
            return None
        bot = state["bots"].get(key)
        if not bot or not bot["verified"]:
            return None
        return {k: bot[k] for k in ("id", "app_id", "app_secret", "recipient", "name")} | {
            "selected_since": state.get("selected_since"), "selection_generation": state.get("selection_generation"),
            "inbound_generation": bot.get("inbound_generation"), "inbound_since": bot.get("inbound_since")}

    async def set_inbound(self, actor, bot_id, enabled):
        async with self._edit(actor) as state:
            bot = self._item(state, actor, bot_id)
            if enabled:
                if bot_id == DEPLOYMENT or state["selected"] != bot_id or not bot["verified"]:
                    raise InvalidTransition("请先验证并选中自己的飞书机器人。")
                if not bot["recipient"].startswith("open_id:"):
                    raise InvalidTransition("接收私聊需要用此应用内的个人 Open ID 重新完成验证码验证。")
                if not bot.get("inbound_generation"):
                    bot["inbound_generation"] = str(uuid4())
                    bot["inbound_since"] = self.clock()
            else:
                bot.pop("inbound_generation", None)
                bot.pop("inbound_since", None)

    def _upgrade_target(self, actor, app_id):
        if not app_id or app_id != self.app_id or not self._bound(actor) or not self.vault:
            return None
        destination = self.bindings[actor.scope_id][actor.actor_id]
        return destination if destination.startswith("open_id:ou_") else None

    async def view(self, actor, heartbeat, healthy):
        state = await self._read(actor)
        rows = list(state["bots"].values())
        if self._bound(actor) and state["deployment"]:
            bot = self._item(state, actor, DEPLOYMENT)
            bot["app_id"] = heartbeat.get("bot_app_id") or bot["app_id"]
            bot["name"] = heartbeat.get("bot_name") or bot["name"]
            authenticated = heartbeat.get("credentials_verified") if healthy else None
            bot["status"] = {True: "online", False: "offline"}.get(authenticated, "unknown")
            if authenticated is None and "deployment_check" in state:
                bot.update(state["deployment_check"])
            rows.insert(0, bot)
        items = []
        for bot in rows:
            checked = bot.get("checked")
            status = bot.get("status", "unknown")
            if checked is not None and self.clock() - checked > 300:
                status = "unknown"
            items.append({k: bot[k] for k in ("id", "app_id", "name", "verified")} |
                         {"selected": state["selected"] == bot["id"], "status": status,
                          "upgrade_available": bot["id"] == DEPLOYMENT
                          and bool(self._upgrade_target(actor, bot["app_id"])),
                          "upgrade_pending": bool(bot.get("upgrade_pending")),
                          "inbound_enabled": state["selected"] == bot["id"] and bool(bot.get("inbound_generation")),
                          "inbound_can_enable": bot["verified"] and state["selected"] == bot["id"]
                          and bot.get("recipient", "").startswith("open_id:"),
                          "checked_at": datetime.fromtimestamp(checked, tz=timezone.utc).isoformat() if checked else None})
        return {"enabled": self.manages(actor) and self.vault is not None, "items": items,
                "selected_id": next((row["id"] for row in items if row["selected"]), None)}

    async def add(self, actor, name, app_id, app_secret, address, *, upgrade_deployment=False):
        self._require(actor)
        name, app_id = name.strip(), app_id.strip()
        if not re.fullmatch(r"cli_[A-Za-z0-9]{1,80}", app_id) or not re.fullmatch(r"[!-~]{8,256}", app_secret):
            raise InvalidRequest("请填写飞书提供的 App ID 与 App Secret。")
        if upgrade_deployment:
            if address is not None:
                raise InvalidRequest("验证已有机器人时只能使用原账号绑定的收件人。")
            address = self._upgrade_target(actor, app_id)
        if not address:
            raise InvalidRequest("请核对应用和本人私聊绑定。")
        try:
            kind, address = private_recipient(address.strip())
        except ValueError as exc:
            raise InvalidRequest(str(exc)) from None
        if len(name) > 80 or app_secret in name or app_secret in app_id or (name and not name.isprintable()):
            raise InvalidRequest("请填写有效的机器人名称。")
        async with self._edit(actor) as state:
            if upgrade_deployment and not state["deployment"]:
                raise InvalidTransition("原机器人已移除，请重新添加。")
            if not upgrade_deployment and app_id == self.app_id and self._bound(actor) and state["deployment"]:
                raise InvalidRequest("这个机器人已在列表中。")
            existing = next((b for b in state["bots"].values() if b["app_id"] == app_id), None)
            if existing and existing["verified"]:
                raise InvalidRequest("这个机器人已在列表中。")
            if not existing and len(state["bots"]) >= 12:
                raise InvalidRequest("机器人列表已满，请先删除不再使用的机器人。")
            bot_id = existing["id"] if existing else str(uuid4())
            bot = {"id": bot_id, "name": name or app_id, "app_id": app_id, "app_secret": app_secret,
                   "recipient": f"{kind}:{address}", "verified": False, "custom_name": bool(name)}
            if upgrade_deployment:
                bot["upgrade_pending"] = True
            code, attempt = self._challenge(state, bot, existing)
            state["bots"][bot_id] = bot
        await self._send_challenge(actor, bot, code, attempt)

    def _challenge(self, state, bot, previous):
        now = int(self.clock())
        requests = [t for t in state["requests"] if t > now - 3600]
        if len(requests) >= 8 or (previous and previous.get("sent_at", 0) > now - 60):
            raise InvalidTransition("验证码请求较频繁，请稍后重试。")
        state["requests"] = [*requests, now]
        code, attempt = f"{secrets.randbelow(1000000):06d}", str(uuid4())
        bot.update(sent_at=now, attempt=attempt, attempts_left=5, delivered=False,
                   code_hash=sha256((attempt + ":" + code).encode()).hexdigest())
        return code, attempt

    def _check_upgrade(self, state, actor, bot):
        if bot.get("upgrade_pending") and (not state["deployment"]
                                          or self._upgrade_target(actor, bot["app_id"]) != bot["recipient"]):
            raise InvalidTransition("原绑定已变更，请重新验证。")

    async def resend(self, actor, bot_id):
        async with self._edit(actor) as state:
            bot = self._item(state, actor, bot_id)
            if bot["verified"]:
                raise InvalidRequest("这个机器人已经验证。")
            self._check_upgrade(state, actor, bot)
            code, attempt = self._challenge(state, bot, bot)
        await self._send_challenge(actor, bot, code, attempt)

    async def _send_challenge(self, actor, bot, code, attempt):
        error, name, status = None, None, "online"
        try:
            name = await self.client.probe(bot["app_id"], bot["app_secret"])
            await self.client.send_verification(bot["app_id"], bot["app_secret"], bot["recipient"], code, attempt)
        except (ValueError, ConnectionError) as exc:
            error = str(exc)
            status = "unknown" if isinstance(exc, ConnectionError) else "offline"
        async with self._edit(actor) as state:
            current = state["bots"].get(bot["id"])
            if not current or current.get("attempt") != attempt:
                raise InvalidTransition("机器人设置已更新，请使用最新验证码。")
            current.update(status=status, checked=self.clock(), delivered=not error)
            if name and not current["custom_name"]:
                current["name"] = name
        if error:
            raise InvalidTransition(error)

    async def verify(self, actor, bot_id, code):
        error = None
        async with self._edit(actor) as state:
            bot = self._item(state, actor, bot_id)
            if bot["verified"]:
                return
            if (not bot.get("delivered") or self.clock() >= bot["sent_at"] + 600
                    or bot["attempts_left"] <= 0):
                raise InvalidTransition("验证码无效或已过期，请重新获取。")
            if not compare_digest(bot["code_hash"], sha256((bot["attempt"] + ":" + code).encode()).hexdigest()):
                bot["attempts_left"] -= 1
                error = "验证码不正确。"
            else:
                for field in ("code_hash", "attempt", "attempts_left", "delivered"):
                    bot.pop(field, None)
                # Keep the existing delivery route until the owner proves access.
                self._check_upgrade(state, actor, bot)
                if bot.pop("upgrade_pending", False):
                    state["deployment"] = False
                bot["verified"] = True
                self._select(state, bot_id)
        if error:
            raise InvalidRequest(error)

    async def check(self, actor, bot_id, *, select=False, deployment_online=None):
        self._require(actor)
        bot = self._item(await self._read(actor), actor, bot_id)
        if select and not bot["verified"]:
            raise InvalidTransition("请先验证你的飞书私聊。")
        if bot_id == DEPLOYMENT and not self._deployment_secret:
            if select and deployment_online is not True:
                raise InvalidTransition("暂未确认机器人在线，请稍后再试。")
            if select:
                async with self._edit(actor) as state:
                    self._item(state, actor, bot_id)
                    self._select(state, bot_id)
            return
        error, status = None, "online"
        try:
            await self.client.probe(bot["app_id"], self._deployment_secret if bot_id == DEPLOYMENT else bot["app_secret"])
        except (ValueError, ConnectionError) as exc:
            error = str(exc)
            status = "unknown" if isinstance(exc, ConnectionError) else "offline"
        async with self._edit(actor) as state:
            current = self._item(state, actor, bot_id)
            if bot_id == DEPLOYMENT:
                state["deployment_check"] = {"status": status, "checked": self.clock()}
            elif current.get("attempt") == bot.get("attempt"):
                current.update(status=status, checked=self.clock())
            if select and not error:
                self._select(state, bot_id)
        if error and select:
            raise InvalidTransition(error)

    async def disconnect(self, actor, bot_id):
        async with self._edit(actor) as state:
            self._item(state, actor, bot_id)
            if state["selected"] == bot_id:
                self._select(state, None)

    async def delete(self, actor, bot_id):
        async with self._edit(actor) as state:
            self._item(state, actor, bot_id)
            if bot_id == DEPLOYMENT:
                state["deployment"] = False
                state["bots"] = {k: v for k, v in state["bots"].items() if not v.get("upgrade_pending")}
            else:
                del state["bots"][bot_id]
            if state["selected"] == bot_id:
                self._select(state, None)
