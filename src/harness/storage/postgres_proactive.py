"""PostgreSQL subscription transactions; no tools or model calls under locks."""
from sqlalchemy import DateTime, cast, select, update, func
from sqlalchemy.dialects.postgresql import insert

from ..contracts import (
    AdmissionDecision, Event, EventType, Limits, NotFound, Subscription,
    SubscriptionStatus, TaskStatus, Usage,
)
from ..delivery.rules import change_feedback
from ..personal.data_cards import card_binding
from ..personal.analysis_types import VERSION_SOURCE
from ..personal.transform_types import FAILURE_SOURCE, RERUN_CAPABILITY, dependency_paths, with_registered_chain
from ..tasks.proactive_controller import active
from . import schema as s
from .memory_proactive import INTERNAL_SOURCES
from .postgres import _dump, _event, _latest_event_seqs, _task, _task_row
from .runtime_controls import pause_keys


def _subscription(body):
    """Read subscriptions persisted by the earlier data-card draft."""
    values = dict(body)
    old_limits = values.pop("daily_limits", None)
    if old_limits is not None and "daily_budget" not in values:
        limits = Limits.model_validate(old_limits)
        values["daily_budget"] = Usage(
            model_calls=limits.max_model_calls,
            tool_calls=limits.max_tool_calls,
            input_tokens=limits.max_total_tokens,
        )
    old_ttl = values.pop("result_ttl_sec", None)
    if old_ttl is not None:
        values.setdefault("result_ttl_seconds", old_ttl)
    return Subscription.model_validate(values)


async def lock_scope(conn, scope_id):
    # A scope lock serializes admission, completion and revocation across processes.
    await conn.execute(select(func.pg_advisory_xact_lock(func.hashtextextended(scope_id, 0))))


class PgSubscriptionRepository:
    def __init__(self, db):
        self._db = db

    async def create(self, subscription):
        async with self._db.engine.begin() as conn:
            if subscription.baseline_ref and self._db.with_dialogue:
                from .dialogue_sessions import pg_check_baseline_live

                await lock_scope(conn, subscription.scope_id)
                await pg_check_baseline_live(conn, subscription)
            await conn.execute(s.subscriptions.insert().values(id=subscription.id, scope_id=subscription.scope_id,
                               status=subscription.status.value, body=_dump(subscription)))
        return subscription.model_copy(deep=True)

    async def register_transform_chain(self, subscription):
        async with self._db.engine.begin() as conn:
            from .dialogue_sessions import pg_check_baseline_live

            await lock_scope(conn, subscription.scope_id)
            if self._db.with_dialogue:
                await pg_check_baseline_live(conn, subscription)
            try:
                return await self._get(conn, subscription.scope_id, subscription.id)
            except NotFound:
                pass
            versions = await self._current_versions(conn, subscription.scope_id, [subscription.subject_ref])
            event = versions.get(subscription.subject_ref)
            if not event or event.payload.get("lineage", {}).get("run_key") != subscription.watch["initial_run_key"]:
                raise ValueError("only the current transformation can be registered")
            await conn.execute(insert(s.subscriptions).values(
                id=subscription.id, scope_id=subscription.scope_id, status=subscription.status.value,
                body=_dump(subscription),
            ).on_conflict_do_nothing(index_elements=[s.subscriptions.c.id]))
            return await self._get(conn, subscription.scope_id, subscription.id)

    async def _get(self, conn, scope_id, subscription_id):
        body = (await conn.execute(select(s.subscriptions.c.body).where(
            s.subscriptions.c.id == subscription_id, s.subscriptions.c.scope_id == scope_id))).scalar_one_or_none()
        if body is None:
            raise NotFound("subscription not found")
        return _subscription(body)

    async def get(self, scope_id, subscription_id):
        async with self._db.read() as conn:
            return await self._get(conn, scope_id, subscription_id)

    async def preferences(self, scope_id, subscription_id, changes, now, *, expected_version=None, confirmation_id=None):
        from .runtime_controls import PREFERENCE_CONFIRMATION_SOURCE, preference_confirmation

        async with self._db.engine.begin() as conn:
            await lock_scope(conn, scope_id)
            sub = await self._get(conn, scope_id, subscription_id)
            if confirmation_id:
                events = s.events.c
                existing = (await conn.execute(select(events.payload).where(
                    events.scope_id == scope_id, events.subject_ref == subscription_id,
                    events.source == PREFERENCE_CONFIRMATION_SOURCE,
                    events.source_event_id == confirmation_id))).scalar_one_or_none()
                if existing:
                    return _subscription(existing["subscription"])
            updated = sub.revised(changes, now, expected_version=expected_version)
            await conn.execute(update(s.subscriptions).where(s.subscriptions.c.id == sub.id).values(body=_dump(updated)))
            if confirmation_id:
                await self._db.append_event(conn, preference_confirmation(updated, confirmation_id, now))
            return updated

    async def list_for_scope(self, scope_id, *, status=None):
        query = select(s.subscriptions.c.body).where(s.subscriptions.c.scope_id == scope_id)
        if status is not None:
            query = query.where(s.subscriptions.c.status == str(status))
        async with self._db.read() as conn:
            return [_subscription(b) for b in (await conn.execute(query)).scalars()]

    async def list_all(self):
        async with self._db.engine.connect() as conn:
            return [_subscription(b) for b in (await conn.execute(select(s.subscriptions.c.body))).scalars()]

    async def decisions(self, scope_id, subscription_id, *, limit=None):
        async with self._db.engine.connect() as conn:
            await self._get(conn, scope_id, subscription_id)
            # Newest last: callers read the tail as "the most recent decision",
            # and without an order PostgreSQL may return rows in any sequence.
            time = cast(s.subscription_events.c.body["decided_at"].astext, DateTime(timezone=True))
            sequence = s.events.c.seq
            query = (
                select(s.subscription_events.c.body)
                .where(s.subscription_events.c.subscription_id == subscription_id)
                # Order by the timestamp itself: the text form sorts ".100000Z"
                # before "Z" because "." < "Z", so sub-second rows would come first.
                .select_from(s.subscription_events.join(s.events, s.events.c.id == s.subscription_events.c.event_id))
            )
            query = (query.order_by(time, sequence) if limit is None
                     else query.order_by(time.desc(), sequence.desc()).limit(limit))
            rows = [AdmissionDecision.model_validate(b) for b in (await conn.execute(query)).scalars()]
            return rows if limit is None else rows[::-1]

    async def _update_feedback(self, conn, scope_id, subscription_id, task_id, label, label_source, now, **edit):
        events = s.subscription_events
        target = (events.c.scope_id == scope_id, events.c.subscription_id == subscription_id, events.c.task_id == task_id)
        body = (await conn.execute(select(events.c.body).where(*target))).scalar_one_or_none()
        if body is None:
            return change_feedback(None, label, label_source, now, **edit)
        record = AdmissionDecision.model_validate(body)
        updated = change_feedback(record, label, label_source, now, **edit)
        if updated is not record:
            await conn.execute(update(events).where(*target).values(body=_dump(updated)))
        return updated

    async def label_decision(self, scope_id, subscription_id, task_id, label, now, **edit):
        async with self._db.engine.begin() as conn:
            await lock_scope(conn, scope_id)
            if not active(await self._get(conn, scope_id, subscription_id), now):
                raise NotFound("background result is unavailable")
            return await self._update_feedback(conn, scope_id, subscription_id, task_id, label, "explicit", now, **edit)

    async def transform_failure(self, scope_id, logical, run_key):
        query = select(s.events).where(s.events.c.scope_id == scope_id, s.events.c.source == FAILURE_SOURCE,
                                       s.events.c.payload["run_key"].astext == run_key)
        if logical is not None:
            query = query.where(s.events.c.subject_ref == logical)
        async with self._db.read() as conn:
            row = (await conn.execute(query.order_by(s.events.c.seq.desc()).limit(1))).mappings().first()
            return _event(row) if row else None

    async def event(self, scope_id, event_id):
        async with self._db.read() as conn:
            row = (await conn.execute(select(s.events).where(s.events.c.id == event_id,
                   s.events.c.scope_id == scope_id))).mappings().first()
            if row is None:
                raise NotFound("event not found")
            return _event(row)

    async def latest_event(self, scope_id, subject_ref):
        async with self._db.read() as conn:
            row = (await conn.execute(select(s.events).where(s.events.c.scope_id == scope_id,
                s.events.c.subject_ref == subject_ref, s.events.c.type == "external", s.events.c.source != "scheduler")
                .order_by(s.events.c.seq.desc()).limit(1))).mappings().first()
            return _event(row) if row else None

    async def changes(self, scope_id, subject_ref, since, until, *, source):
        async with self._db.read() as conn:
            rows = (await conn.execute(select(s.events).where(
                s.events.c.scope_id == scope_id, s.events.c.subject_ref == subject_ref,
                s.events.c.type == "external", s.events.c.source == source,
                s.events.c.occurred_at > since, s.events.c.occurred_at <= until,
            ).order_by(s.events.c.occurred_at, s.events.c.seq))).mappings()
            return [_event(r) for r in rows]

    async def _current_versions(self, conn, scope_id, paths):
        if paths is not None and not paths:
            return {}
        filters = [s.events.c.scope_id == scope_id, s.events.c.source == VERSION_SOURCE]
        if paths is not None:
            filters.append(s.events.c.subject_ref.in_(paths))
        latest_seqs = _latest_event_seqs(*filters)
        rows = (await conn.execute(select(s.events).where(s.events.c.seq.in_(latest_seqs))
                                    .order_by(s.events.c.subject_ref))).mappings()
        return {row["subject_ref"]: _event(row) for row in rows}

    async def current_versions(self, scope_id, paths):
        async with self._db.read() as conn:
            return await self._current_versions(conn, scope_id, paths)

    async def version_subject(self, scope_id, version_path):
        event = await self.version_registration(scope_id, version_path)
        return event.subject_ref if event else None

    async def version_registration(self, scope_id, version_path):
        async with self._db.read() as conn:
            row = (await conn.execute(select(s.events).where(
                s.events.c.scope_id == scope_id, s.events.c.source == VERSION_SOURCE,
                s.events.c.payload["version_path"].astext == version_path,
            ).order_by(s.events.c.seq.desc()).limit(1))).mappings().first()
            return _event(row) if row else None

    async def register_version(self, event):
        async with self._db.engine.begin() as conn:
            await lock_scope(conn, event.scope_id)
            previous = (await self._current_versions(conn, event.scope_id, [event.subject_ref])).get(event.subject_ref)
            if previous is not None:
                if event.payload["initial"]:
                    return previous
                if previous.payload.get("lineage"):
                    raise ValueError("derived datasets can only be published by a verified transformation")
            return await self._db.append_event(conn, event)

    async def _covered_versions(self, conn, scope_id, paths):
        versions = await self._current_versions(conn, scope_id, paths)
        if not any(event.payload.get("lineage") for event in versions.values()):
            return versions
        chains = set((await conn.execute(select(s.subscriptions.c.id).where(
            s.subscriptions.c.scope_id == scope_id,
            s.subscriptions.c.body["capability_ref"].astext == RERUN_CAPABILITY,
        ))).scalars())
        while True:
            versions = {path: with_registered_chain(event, chains) for path, event in versions.items()}
            needed = dependency_paths(versions) - versions.keys()
            if not needed:
                return versions
            found = await self._current_versions(conn, scope_id, needed)
            if not found:
                return versions
            versions.update(found)

    async def pending_events(self):
        async with self._db.engine.connect() as conn:
            deferred = select(s.subscription_events.c.event_id).where(s.subscription_events.c.decision == "defer")
            rows = (await conn.execute(select(s.events).where(s.events.c.type == "external",
                    s.events.c.source.not_in(INTERNAL_SOURCES),
                    s.events.c.processed_at.is_(None) | s.events.c.id.in_(deferred)).order_by(s.events.c.seq))).mappings()
            return [_event(r) for r in rows]

    async def mark_processed(self, scope_id, event_id, now):
        async with self._db.engine.begin() as conn:
            await conn.execute(update(s.events).where(s.events.c.id == event_id, s.events.c.scope_id == scope_id)
                               .values(processed_at=now))

    async def admit(self, event, subscription_id, evaluate, now, *, with_runtime_state=False):
        async with self._db.engine.begin() as conn:
            await lock_scope(conn, event.scope_id)
            sub = await self._get(conn, event.scope_id, subscription_id)
            bodies = (await conn.execute(select(s.subscription_events.c.body).where(
                      s.subscription_events.c.subscription_id == sub.id))).scalars().all()
            records = [AdmissionDecision.model_validate(b) for b in bodies]
            prior = next((r for r in records if r.event_id == event.id), None)
            if prior is not None and (prior.decision != "defer" or prior.task_id is not None):
                return prior
            tasks = [_task(r) for r in (await conn.execute(select(s.tasks).where(
                     s.tasks.c.scope_id == event.scope_id))).mappings()]
            own = [t.id for t in tasks if t.subscription_id == sub.id]
            usage = Usage()
            start = now.replace(hour=0, minute=0, second=0, microsecond=0)
            for body in (await conn.execute(select(s.usage_reservations.c.settled).where(
                s.usage_reservations.c.task_id.in_(own), s.usage_reservations.c.settled_at >= start,
                s.usage_reservations.c.settled.is_not(None)))).scalars():
                usage += Usage.model_validate(body)
            args = (sub, tasks, records, usage)
            if with_runtime_state:
                versions = await self._covered_versions(conn, event.scope_id, sub.resources) if sub.capability_ref in {
                    "analysis_watch@1", RERUN_CAPABILITY,
                } or card_binding(sub) else {}
                paused = bool((await self._db.pauses(conn)).intersection(pause_keys(sub.scope_id, sub.id, actor_id=sub.owner_id)))
                args += (versions, paused)
            record, task = evaluate(*args)
            from ..tasks.proactive_controller import retain_evaluations
            record = retain_evaluations(record, prior)
            if task is not None:
                await conn.execute(s.tasks.insert().values(**_task_row(task)))
                await self._db.append_event(conn, Event(scope_id=task.scope_id, task_id=task.id,
                    type=EventType.TASK_CREATED, payload={"agent_role": str(task.agent_role),
                    "run_lane": str(task.run_lane), "status": str(task.status)},
                    occurred_at=task.updated_at, received_at=task.updated_at))
            values = dict(subscription_id=sub.id, event_id=event.id, scope_id=sub.scope_id,
                          decision=record.decision, task_id=record.task_id, body=_dump(record))
            await conn.execute(insert(s.subscription_events).values(**values).on_conflict_do_update(
                               index_elements=["subscription_id", "event_id"], set_=values))
            return record

    async def results(self, scope_id):
        async with self._db.engine.connect() as conn:
            return [_task(r) for r in (await conn.execute(select(s.tasks).where(s.tasks.c.scope_id == scope_id,
                    s.tasks.c.agent_role == "proactive", s.tasks.c.status == "succeeded"))).mappings()]
