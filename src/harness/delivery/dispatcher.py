"""Dispatch a verified Watch inbox item through the approved Feishu connector."""

from dataclasses import dataclass
from hashlib import sha256
from typing import Literal, get_args
from uuid import NAMESPACE_URL, uuid5

from ..contracts import AgentRole, AuthorizedCall, Event, EventType, NoticeOutcome, NoticeRequest, NotFound, utcnow
from ..storage.runtime_controls import pause_keys
from ..tools.connectors.feishu import FeishuSendConnector
from .rules import auto_delivery_allowed
from .service import DeliveryService

ReceiveIdType = Literal["chat_id", "open_id", "user_id", "union_id", "email"]
RECEIVE_ID_TYPES = get_args(ReceiveIdType)


@dataclass(frozen=True)
class DispatchResult:
    status: Literal["succeeded", "failed", "unknown", "suppressed", "denied", "deduplicated"]
    receipt_ref: str | None = None


class NoticeDispatcher:
    """Reserve a notice across channels before doing any HTTP work.

    Keep the reservation when the send fails or becomes uncertain. Retrying an
    uncertain send across process restarts requires a separate recovery policy.
    """

    def __init__(self, delivery: DeliveryService, connector: FeishuSendConnector, *, system_clock=utcnow):
        self.delivery = delivery
        self.connector = connector
        self.system_clock = system_clock

    def _recipient_allowed(self, scope_id: str, recipient: str) -> bool:
        policy = self.delivery.policy
        tool = self.connector.spec.name
        grant = policy.user_grant(scope_id, AgentRole.PROACTIVE)
        return bool(
            grant and grant.recipients and recipient in grant.recipients
            and (grant.tools is None or tool in grant.tools) and tool not in policy.disabled_tools
            and policy.check_recipient(tool, recipient, scope_id=scope_id, role=AgentRole.PROACTIVE).allowed
        )

    async def dispatch_pending(self) -> None:
        policy = self.delivery.policy
        for scope_id in sorted(policy.users):
            grant = policy.user_grant(scope_id, AgentRole.PROACTIVE)
            if grant is None or not grant.recipients:
                continue
            recipients = [recipient for recipient in grant.recipients
                          if recipient.partition(":")[0] in RECEIVE_ID_TYPES
                          and self._recipient_allowed(scope_id, recipient)]
            if len(recipients) != 1:
                continue
            recipient_type, recipient_id = recipients[0].split(":", 1)
            for item in await self.delivery.repos.delivery.list(scope_id):
                if item.mode == "notify" and not item.notice_reserved:
                    await self.dispatch(scope_id, item.id, recipient_id, recipient_type)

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
            if item.status == "cancelled" or not await self.delivery.accessible(scope_id, item):
                return DispatchResult("suppressed")
        except NotFound:
            return DispatchResult("suppressed")
        if item.mode != "notify" and not item.notice_reserved:
            return DispatchResult("suppressed")
        if not self._recipient_allowed(scope_id, recipient):
            return DispatchResult("denied")
        if item.notice_reserved:
            return DispatchResult("deduplicated")
        reservation = await self.delivery.reserve_notice(NoticeRequest(
            scope_id=scope_id, recipient=receive_id, result_ref=item.result_ref,
            channel="feishu", dedup_key=item.dedup_key,
        ))
        if reservation.outcome != NoticeOutcome.RESERVED:
            status = "deduplicated" if reservation.outcome == NoticeOutcome.ALREADY_RESERVED else "suppressed"
            return DispatchResult(status)

        # Reservation also marks the item as digest. Recheck current policy and
        # result freshness without requiring the old notify mode a second time.
        try:
            current = await repos.delivery.get(scope_id, item.id)
            sub = await repos.subscriptions.get(scope_id, current.subscription_id)
            pauses = await repos.events.pauses()
            if (current.status == "cancelled" or pauses.intersection(pause_keys(scope_id, sub.id))
                    or not auto_delivery_allowed(current, sub, self.delivery.clock())):
                return DispatchResult("suppressed")
            result = await self.delivery.read(scope_id, item.id)
        except NotFound:
            return DispatchResult("suppressed")
        if not self._recipient_allowed(scope_id, recipient):
            return DispatchResult("denied")
        draft = result.get("decision", {}).get("draft")
        text = f"{draft['title']}\n{draft['body']}" if draft else item.topic
        result = await self.connector.execute(AuthorizedCall(
            action_id=str(uuid5(NAMESPACE_URL, f"daraos:feishu:{scope_id}:{item.dedup_key}")),
            scope_id=scope_id, task_id=item.task_id, attempt_id="delivery",
            tool=self.connector.spec.name, logical_key=item.dedup_key, agent_role=AgentRole.PROACTIVE,
            args={"receive_id_type": receive_id_type, "receive_id": receive_id, "text": text},
        ))
        status = result.status.value
        payload = {
            "kind": "notice_delivered" if status == "succeeded" else "notice_delivery_unconfirmed",
            "channel": "feishu", "inbox_item_id": item.id, "subscription_id": item.subscription_id,
            "dedup_key": item.dedup_key, "receive_id_type": receive_id_type,
            "receive_id": "sha256:" + sha256(recipient.encode()).hexdigest(),
            "status": status,
        }
        if result.receipt_ref:
            payload.update(receipt_ref=result.receipt_ref, code=0)
        now = self.system_clock()
        await repos.events.append(Event(
            scope_id=scope_id, task_id=item.task_id, subject_ref=item.subject_ref,
            type=EventType.TOOL_ACTION, source="delivery.feishu", source_event_id=f"feishu:{item.dedup_key}",
            payload=payload, occurred_at=now, received_at=now,
        ))
        return DispatchResult(status, result.receipt_ref)
