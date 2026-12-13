"""Dispatch verified notices and reconcile incomplete sends without changing the Feishu UUID."""

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from hashlib import sha256
from typing import Literal, get_args
from uuid import NAMESPACE_URL, uuid5

from ..contracts import Actor, AgentRole, Event, EventType, NoticeOutcome, NoticeRequest, NotFound, utcnow
from ..storage.runtime_controls import pause_keys
from ..tools.connectors.feishu import FeishuSendConnector, RECONCILE_WINDOW
from ..tools.feishu_routes import PERSONAL_ID_TYPES, personal_recipients
from .rules import ATTEMPT_SOURCE, RESULT_SOURCE, ROUTING_SOURCE, auto_delivery_allowed
from .service import DeliveryService

ReceiveIdType = Literal["chat_id", "open_id", "user_id", "union_id", "email"]
RECEIVE_ID_TYPES = get_args(ReceiveIdType)


@dataclass(frozen=True)
class DispatchResult:
    status: Literal["succeeded", "failed", "unknown", "suppressed", "denied", "deduplicated",
                    "manual_confirmation_required"]
    receipt_ref: str | None = None
    reason: str | None = None


def _recipient_digest(recipient: str) -> str:
    return "sha256:" + sha256(recipient.encode()).hexdigest()


@dataclass(frozen=True)
class _Route:
    recipient: str
    grant_ref: str
    bot_id: str = "deployment"
    app_id: str | None = None
    secret: str | None = field(default=None, repr=False, compare=False)
    selected_since: datetime | None = None
    selection_generation: str | None = None

    def includes(self, item):
        return self.selected_since is None or item.created_at >= self.selected_since

    def matches(self, attempt):
        return (self.bot_id == attempt.get("bot_id", "deployment")
                and _recipient_digest(self.recipient) == attempt["receive_id"]
                and ("app_id" not in attempt and self.bot_id == "deployment" or self.app_id == attempt.get("app_id")))


def actor_recipient_bindings(tokens):
    """Group deployment token identities, including actors without an explicit route."""
    bindings = {}
    for entry in tokens:
        scope = bindings.setdefault(entry["scope_id"], {})
        actor = entry["actor_id"]
        previous = scope.setdefault(actor, None)
        if "feishu_recipient" in entry:
            recipient = entry["feishu_recipient"]
            if not isinstance(recipient, str):
                raise ValueError("feishu_recipient must be a typed recipient")
            kind, _, value = recipient.partition(":")
            if kind not in PERSONAL_ID_TYPES or not value.strip() or value != value.strip():
                raise ValueError("feishu_recipient must identify an individual user")
            if previous and previous != recipient:
                raise ValueError("tokens for the same actor have conflicting Feishu recipients")
            if any(other != actor and dest == recipient for other, dest in scope.items()):
                raise ValueError("a personal Feishu recipient belongs to more than one actor in this scope")
            scope[actor] = recipient
    return bindings


class NoticeDispatcher:
    """Reserve a notice, journal each HTTP attempt, then record its outcome."""

    def __init__(self, delivery: DeliveryService, connector: FeishuSendConnector, *, actor_bindings=None, system_clock=utcnow,
                 max_attempts: int = 3, reconcile_grace_sec: int = 60):
        self.actor_bindings = actor_bindings
        self.delivery = delivery
        self.connector = connector
        self.system_clock = system_clock
        self.max_attempts = max_attempts
        self.reconcile_grace = timedelta(seconds=reconcile_grace_sec)
        self.feishu_bots = None

    def _recipient_grant(self, scope_id: str, recipient: str, *, personal_schedule=False):
        policy = self.delivery.policy
        tool = self.connector.spec.name
        grant = policy.user_grant(scope_id, AgentRole.PROACTIVE)
        if (grant and grant.recipients and recipient in grant.recipients
                and (grant.tools is None or tool in grant.tools) and (personal_schedule or tool not in policy.disabled_tools)
                and policy.check_recipient(tool, recipient, scope_id=scope_id, role=AgentRole.PROACTIVE).allowed):
            return grant
        return None

    def _recipients(self, scope_id):
        policy = self.delivery.policy
        return [
            recipient for recipient in sorted(policy.allowed_recipients.get(self.connector.spec.name, ()))
            if recipient.partition(":")[0] in RECEIVE_ID_TYPES and self._recipient_grant(scope_id, recipient)
        ]

    def _owner_recipients(self, scope_id, owner):
        return personal_recipients(self.actor_bindings, scope_id, owner, self._recipients(scope_id))

    def personal_route_active(self, scope_id, owner) -> bool:
        return len(self._owner_recipients(scope_id, owner)) == 1

    async def selected_route_active(self, actor: Actor) -> bool:
        return await self._route(actor.scope_id, actor.actor_id) is not None

    async def route_for_actor(self, scope_id, owner):
        """Resolve the current, personally authorized destination for a notice."""
        if not self.feishu_bots or not self.feishu_bots.manages(Actor(scope_id=scope_id, actor_id=owner)):
            return None
        return await self._route(scope_id, owner)

    async def route_for_personal_schedule(self, actor: Actor):
        """Allow opted-in account schedules without opening the model's send tool."""
        if not self.feishu_bots or (actor.scope_id, actor.actor_id) not in self.feishu_bots.accounts:
            return None
        return await self._route(actor.scope_id, actor.actor_id, personal_schedule=True)

    async def _route(self, scope_id, owner, *, personal_schedule=False):
        actor = Actor(scope_id=scope_id, actor_id=owner)
        registered = self.feishu_bots is not None and self.feishu_bots.manages(actor)
        selected = await self.feishu_bots.selected(actor) if registered else {"id": "deployment"}
        if not selected:
            return None
        since = datetime.fromisoformat(selected["selected_since"]) if selected.get("selected_since") else None
        generation = selected.get("selection_generation")
        if selected["id"] == "deployment":
            allowed = self._owner_recipients(scope_id, owner)
            if len(allowed) == 1:
                app_id = self.feishu_bots.app_id if registered else None
                return _Route(allowed[0], self._recipient_grant(scope_id, allowed[0]).ref,
                              app_id=app_id, selected_since=since, selection_generation=generation)
            return None
        # An existing personal grant stays the authorization anchor even though
        # Feishu assigns a different open_id to the same human in each app.
        binding = (self.actor_bindings or {}).get(scope_id, {}).get(owner)
        if binding:
            # The account's opted-in schedule only delivers through the selected,
            # verified personal bot. The model tool and deployment route stay disabled.
            grant = self._recipient_grant(scope_id, binding, personal_schedule=personal_schedule)
        else:
            # Only actors explicitly opted into self-managed personal bots get
            # here. An explicitly narrowed recipient/tool grant still applies.
            policy = self.delivery.policy
            tool = self.connector.spec.name
            grant = policy.user_grant(scope_id, AgentRole.PROACTIVE)
            if (not grant or grant.recipients is not None or (not personal_schedule and tool in policy.disabled_tools)
                    or (grant.tools is not None and tool not in grant.tools)):
                return None
        if grant is None:
            return None
        return _Route(selected["recipient"], grant.ref, selected["id"],
                      selected["app_id"], selected["app_secret"], selected_since=since,
                      selection_generation=generation)

    async def dispatch_pending(self) -> None:
        repos = self.delivery.repos
        for scope_id in sorted(self.delivery.policy.users):
            recipients = self._recipients(scope_id)
            if not recipients and not self.feishu_bots:
                continue
            items = [item for item in await repos.delivery.list(scope_id)
                     if item.mode == "notify" and item.status == "pending" and not item.notice_reserved]
            if not items:
                continue
            blocked = []
            for item in items:
                sub = await repos.subscriptions.get(scope_id, item.subscription_id)
                route = await self._route(scope_id, sub.owner_id)
                if route is None:
                    ambiguous = len(self._owner_recipients(scope_id, sub.owner_id)) > 1
                    blocked.append((item, "recipient_not_unique" if ambiguous else "actor_recipient_unbound"))
                    continue
                if not route.includes(item):
                    continue
                recipient_type, recipient_id = route.recipient.split(":", 1)
                await self.dispatch(scope_id, item.id, recipient_id, recipient_type)
            if blocked:
                await self._record_blocked_routes(scope_id, blocked)

    async def _record_blocked_routes(self, scope_id, blocked):
        events = self.delivery.repos.events
        recorded = await events.latest_notice_events(scope_id, {item.id for item, _ in blocked}, (ROUTING_SOURCE,))
        for item, reason in blocked:
            if item.id in recorded or not await self.delivery.accessible(scope_id, item):
                continue
            now = self.system_clock()
            await events.append(Event(
                scope_id=scope_id, task_id=item.task_id, subject_ref=item.subject_ref,
                type=EventType.TOOL_ACTION, source=ROUTING_SOURCE,
                source_event_id=f"feishu:{item.id}:{reason}",
                occurred_at=now, received_at=now, payload={
                    "kind": "notice_delivery_blocked", "status": "not_sent", "channel": "feishu",
                    "inbox_item_id": item.id, "subscription_id": item.subscription_id,
                    "reason": reason,
                },
            ))

    async def dispatch(
        self, scope_id: str, inbox_item_id: str, receive_id: str,
        receive_id_type: ReceiveIdType = "open_id",
    ) -> DispatchResult:
        if not receive_id or receive_id_type not in RECEIVE_ID_TYPES:
            raise ValueError("a Feishu recipient and supported recipient type are required")
        recipient = f"{receive_id_type}:{receive_id}"
        repos = self.delivery.repos
        try:
            item = await repos.delivery.get(scope_id, inbox_item_id)
            sub = await repos.subscriptions.get(scope_id, item.subscription_id)
            route = await self._route(scope_id, sub.owner_id)
            if route is None or route.recipient != recipient:
                return DispatchResult("denied")
            if not route.includes(item):
                return DispatchResult("suppressed")
            if item.status != "pending" or not await self.delivery.accessible(scope_id, item):
                return DispatchResult("suppressed")
        except NotFound:
            return DispatchResult("suppressed")
        if item.mode != "notify" and not item.notice_reserved:
            return DispatchResult("suppressed")
        if item.notice_reserved:
            return DispatchResult("deduplicated")
        initial = self._pending_event(item, route, number=1)
        reservation = await self.delivery.reserve_notice(NoticeRequest(
            scope_id=scope_id, recipient=receive_id, result_ref=item.result_ref,
            channel="feishu", dedup_key=item.dedup_key,
        ), initial_attempt=initial)
        if reservation.outcome != NoticeOutcome.RESERVED:
            status = "deduplicated" if reservation.outcome == NoticeOutcome.ALREADY_RESERVED else "suppressed"
            return DispatchResult(status)
        return await self._send_attempt(item, recipient, initial)

    async def _authorize_send(self, item, attempt, *, replaying):
        scope_id = item.scope_id
        repos = self.delivery.repos
        try:
            current = await repos.delivery.get(scope_id, item.id)
            sub = await repos.subscriptions.get(scope_id, current.subscription_id)
            if ((await repos.events.pauses()).intersection(pause_keys(scope_id, sub.id, actor_id=sub.owner_id))
                    or not auto_delivery_allowed(current, sub, self.delivery.clock())):
                return DispatchResult("suppressed")
            body = await self.delivery.read(scope_id, item.id)
            # The result/permission reads above can block while the UI acknowledges the notice.
            latest = await repos.delivery.get(scope_id, item.id)
            if replaying and latest.status in {"read", "handled", "ignored"}:
                return DispatchResult("manual_confirmation_required", reason="acknowledged_before_replay")
            if latest.status != "pending":
                return DispatchResult("suppressed")
        except NotFound:
            return DispatchResult("suppressed")
        route = await self._route(scope_id, sub.owner_id)
        if route is None or not route.matches(attempt):
            return DispatchResult("denied")
        if not route.includes(item):
            return DispatchResult("suppressed", reason="before_bot_connection")
        return body, route

    def _pending_event(self, item, route, *, number: int, first_attempt_at: datetime | None = None):
        recipient = route.recipient
        uuid = str(uuid5(NAMESPACE_URL, f"daraos:feishu:{item.scope_id}:{item.dedup_key}"))
        now = self.system_clock()
        return Event(
            scope_id=item.scope_id, task_id=item.task_id, subject_ref=item.subject_ref,
            type=EventType.TOOL_ACTION, source=ATTEMPT_SOURCE,
            source_event_id=f"feishu:{item.dedup_key}:attempt:{number}:pending",
            occurred_at=now, received_at=now, payload={
                "kind": "notice_delivery_attempt", "status": "pending", "channel": "feishu",
                "inbox_item_id": item.id, "subscription_id": item.subscription_id,
                "dedup_key": item.dedup_key, "receive_id_type": recipient.partition(":")[0],
                "receive_id": _recipient_digest(recipient), "uuid": uuid,
                "first_attempt_at": (first_attempt_at or now).isoformat(), "attempt": number,
                "grant_ref": route.grant_ref, "bot_id": route.bot_id,
                **({"app_id": route.app_id} if route.app_id else {}),
            },
        )

    async def _send_attempt(self, item, recipient, stored: Event):
        first_attempt_at = datetime.fromisoformat(stored.payload["first_attempt_at"])
        receive_type, receive_id = recipient.split(":", 1)
        replaying = stored.payload["attempt"] > 1
        checked = await self._authorize_send(item, stored.payload, replaying=replaying)
        if isinstance(checked, DispatchResult):
            await self._finish(stored, checked)
            return checked
        body, route = checked
        if route.grant_ref != stored.payload["grant_ref"]:
            result = DispatchResult("unknown")
            await self._finish(stored, result)
            return result
        if self.system_clock() - first_attempt_at >= RECONCILE_WINDOW:
            result = DispatchResult("manual_confirmation_required", reason="replay_window_expired")
            await self._finish(stored, result)
            return result
        draft = body.get("decision", {}).get("draft")
        text = f"{draft['title']}\n{draft['body']}" if draft else item.topic
        result = DispatchResult("unknown")
        denial = None

        async def authorized():
            nonlocal denial
            current = await self._authorize_send(item, stored.payload, replaying=replaying)
            if isinstance(current, DispatchResult):
                denial = current
            elif current[1].grant_ref != route.grant_ref:
                denial = DispatchResult("unknown")
            return denial is None

        try:
            reply = await self.connector._send(stored.payload["uuid"], {
                "receive_id_type": receive_type, "receive_id": receive_id, "text": text,
            }, first_attempt_at, reconciling=replaying, before_send=authorized,
                **({"credentials": (route.app_id, route.secret)} if route.secret else {}))
            if reply.status == "unsupported":
                result = DispatchResult("manual_confirmation_required", reason="replay_window_expired")
            else:
                result = DispatchResult(reply.status, reply.receipt_ref)
            result = denial or result
        finally:
            await self._finish(stored, result)
        return result

    async def _finish(self, attempt, result, *, terminal=False):
        stage = "stop" if terminal else "result"
        payload = attempt.payload | {
            "kind": "notice_delivered" if result.status == "succeeded" else "notice_delivery_unconfirmed",
            "status": result.status,
        }
        if result.reason is not None:
            payload["reason"] = result.reason
        if terminal:
            payload["previous_status"] = attempt.payload["status"]
        if result.status == "succeeded" and result.receipt_ref:
            payload.update(receipt_ref=result.receipt_ref, code=0)
        now = self.system_clock()
        await self.delivery.repos.events.append(Event(
            scope_id=attempt.scope_id, task_id=attempt.task_id, subject_ref=attempt.subject_ref,
            type=EventType.TOOL_ACTION, source=RESULT_SOURCE,
            source_event_id=f"{attempt.source_event_id.removesuffix(':pending').removesuffix(':result')}:{stage}",
            payload=payload, occurred_at=now, received_at=now,
        ))

    async def recover(self, now: datetime) -> None:
        repos = self.delivery.repos
        for event in await repos.events.unsettled_notices((ATTEMPT_SOURCE, RESULT_SOURCE)):
            scope_id, record = event.scope_id, event.payload
            if scope_id not in self.delivery.policy.users:
                await self._finish(event, DispatchResult("denied", reason="scope_revoked"), terminal=True)
                continue
            if now < event.occurred_at + self.reconcile_grace:
                continue
            first = datetime.fromisoformat(record["first_attempt_at"])
            window_expired = now - first >= RECONCILE_WINDOW
            if window_expired or record["attempt"] >= self.max_attempts:
                reason = "replay_window_expired" if window_expired else "attempt_limit_reached"
                await self._finish(event, DispatchResult("manual_confirmation_required", reason=reason), terminal=True)
                continue
            try:
                subscription = await repos.subscriptions.get(scope_id, record["subscription_id"])
            except NotFound:
                await self._finish(event, DispatchResult("suppressed"), terminal=True)
                continue
            if (await repos.events.pauses()).intersection(
                    pause_keys(scope_id, subscription.id, actor_id=subscription.owner_id)):
                continue
            route = await self._route(scope_id, subscription.owner_id)
            if route is None or not route.matches(record):
                await self._finish(event, DispatchResult("denied", reason="recipient_not_authorized"), terminal=True)
                continue
            recipient = route.recipient
            try:
                item = await repos.delivery.get(scope_id, record["inbox_item_id"])
            except NotFound:
                await self._finish(event, DispatchResult("suppressed"), terminal=True)
                continue
            checked = await self._authorize_send(item, record, replaying=True)
            if isinstance(checked, DispatchResult):
                if (record["status"] == "unknown" and checked.status == "suppressed"
                        and not await self.delivery.accessible(scope_id, item)
                        and await self.delivery.accessible(scope_id, item, explicit=True)):
                    # A stale result cannot be replayed, but its original receipt is still unresolved.
                    continue
                await self._finish(event, checked, terminal=True)
                continue
            _, route = checked
            if route.grant_ref != record["grant_ref"]:
                await self._finish(event, DispatchResult("denied", reason="grant_changed"), terminal=True)
                continue
            retry = self._pending_event(item, route, number=record["attempt"] + 1,
                                        first_attempt_at=first)
            stored = await repos.events.append(retry)
            if stored.id == retry.id:
                await self._send_attempt(item, recipient, stored)
