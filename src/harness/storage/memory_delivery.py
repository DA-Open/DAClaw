"""Atomic inbox, notice deduplication and feedback in the memory store."""
import asyncio

from ..contracts import Event, EventType, NoticeReservation, NotFound
from ..delivery.inbox import INBOX_SOURCE, delta, inbox_mutation, projection_changes, snapshot
from ..delivery.rules import acknowledged_item, ack_transition, auto_delivery_allowed, suppress_duplicate, versions_are_current
from ..personal.transform_types import watch_covered
from ..proactive_types import NoticeRecord
from .memory import _copy, _replace
from .memory_proactive import update_feedback
from .runtime_controls import pause_keys


class InMemoryDeliveryRepository:
    def __init__(self, store):
        self._s = store
        store.inbox, store.notices = {}, {}

    async def list(self, scope_id, *, subscription_id=None):
        async with self._s.read():
            return [_copy(i) for i in self._s.inbox.values()
                    if i.scope_id == scope_id and (subscription_id is None or i.subscription_id == subscription_id)]

    async def sync_inbox(self, scope_id, clock, read_views, *, after, limit):
        async with self._s.lock:
            self._s.inbox_reader = asyncio.current_task()
            try:
                now = clock()
                views = {row["id"]: row for row in await read_views(now)}
            finally:
                self._s.inbox_reader = None
            feed = [event for event in self._s.events if event.scope_id == scope_id
                    and event.source == INBOX_SOURCE and event.type == EventType.INBOX_CHANGED]
            latest = {event.payload["id"]: event for event in feed}
            for event in projection_changes(scope_id, views, latest, now):
                stored = self._s.append_event(event)
                latest[stored.payload["id"]] = stored
                feed.append(stored)
            if after is None:
                return snapshot(views, latest)
            page = [event for event in feed if event.seq > after][:limit + 1]
            return delta(views, latest, page, after, limit)

    async def get(self, scope_id, item_id):
        async with self._s.lock:
            item = self._s.inbox.get(item_id)
            if item is None or item.scope_id != scope_id:
                raise NotFound("inbox item not found")
            return _copy(item)

    async def reserve_notice(self, item, channel, now, *, initial_attempt: Event | None = None):
        async with self._s.lock:
            item = self._s.inbox[item.id]
            sub = self._s.subscriptions[item.subscription_id]
            from ..tasks.proactive_controller import active
            if not active(sub, now) or item.valid_until <= now or item.status == "cancelled":
                return NoticeReservation(outcome="suppressed", dedup_key=item.dedup_key, reason="inactive or expired")
            if channel == "feishu" and item.status != "pending":
                return NoticeReservation(outcome="suppressed", dedup_key=item.dedup_key, reason="notice acknowledged")
            if not auto_delivery_allowed(item, sub, now):
                return NoticeReservation(outcome="suppressed", dedup_key=item.dedup_key, reason="automatic delivery disabled")
            if self._s.pauses().intersection(pause_keys(item.scope_id, item.subscription_id, actor_id=sub.owner_id)):
                return NoticeReservation(outcome="suppressed", dedup_key=item.dedup_key, reason="delivery is paused")
            if item.source_versions and not _is_current(self._s, item):
                return NoticeReservation(outcome="suppressed", dedup_key=item.dedup_key, reason="dataset version superseded")
            key = (item.scope_id, item.dedup_key)
            previous = self._s.notices.get(key)
            if previous and previous.valid_until > now and previous.severity >= item.score:
                return NoticeReservation(outcome="already_reserved", dedup_key=item.dedup_key)
            notice = NoticeRecord(scope_id=item.scope_id, dedup_key=item.dedup_key, task_id=item.task_id,
                                  channel=channel, severity=item.score, valid_until=item.valid_until)
            reserved = _replace(item, notice_reserved=True, mode="digest" if item.mode == "notify" else item.mode)
            if initial_attempt is not None and self._s.append_event(initial_attempt).id != initial_attempt.id:
                return NoticeReservation(outcome="already_reserved", dedup_key=item.dedup_key)
            self._s.notices[key] = notice
            self._s.inbox[item.id] = reserved
            return NoticeReservation(outcome="reserved", dedup_key=item.dedup_key, notice_id=item.id, expires_at=item.valid_until)

    async def reserve_silent_digest(self, scope_id, dedup_key, item_ids):
        async with self._s.lock:
            batch = self._s.notices.setdefault((scope_id, dedup_key), {"item_ids": list(item_ids)})
            return list(batch["item_ids"])

    async def failure_status(self, scope_id, item_id):
        async with self._s.read():
            return self._s.notices.get((scope_id, f"failure-ack:{item_id}"), {}).get("status", "pending")

    async def ack_failure(self, scope_id, item_id, status, label, label_source, now, read_failure, **edit):
        async with self._s.lock:
            self._s.inbox_reader = asyncio.current_task()
            try:
                row = await read_failure(now)
            finally:
                self._s.inbox_reader = None
            advance, label = ack_transition(row["status"], status, label, label_source)
            record = update_feedback(self._s, row["subscription_id"], row["task_id"], label, label_source, now, **edit)
            if advance:
                row["status"] = status
                self._s.notices[scope_id, f"failure-ack:{item_id}"] = {"status": status}
                self._s.append_event(inbox_mutation(scope_id, item_id, now, "ack"))
            return row | record.feedback()

    async def ack(self, scope_id, item_id, status, label, label_source, now, *, authorize=None, **edit):
        async with self._s.lock:
            item = self._s.inbox.get(item_id)
            if item is None or item.scope_id != scope_id:
                raise NotFound("inbox item not found")
            advance, label = ack_transition(item.status, status, label, label_source)
            if authorize is not None and not authorize(self._s.subscriptions[item.subscription_id], item, now):
                raise NotFound("background result is unavailable")
            record = update_feedback(self._s, item.subscription_id, item.task_id, label, label_source, now, **edit)
            if advance:
                item = _replace(item, status=status)
                self._s.inbox[item.id] = item
                self._s.notices[(scope_id, item.dedup_key)] = NoticeRecord(scope_id=scope_id,
                    dedup_key=item.dedup_key, task_id=item.task_id, channel="inbox",
                    severity=item.score, valid_until=item.valid_until)
                if item.mode != "silent":
                    self._s.append_event(inbox_mutation(scope_id, item.id, now, "ack"))
            return acknowledged_item(item, record)


def publish(store, item, now):
    from ..tasks.proactive_controller import active
    sub = store.subscriptions[item.subscription_id]
    if not active(sub, now):
        return
    if item.source_versions and not _is_current(store, item):
        item = _replace(item, mode="silent", suppressed_by="superseded")
    item = suppress_duplicate(item, store.notices.get((item.scope_id, item.dedup_key)), now)
    store.inbox[item.id] = _copy(item)
    store.append_event(Event(scope_id=item.scope_id, task_id=item.task_id, type=EventType.BACKGROUND_RESULT_READY,
        subject_ref=item.subject_ref, payload={"inbox_id": item.id, "result_ref": item.result_ref,
        "mode": item.mode, "score": item.score, "policy_version": "proactive-delivery@1",
        "valid_until": item.valid_until.isoformat()}, occurred_at=now, received_at=now))
    if item.mode != "silent":
        store.append_event(inbox_mutation(item.scope_id, item.id, now, "publish"))


def _is_current(store, item):
    from .memory_proactive import covered_versions

    current = covered_versions(store, item.scope_id, set(item.source_versions))
    return versions_are_current(item, current) and watch_covered(current)
