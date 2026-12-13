"""An explicit user confirmation sends one immutable Feishu message."""

import asyncio
from dataclasses import dataclass, field
from datetime import timedelta
from hashlib import sha256
from hmac import compare_digest
from secrets import token_urlsafe
from uuid import NAMESPACE_URL, uuid5

from ..config import MAX_FEISHU_TIMEOUT_SEC
from ..contracts import Event, EventType, IdempotencyConflict, InvalidRequest, InvalidTransition, NotFound, canonical_json, new_id
from ..tools.connectors.feishu_account import private_recipient

_TABLE = "feishu_chat_sends"
_UNAVAILABLE = "请在设置的飞书页选择已验证的本人私聊机器人。"
_PREVIEW_TTL = timedelta(minutes=5)
_SEND_DEADLINE = 2 * MAX_FEISHU_TIMEOUT_SEC + 10
_ORPHAN_GRACE = timedelta(seconds=_SEND_DEADLINE + 20)


@dataclass(frozen=True)
class PersonalFeishuRoute:
    key: str
    app_id: str
    secret: str = field(repr=False)
    receive_id_type: str
    receive_id: str = field(repr=False)
    bot_name: str
    recipient_label: str


def personal_feishu_route_key(actor, selected, recipient):
    """Bind a verified personal destination to the selected incarnation."""
    return sha256(canonical_json([
        actor.scope_id, actor.actor_id, selected["id"], selected["app_id"], recipient,
        selected.get("selection_generation"), selected.get("selected_since"),
    ]).encode()).hexdigest()


async def verified_personal_feishu_route(bots, actor):
    if bots is None or not bots.manages(actor):
        return None
    try:
        selected = await bots.selected(actor)
    except InvalidTransition:
        return None
    if not selected or selected["id"] == "deployment" or not selected.get("app_secret"):
        return None
    try:
        kind, recipient = private_recipient(selected["recipient"])
    except (KeyError, ValueError):
        return None
    typed = f"{kind}:{recipient}"
    # Make two verified routes distinguishable without disclosing the address.
    hint = f"{recipient[0]}***@{recipient.partition('@')[2]}" if kind == "email" else f"Open ID …{recipient[-4:]}"
    return PersonalFeishuRoute(
        key=personal_feishu_route_key(actor, selected, typed),
        app_id=selected["app_id"], secret=selected["app_secret"], receive_id_type=kind,
        receive_id=recipient, bot_name=selected["name"], recipient_label=f"已验证本人私聊 · {hint}",
    )


class FeishuChatSends:
    def __init__(self, store, bots, connector, clock):
        self.store, self.bots, self.connector, self.clock = store, bots, connector, clock

    async def _route(self, actor):
        if self.connector is None:
            return None
        return await verified_personal_feishu_route(self.bots, actor)

    @staticmethod
    async def _row(tx, conversation, send_id, *, lock=False):
        row = await tx.get(_TABLE, send_id, lock=lock)
        if not row or (
            row["conversation_id"], row["scope_id"], row["actor_id"]
        ) != (conversation["id"], conversation["scope_id"], conversation["actor_id"]):
            raise NotFound("找不到此飞书发送记录。")
        if row["position"] <= conversation["cleared"]:
            raise NotFound("找不到此飞书发送记录。")
        return row

    @staticmethod
    def _pending_failure(row, conversation, route, now):
        if now >= row["expires_at"]:
            return "expired", "confirmation_expired"
        if conversation["archived"] or row["project_id"] != conversation["project_id"]:
            return "revoked", "conversation_changed"
        if route is None or row["route_key"] != route.key:
            return "revoked", "route_changed"
        return None

    def _view(self, row, conversation, route):
        now = self.clock()
        status, reason = row["status"], row["reason"]
        if status == "pending_confirmation":
            failure = self._pending_failure(row, conversation, route, now)
            if failure:
                status, reason = failure
        elif status == "sending" and now - row["updated_at"] >= _ORPHAN_GRACE:
            status, reason = "unknown", "receipt_unconfirmed"
        return {
            "id": row["id"], "conversation_id": row["conversation_id"], "text": row["text"],
            "target": {"bot_name": row["bot_name"], "recipient_label": row["recipient_label"]},
            "status": status, "reason": reason, "receipt_ref": row["receipt_ref"],
            "created_at": row["created_at"], "updated_at": row["updated_at"], "expires_at": row["expires_at"],
            "confirmation_token": row["confirmation_token"] if status == "pending_confirmation" else None,
        }

    @staticmethod
    async def _audit(tx, row):
        await tx.append_event(Event(
            scope_id=row["scope_id"], subject_ref=row["conversation_id"], type=EventType.TOOL_ACTION,
            source="feishu_chat_send", source_event_id=f"{row['id']}:{row['status']}",
            occurred_at=row["updated_at"], received_at=row["updated_at"],
            payload={"kind": "feishu_chat_send", "send_id": row["id"], "actor_id": row["actor_id"],
                     "status": row["status"], "reason": row["reason"]},
        ))

    async def _update(self, tx, row, status, reason=None, receipt_ref=None):
        current = await tx.update(_TABLE, row["id"], {
            "status": status, "reason": reason, "receipt_ref": receipt_ref, "updated_at": self.clock(),
        })
        await self._audit(tx, current)
        return current

    async def list(self, actor, cid, *, before=None, limit=25, send_id=None):
        async with self.store.transaction() as tx:
            conversation = await tx.owned("conversations", cid, actor)
            if send_id is not None:
                rows = [await self._row(tx, conversation, send_id)]
            else:
                end = (await self._row(tx, conversation, before))["position"] if before else None
                rows = await tx.rows(_TABLE, {"conversation_id": cid, "scope_id": actor.scope_id, "actor_id": actor.actor_id},
                                     gt={"position": conversation["cleared"]},
                                     lt={"position": end} if end is not None else None,
                                     order="position", descending=True, limit=limit + 1)
        route = await self._route(actor)
        available = route is not None and not conversation["archived"]
        reason = "此会话已归档。" if conversation["archived"] else _UNAVAILABLE
        return {"items": [self._view(row, conversation, route) for row in rows[:limit]],
                "before": rows[limit - 1]["id"] if len(rows) > limit else None,
                "available": available, "unavailable_reason": None if available else reason}

    async def preview(self, actor, cid, key, text):
        try:
            text_size = len(text.encode("utf-8"))
        except UnicodeError:
            raise InvalidRequest("文案须为有效的 UTF-8 文本。") from None
        if not text.strip() or "\0" in text or len(text) > 8000 or text_size > 32_000:
            raise InvalidRequest("请输入 8000 字以内的有效文案。")
        await self.store.get("conversations", cid, actor)
        route = await self._route(actor)
        key_hash = sha256(key.encode()).hexdigest()
        async with self.store.transaction() as tx:
            conversation = await tx.owned("conversations", cid, actor, lock=True)
            rows = await tx.rows(_TABLE, {"conversation_id": cid, "request_key": key_hash}, limit=1)
            if rows:
                row = await self._row(tx, conversation, rows[0]["id"])
                if row["text"] != text:
                    raise IdempotencyConflict("此飞书发送键已用于另一段文案。")
                return self._view(row, conversation, route)
            if conversation["archived"] or route is None:
                raise InvalidTransition("此会话已归档。" if conversation["archived"] else _UNAVAILABLE)
            now = self.clock()
            position = await self.store.advance(tx, conversation)
            row = await tx.insert(_TABLE, {
                "id": new_id("feishusend"), "scope_id": actor.scope_id, "actor_id": actor.actor_id,
                "conversation_id": cid, "position": position, "project_id": conversation["project_id"],
                "request_key": key_hash, "confirmation_token": token_urlsafe(32), "text": text,
                "route_key": route.key, "bot_name": route.bot_name, "recipient_label": route.recipient_label,
                "status": "pending_confirmation", "reason": None, "receipt_ref": None,
                "created_at": now, "updated_at": now, "expires_at": now + _PREVIEW_TTL,
            })
            await self._audit(tx, row)
        return self._view(row, conversation, route)

    async def cancel(self, actor, cid, send_id):
        async with self.store.transaction() as tx:
            conversation = await tx.owned("conversations", cid, actor, lock=True)
            row = await self._row(tx, conversation, send_id, lock=True)
            if row["status"] == "pending_confirmation":
                if self.clock() >= row["expires_at"]:
                    row = await self._update(tx, row, "expired", "confirmation_expired")
                else:
                    row = await self._update(tx, row, "cancelled")
        return self._view(row, conversation, None)

    async def _still_authorized(self, actor, cid, send_id):
        try:
            async with self.store.transaction() as tx:
                conversation = await tx.owned("conversations", cid, actor)
                row = await self._row(tx, conversation, send_id)
        except NotFound:
            return False
        return row["status"] == "sending" and self._pending_failure(
            row, conversation, await self._route(actor), self.clock(),
        ) is None

    async def confirm(self, actor, cid, send_id, confirmation_token):
        await self.store.get("conversations", cid, actor)
        route = await self._route(actor)
        async with self.store.transaction() as tx:
            conversation = await tx.owned("conversations", cid, actor, lock=True)
            row = await self._row(tx, conversation, send_id, lock=True)
            if not compare_digest(row["confirmation_token"].encode(), confirmation_token.encode()):
                raise InvalidRequest("发送确认与原预览不符。")
            if row["status"] != "pending_confirmation":
                return self._view(row, conversation, route)
            failure = self._pending_failure(row, conversation, route, self.clock())
            if failure:
                current = await self._update(tx, row, *failure)
                return self._view(current, conversation, route)
            row = await self._update(tx, row, "sending")

        await self._send_claimed(actor, cid, row, route)
        async with self.store.transaction() as tx:
            conversation = await tx.owned("conversations", cid, actor)
            current = await self._row(tx, conversation, send_id)
        return self._view(current, conversation, route)

    async def _send_claimed(self, actor, cid, row, route):
        send_id = row["id"]
        status, reason, receipt = "unknown", "receipt_unconfirmed", None

        async def authorized():
            return await self._still_authorized(actor, cid, send_id)

        try:
            async with asyncio.timeout(_SEND_DEADLINE):
                reply = await self.connector._send(
                    str(uuid5(NAMESPACE_URL, f"daraos:chat-feishu-send:{send_id}")),
                    {"receive_id_type": route.receive_id_type, "receive_id": route.receive_id, "text": row["text"]},
                    row["updated_at"], reconciling=False, before_send=authorized,
                    credentials=(route.app_id, route.secret),
                )
            if reply.status == "succeeded" and reply.receipt_ref:
                status, reason, receipt = "succeeded", None, reply.receipt_ref
            elif reply.status == "failed":
                status, reason = "failed", "provider_rejected"
            elif reply.status == "unsupported":
                status, reason = "revoked", "authorization_changed"
        except TimeoutError:
            pass
        finally:
            # A second request may read Sending, but cannot claim it again.
            # If this process dies here, reads project an aged claim as Unknown.
            async with self.store.transaction() as tx:
                stored = await tx.get(_TABLE, send_id, lock=True)
                await self._update(tx, stored, status, reason, receipt)
