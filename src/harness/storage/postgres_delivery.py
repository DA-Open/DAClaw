"""Atomic inbox publication and cross-channel notice reservations."""
from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert

from ..contracts import Event, EventType, NoticeReservation, NotFound
from ..delivery.inbox import INBOX_SOURCE, delta, inbox_mutation, projection_changes, snapshot
from ..delivery.rules import acknowledged_item, ack_transition, auto_delivery_allowed, suppress_duplicate, versions_are_current
from ..personal.transform_types import watch_covered
from ..proactive_types import InboxItem, NoticeRecord
from . import schema as s
from .postgres import _dump, _event
from .postgres_proactive import lock_scope, PgSubscriptionRepository
from .runtime_controls import pause_keys
from ..tasks.proactive_controller import active


def _item(row):
    return InboxItem.model_validate({**row["body"], "status": row["status"]})


class PgDeliveryRepository:
    def __init__(self, db):
        self._db = db

    async def list(self, scope_id, *, subscription_id=None):
        query = select(s.inbox_items).where(s.inbox_items.c.scope_id == scope_id)
        if subscription_id is not None:
            query = query.where(s.inbox_items.c.subscription_id == subscription_id)
        async with self._db.read() as conn:
            return [_item(r) for r in (await conn.execute(query)).mappings()]

    async def sync_inbox(self, scope_id, clock, read_views, *, after, limit):
        async with self._db.engine.begin() as conn:
            await lock_scope(conn, scope_id)
            # Snapshot reads do not acquire task/usage row locks.
            await self._db.lock_events(conn, scope_id)
            reader = self._db.inbox_connection.set(conn)
            try:
                now = clock()
                views = {row["id"]: row for row in await read_views(now)}
            finally:
                self._db.inbox_connection.reset(reader)
            events = s.events.c
            feed = select(s.events).where(events.scope_id == scope_id, events.source == INBOX_SOURCE,
                                          events.type == EventType.INBOX_CHANGED.value)
            identity = events.payload["id"].astext
            rank = func.row_number().over(partition_by=identity, order_by=events.seq.desc())
            ranked = feed.add_columns(rank.label("inbox_rank")).subquery()
            newest = select(*(ranked.c[column.name] for column in events)).where(ranked.c.inbox_rank == 1)
            rows = (await conn.execute(newest)).mappings()
            latest = {row["payload"]["id"]: _event(row) for row in rows}
            for event in projection_changes(scope_id, views, latest, now):
                latest[event.payload["id"]] = await self._db.append_event(conn, event)
            if after is None:
                return snapshot(views, latest)
            rows = (await conn.execute(feed.where(events.seq > after).order_by(events.seq).limit(limit + 1))).mappings()
            return delta(views, latest, [_event(row) for row in rows], after, limit)

    async def _get(self, conn, scope_id, item_id):
        row = (await conn.execute(select(s.inbox_items).where(s.inbox_items.c.id == item_id,
               s.inbox_items.c.scope_id == scope_id))).mappings().first()
        if row is None:
            raise NotFound("inbox item not found")
        return _item(row)

    async def get(self, scope_id, item_id):
        async with self._db.engine.connect() as conn:
            return await self._get(conn, scope_id, item_id)

    async def reserve_notice(self, item, channel, now, *, initial_attempt: Event | None = None):
        async with self._db.engine.begin() as conn:
            await lock_scope(conn, item.scope_id)
            item = await self._get(conn, item.scope_id, item.id)
            sub = await PgSubscriptionRepository(self._db)._get(conn, item.scope_id, item.subscription_id)
            if not active(sub, now) or item.valid_until <= now or item.status == "cancelled":
                return NoticeReservation(outcome="suppressed", dedup_key=item.dedup_key, reason="inactive or expired")
            if channel == "feishu" and item.status != "pending":
                return NoticeReservation(outcome="suppressed", dedup_key=item.dedup_key, reason="notice acknowledged")
            if not auto_delivery_allowed(item, sub, now):
                return NoticeReservation(outcome="suppressed", dedup_key=item.dedup_key, reason="automatic delivery disabled")
            await self._db.lock_model_calls(conn)
            if (await self._db.pauses(conn)).intersection(pause_keys(item.scope_id, item.subscription_id, actor_id=sub.owner_id)):
                return NoticeReservation(outcome="suppressed", dedup_key=item.dedup_key, reason="delivery is paused")
            if item.source_versions and not await _is_current(self._db, conn, item):
                return NoticeReservation(outcome="suppressed", dedup_key=item.dedup_key, reason="dataset version superseded")
            body = (await conn.execute(select(s.delivery_counters.c.body).where(
                s.delivery_counters.c.scope_id == item.scope_id, s.delivery_counters.c.dedup_key == item.dedup_key))).scalar_one_or_none()
            previous = NoticeRecord.model_validate(body) if body else None
            if previous and previous.valid_until > now and previous.severity >= item.score:
                return NoticeReservation(outcome="already_reserved", dedup_key=item.dedup_key)
            notice = NoticeRecord(scope_id=item.scope_id, dedup_key=item.dedup_key, task_id=item.task_id,
                                  channel=channel, severity=item.score, valid_until=item.valid_until)
            if initial_attempt is not None:
                recorded = await self._db.append_event(conn, initial_attempt)
                if recorded.id != initial_attempt.id:
                    return NoticeReservation(outcome="already_reserved", dedup_key=item.dedup_key)
            await conn.execute(insert(s.delivery_counters).values(scope_id=item.scope_id, dedup_key=item.dedup_key,
                body=_dump(notice)).on_conflict_do_update(index_elements=["scope_id", "dedup_key"], set_={"body": _dump(notice)}))
            item.notice_reserved = True
            if item.mode == "notify":
                item.mode = "digest"
            await conn.execute(update(s.inbox_items).where(s.inbox_items.c.id == item.id).values(body=_dump(item)))
            return NoticeReservation(outcome="reserved", dedup_key=item.dedup_key, notice_id=item.id, expires_at=item.valid_until)

    async def reserve_silent_digest(self, scope_id, dedup_key, item_ids):
        counters = s.delivery_counters
        async with self._db.engine.begin() as conn:
            body = (await conn.execute(
                insert(counters).values(scope_id=scope_id, dedup_key=dedup_key, body={"item_ids": item_ids})
                .on_conflict_do_nothing().returning(counters.c.body)
            )).scalar_one_or_none()
            if body is None:
                # The conflicting insert has committed, so the next statement reads its batch.
                body = (await conn.execute(select(counters.c.body).where(
                    counters.c.scope_id == scope_id, counters.c.dedup_key == dedup_key
                ))).scalar_one()
            return body["item_ids"]

    async def failure_status(self, scope_id, item_id):
        counters = s.delivery_counters
        async with self._db.read() as conn:
            status = (await conn.execute(select(counters.c.body["status"].astext).where(
                counters.c.scope_id == scope_id, counters.c.dedup_key == f"failure-ack:{item_id}",
            ))).scalar_one_or_none()
        return status or "pending"

    async def ack_failure(self, scope_id, item_id, status, label, label_source, now, read_failure, **edit):
        async with self._db.engine.begin() as conn:
            await lock_scope(conn, scope_id)
            reader = self._db.inbox_connection.set(conn)
            try:
                row = await read_failure(now)
            finally:
                self._db.inbox_connection.reset(reader)
            advance, label = ack_transition(row["status"], status, label, label_source)
            subscriptions = PgSubscriptionRepository(self._db)
            record = await subscriptions._update_feedback(
                conn, scope_id, row["subscription_id"], row["task_id"], label, label_source, now, **edit,
            )
            if advance:
                row["status"] = status
                counters = s.delivery_counters
                body = {"status": status}
                await conn.execute(insert(counters).values(scope_id=scope_id, dedup_key=f"failure-ack:{item_id}", body=body)
                    .on_conflict_do_update(index_elements=["scope_id", "dedup_key"], set_={"body": body}))
                await self._db.append_event(conn, inbox_mutation(scope_id, item_id, now, "ack"))
            return row | record.feedback()

    async def ack(self, scope_id, item_id, status, label, label_source, now, *, authorize=None, **edit):
        async with self._db.engine.begin() as conn:
            await lock_scope(conn, scope_id)
            item = await self._get(conn, scope_id, item_id)
            advance, label = ack_transition(item.status, status, label, label_source)
            subscriptions = PgSubscriptionRepository(self._db)
            if authorize is not None:
                sub = await subscriptions._get(conn, scope_id, item.subscription_id)
                if not authorize(sub, item, now):
                    raise NotFound("background result is unavailable")
            record = await subscriptions._update_feedback(
                conn, scope_id, item.subscription_id, item.task_id, label, label_source, now, **edit,
            )
            if advance:
                item.status = status
                await conn.execute(update(s.inbox_items).where(s.inbox_items.c.id == item.id).values(status=status, body=_dump(item)))
                notice = NoticeRecord(scope_id=scope_id, dedup_key=item.dedup_key, task_id=item.task_id,
                                      channel="inbox", severity=item.score, valid_until=item.valid_until)
                await conn.execute(insert(s.delivery_counters).values(scope_id=scope_id, dedup_key=item.dedup_key,
                    body=_dump(notice)).on_conflict_do_update(index_elements=["scope_id", "dedup_key"], set_={"body": _dump(notice)}))
                if item.mode != "silent":
                    await self._db.append_event(conn, inbox_mutation(scope_id, item.id, now, "ack"))
            return acknowledged_item(item, record)


async def publish(db, conn, item, now):
    sub = await PgSubscriptionRepository(db)._get(conn, item.scope_id, item.subscription_id)
    if not active(sub, now):
        return
    if item.source_versions and not await _is_current(db, conn, item):
        item.mode, item.suppressed_by = "silent", "superseded"
    body = (await conn.execute(select(s.delivery_counters.c.body).where(s.delivery_counters.c.scope_id == item.scope_id,
            s.delivery_counters.c.dedup_key == item.dedup_key))).scalar_one_or_none()
    previous = NoticeRecord.model_validate(body) if body else None
    item = suppress_duplicate(item, previous, now)
    await conn.execute(s.inbox_items.insert().values(id=item.id, scope_id=item.scope_id,
        subscription_id=item.subscription_id, task_id=item.task_id, status=item.status, body=_dump(item)))
    await db.append_event(conn, Event(scope_id=item.scope_id, task_id=item.task_id, type=EventType.BACKGROUND_RESULT_READY,
        subject_ref=item.subject_ref, payload={"inbox_id": item.id, "result_ref": item.result_ref,
        "mode": item.mode, "score": item.score, "policy_version": "proactive-delivery@1",
        "valid_until": item.valid_until.isoformat()}, occurred_at=now, received_at=now))
    if item.mode != "silent":
        await db.append_event(conn, inbox_mutation(item.scope_id, item.id, now, "publish"))


async def _is_current(db, conn, item):
    current = await PgSubscriptionRepository(db)._covered_versions(conn, item.scope_id, list(item.source_versions))
    return versions_are_current(item, current) and watch_covered(current)
