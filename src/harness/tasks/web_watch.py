"""Run account-owned public page checks and deliver their durable change records."""
import asyncio
from hashlib import sha256
from uuid import NAMESPACE_URL, uuid5

from ..contracts import Actor, canonical_json
from ..storage.runtime_controls import pause_keys
from ..tools.connectors.feishu import RECONCILE_WINDOW


def change_topic(change):
    return f"网页有更新 · {change['name']}"


def change_projection(change):
    delivery = change["delivery_status"]
    status = {"sent": "succeeded", "retry": "unknown", "skipped": "suppressed"}.get(delivery, delivery)
    return {"id": change["id"], "kind": "web_change", "topic": change_topic(change),
            "created_at": change["created_at"].isoformat(), "summary": change["summary"],
            "delivery": {"channel": "feishu", "status": status}}


class WebWatchRunner:
    def __init__(self, store, reader, events, dispatcher, clock, *, auto_dispatch, actors=None, web_watch_accounts=()):
        self.store, self.reader, self.events = store, reader, events
        self.dispatcher, self.clock = dispatcher, clock
        self.auto_dispatch, self.actors = auto_dispatch, actors
        self.web_watch_accounts = frozenset(web_watch_accounts)

    async def unavailable_reason(self, actor):
        if (self.actors is not None and (actor.scope_id, actor.actor_id) not in self.actors
                and actor.account_id not in self.web_watch_accounts):
            return "此账号尚未开通网页关注。可将个人信息中的账号标识发给管理员申请开通。"
        if (await self.events.pauses()).intersection(pause_keys(actor.scope_id, actor_id=actor.actor_id)):
            return "后台检查已暂停，恢复调度后可以继续。"
        return None

    async def allowed(self, row):
        return await self.unavailable_reason(Actor(scope_id=row["scope_id"], actor_id=row["actor_id"])) is None

    async def tick(self):
        rules = await self.store.claim_due(self.clock(), limit=4)
        if rules:
            await asyncio.gather(*(self._check(rule) for rule in rules))
        changes = await self.store.claim_changes(self.clock(), limit=4)
        if changes:
            await asyncio.gather(*(self._deliver(change) for change in changes))

    async def _check(self, rule):
        if not await self.allowed(rule):
            await self.store.defer(rule, self.clock())
            return
        try:
            snapshot = await self.reader(rule["url"])
        except (ConnectionError, ValueError) as exc:
            await self.store.complete(rule, self.clock(), error=str(exc))
            return
        if not await self.allowed(rule):
            await self.store.defer(rule, self.clock())
            return
        await self.store.complete(rule, self.clock(), snapshot=snapshot)

    async def _deliver(self, change):
        status, receipt = await self._attempt(change)
        await self.store.finish_change(change, self.clock(), status, receipt=receipt)

    async def _attempt(self, change):
        scope, owner = change["scope_id"], change["actor_id"]
        replay = change.get("first_attempt_at") is not None
        stopped = "manual_confirmation_required" if replay else "skipped"
        if not self.auto_dispatch or not await self.allowed(change):
            return stopped, None
        route = await self.dispatcher.route_for_actor(scope, owner)
        created = change["created_at"]
        if route is None or (route.selected_since is not None and created < route.selected_since):
            return stopped, None
        key = sha256(canonical_json([scope, owner, route.bot_id, route.app_id, route.recipient,
                                     route.grant_ref, route.selected_since.isoformat() if route.selected_since else None]).encode()).hexdigest()
        now = self.clock()
        first_attempt = change.get("first_attempt_at") or now
        if now - first_attempt >= RECONCILE_WINDOW:
            return "manual_confirmation_required", None
        if not await self.store.bind_route(change, key, now):
            return stopped, None

        async def authorized():
            if not await self.store.change_active(change, route_key=key, now=self.clock()) or not await self.allowed(change):
                return False
            return await self.dispatcher.route_for_actor(scope, owner) == route

        kind, address = route.recipient.split(":", 1)
        result = await self.dispatcher.connector._send(
            str(uuid5(NAMESPACE_URL, "daraos:web-watch:" + change["id"])),
            {"receive_id_type": kind, "receive_id": address,
             "text": f"{change_topic(change)}\n{change['summary']}\n{change['url']}"},
            first_attempt, reconciling=replay, before_send=authorized,
            **({"credentials": (route.app_id, route.secret)} if route.secret else {}))
        status = {"succeeded": "sent", "unknown": "retry", "unsupported": stopped}.get(result.status, "failed")
        return status, result.receipt_ref
