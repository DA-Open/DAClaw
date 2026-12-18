"""Opt-in private Feishu ingress and one-shot reply through the ordinary Dara dialogue."""
import asyncio
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from hashlib import sha256
from uuid import NAMESPACE_URL, uuid4, uuid5

from ..config import MAX_FEISHU_TIMEOUT_SEC
from ..contracts import Actor, InvalidTransition, NotFound, TaskStatus, canonical_json
from .feishu_chat import personal_feishu_route_key

_MESSAGES = "feishu_inbound"
_SOCKETS = "feishu_sockets"
_LEASE = timedelta(seconds=30)
_RECEIPT_DEADLINE = timedelta(seconds=MAX_FEISHU_TIMEOUT_SEC * 2 + 30)
_RECEIVE_TTL = timedelta(minutes=15)
_RECONNECT_WAIT = timedelta(minutes=2)
_MAX_PENDING = 32


@dataclass(frozen=True)
class Grant:
    actor: Actor
    app_id: str
    open_id: str = field(repr=False)
    secret: str = field(repr=False)
    generation: str
    accepted_after_ms: int


@dataclass
class Connection:
    grant: Grant
    task: asyncio.Task | None = None
    status: str = "connecting"


class FeishuInbound:
    def __init__(self, dialogue, bots, connector, clock, socket, *, max_apps=8):
        self.dialogue, self.bots, self.connector = dialogue, bots, connector
        self.store, self.clock, self.socket = dialogue.store, clock, socket
        self.max_apps = max_apps
        self.instance = str(uuid4())
        self.connections = {}
        self.cooldowns: dict[str, tuple[str, datetime]] = {}
        self.processing = {}
        self.submitting = {}

    async def _grant(self, actor):
        try:
            bot = await self.bots.selected(actor)
        except InvalidTransition:
            return None
        if not bot or not bot.get("inbound_generation") or not bot.get("recipient", "").startswith("open_id:"):
            return None
        route = personal_feishu_route_key(actor, bot, bot["recipient"])
        key = sha256(canonical_json([route, bot["inbound_generation"]]).encode()).hexdigest()
        return Grant(actor, bot["app_id"], bot["recipient"].split(":", 1)[1], bot["app_secret"],
                     key, int(bot["inbound_since"] * 1000))

    async def grants(self):
        accounts = set(self.bots.accounts)
        accounts.update((scope, name) for scope, actors in self.bots.bindings.items() for name in actors)
        grouped = {}
        for scope, name in sorted(accounts):
            actor = Actor(scope_id=scope, actor_id=name)
            if grant := await self._grant(actor):
                grouped.setdefault(grant.app_id, []).append(grant)
        return grouped

    async def _authorized(self, grant):
        return (await self.grants()).get(grant.app_id) == [grant]

    async def status(self, actor):
        grant = await self._grant(actor)
        if grant is None:
            return "not_enabled"
        if not await self._authorized(grant):
            return "ambiguous"
        row = await self.store.lookup(_SOCKETS, grant.app_id)
        if row is None or row["route_key"] != grant.generation:
            return "waiting"
        visible_for = _RECONNECT_WAIT if row["status"] == "unavailable" else _LEASE
        if self.clock() - row["updated_at"] >= visible_for:
            return "waiting"
        return row["status"]

    async def _lease(self, connection, *, release_status=None):
        grant = connection.grant
        async with self.store.transaction() as tx:
            await tx.lock_scope("feishu-inbound:" + grant.app_id)
            now = self.clock()
            row = await tx.get(_SOCKETS, grant.app_id, lock=True)
            if release_status is not None and (row is None or row["owner"] != self.instance):
                return False
            if (row and row["owner"] != self.instance and row["status"] not in {"stopped", "unavailable"}
                    and now - row["updated_at"] < _LEASE):
                return False
            values = {"scope_id": grant.actor.scope_id, "actor_id": grant.actor.actor_id,
                      "route_key": grant.generation, "owner": self.instance,
                      "status": release_status or connection.status, "updated_at": now}
            if row:
                await tx.update(_SOCKETS, grant.app_id, values)
            else:
                await tx.insert(_SOCKETS, {"id": grant.app_id, "last_arrival": 0, **values})
            return True

    async def receive(self, grant, message):
        if (message.app_id != grant.app_id or message.chat_type != "p2p" or message.sender_type != "user"
                or message.sender_open_id != grant.open_id or message.message_type != "text"
                or not message.text.strip() or len(message.text) > 8000 or "\0" in message.text
                or message.created_ms < grant.accepted_after_ms or not await self._authorized(grant)):
            return True
        key = "fx_" + sha256(canonical_json([message.app_id, message.message_id]).encode()).hexdigest()
        async with self.store.transaction() as tx:
            await tx.lock_scope("feishu-inbound:" + grant.app_id)
            existing = await tx.get(_MESSAGES, key)
            if existing:
                return True
            owner = await tx.get(_SOCKETS, grant.app_id)
            now = self.clock()
            if (owner is None or owner["owner"] != self.instance or owner["route_key"] != grant.generation
                    or owner["status"] in {"stopped", "unavailable"}
                    or now - owner["updated_at"] >= _LEASE):
                return False
            identity = {"scope_id": grant.actor.scope_id, "actor_id": grant.actor.actor_id}
            pending = [await tx.rows(_MESSAGES, identity | {"status": state}, limit=_MAX_PENDING)
                       for state in ("received", "queued")]
            if sum(map(len, pending)) >= _MAX_PENDING:
                return False
            arrival = owner["last_arrival"] + 1
            await tx.update(_SOCKETS, grant.app_id, {"last_arrival": arrival})
            await tx.insert(_MESSAGES, {"id": key, "scope_id": grant.actor.scope_id,
                                      "actor_id": grant.actor.actor_id, "route_key": grant.generation,
                                      "text": message.text, "status": "received", "created_at": now, "arrival": arrival,
                                      "updated_at": now, "deleted_at": None, "conversation_id": None,
                                      "task_id": None, "receipt_ref": None})
        return True

    async def permitted(self, actor, key):
        row = await self.store.lookup(_MESSAGES, key)
        grant = await self._grant(actor)
        return bool(row and row["scope_id"] == actor.scope_id and row["actor_id"] == actor.actor_id
                    and row["route_key"] == (grant.generation if grant else None)
                    and grant is not None and await self._authorized(grant))

    async def _change(self, row, status, **fields):
        async with self.store.transaction() as tx:
            current = await tx.get(_MESSAGES, row["id"], lock=True)
            if current["status"] != row["status"]:
                return False
            await tx.update(_MESSAGES, row["id"], {"status": status, "updated_at": self.clock(), **fields})
            return True

    async def _progress(self, rows, row):
        actor = Actor(scope_id=row["scope_id"], actor_id=row["actor_id"])
        grant = rows.get((actor.scope_id, actor.actor_id))
        if row["status"] == "sending":
            if self.clock() - row["updated_at"] >= _RECEIPT_DEADLINE:
                await self._change(row, "unknown")
            return
        if not grant or row["route_key"] != grant.generation:
            await self._change(row, "revoked", text=None)
            return
        if row["status"] == "received":
            if self.clock() - row["created_at"] >= _RECEIVE_TTL:
                await self._change(row, "expired", text=None)
                return
            conversation = await self.dialogue.dara(actor)
            accepted = await self.dialogue.submit(actor, conversation["id"], row["id"], row["text"],
                                                  "text", [], None, feishu_inbound_id=row["id"])
            await self._change(row, "queued", conversation_id=conversation["id"],
                               task_id=accepted["task_id"], text=None)
        else:
            await self._reply(row, actor, grant)

    async def _reply(self, row, actor, grant):
        try:
            task = await self.dialogue.tasks.get(actor.scope_id, row["task_id"])
            await self.dialogue.check_task(actor, task, current=True)
            if not task.status.terminal:
                return
            answer = await self.dialogue.answer(task, length=8000) if task.status is TaskStatus.SUCCEEDED else None
        except NotFound:
            await self._change(row, "revoked")
            return
        if not await self._change(row, "sending"):
            return
        status, receipt = "unknown", None

        async def still_authorized():
            try:
                await self.dialogue.check_task(actor, task, current=True)
            except NotFound:
                return False
            return await self._authorized(grant)

        try:
            async with asyncio.timeout(_RECEIPT_DEADLINE.total_seconds() - 5):
                result = await self.connector._send(str(uuid5(NAMESPACE_URL, "dara-feishu-reply:" + row["id"])),
                    {"text": answer or "Dara 暂未能完成这次回复。可在 DaraOS 中查看会话。",
                     "receive_id_type": "open_id", "receive_id": grant.open_id},
                    self.clock(), reconciling=False, before_send=still_authorized,
                    credentials=(grant.app_id, grant.secret))
            if result.status == "succeeded" and result.receipt_ref:
                status, receipt = "succeeded", result.receipt_ref
            elif result.status == "failed":
                status = "failed"
            elif result.status == "unsupported":
                status = "revoked"
        except TimeoutError:
            pass
        await self._change(row | {"status": "sending"}, status, receipt_ref=receipt)

    async def _run_socket(self, connection):
        grant = connection.grant
        await self.socket.run(grant.app_id, grant.secret, lambda message: self.receive(grant, message),
                              on_state=lambda state: setattr(connection, "status", state))

    async def _close(self, connection):
        if connection.task is not None:
            connection.task.cancel()
            await asyncio.gather(connection.task, return_exceptions=True)
        await self._lease(connection, release_status="stopped")

    async def _advance(self, grants, row):
        try:
            await self._progress(grants, row)
        except (InvalidTransition, NotFound):
            await self._change(row, "revoked", text=None)

    async def _ordered_admission(self, grant, rows):
        owner = (grant.actor.scope_id, grant.actor.actor_id)
        for row in rows:
            await self._advance({owner: grant}, row)

    async def _next_work(self, grants):
        by_actor = {(grant.actor.scope_id, grant.actor.actor_id): grant for grant in grants.values()}
        for active in (self.submitting, self.processing):
            for key, task in tuple(active.items()):
                if task.done():
                    active.pop(key)
                    await task
        async with self.store.transaction() as tx:
            pending = await tx.rows(_MESSAGES, {"status": "sending"},
                lt={"updated_at": self.clock() - _RECEIPT_DEADLINE}, order="created_at", limit=8)
            pending += await tx.feishu_ready_replies(16)
            received = []
            for connection in self.connections.values():
                actor = connection.grant.actor
                owner = (actor.scope_id, actor.actor_id)
                if owner in self.submitting:
                    continue
                rows = await tx.rows(_MESSAGES, {"status": "received", "scope_id": actor.scope_id, "actor_id": actor.actor_id},
                                     order="arrival", limit=_MAX_PENDING)
                if rows:
                    received.append((owner, connection.grant, rows))
            stale = await tx.rows(_MESSAGES, {"status": "received"}, lt={"created_at": self.clock() - _RECEIVE_TTL},
                                  order="created_at", limit=8)
            pending.extend(stale)
        for owner, grant, rows in received:
            self.submitting[owner] = asyncio.create_task(self._ordered_admission(grant, rows))
        for row in pending:
            if len(self.processing) >= 8:
                break
            if row["id"] not in self.processing:
                self.processing[row["id"]] = asyncio.create_task(self._advance(by_actor, row))

    async def tick(self):
        allowed = {app: grants[0] for app, grants in (await self.grants()).items() if len(grants) == 1}
        for app, current in tuple(self.connections.items()):
            if allowed.get(app) != current.grant:
                self.connections.pop(app)
                await self._close(current)
            elif current.task.done():
                self.connections.pop(app)
                await asyncio.gather(current.task, return_exceptions=True)
                self.cooldowns[app] = current.grant.generation, self.clock() + _RECONNECT_WAIT
                await self._lease(current, release_status="unavailable")
            elif not await self._lease(current):
                self.connections.pop(app)
                await self._close(current)
        for app, (generation, until) in tuple(self.cooldowns.items()):
            grant = allowed.get(app)
            if grant is None or grant.generation != generation or self.clock() >= until:
                self.cooldowns.pop(app)
        for app, grant in allowed.items():
            if app in self.connections or app in self.cooldowns or len(self.connections) >= self.max_apps:
                continue
            current = Connection(grant)
            if await self._lease(current):
                current.task = asyncio.create_task(self._run_socket(current))
                self.connections[app] = current
        await self._next_work(allowed)

    async def close(self):
        live = tuple(self.connections.values())
        self.connections.clear()
        operations = (*self.processing.values(), *self.submitting.values())
        self.processing.clear()
        self.submitting.clear()
        for operation in operations:
            operation.cancel()
        await asyncio.gather(*operations, return_exceptions=True)
        await asyncio.gather(*(self._close(connection) for connection in live))
