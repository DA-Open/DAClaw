"""Subscription transactions over the existing in-memory store."""
from datetime import timedelta

from ..contracts import (
    AgentRole, Event, EventType, NotFound, SubscriptionStatus, TaskStatus, Usage,
)
from ..delivery.rules import change_feedback
from ..tasks.proactive_controller import active
from .memory import _copy, _replace
from .runtime_controls import pause_keys
from ..personal.data_cards import card_binding
from ..personal.analysis_types import VERSION_SOURCE
from ..personal.transform_types import (
    FAILURE_SOURCE, PREPARE_SOURCE, RERUN_CAPABILITY, dependency_paths, with_registered_chain,
)


def update_feedback(store, subscription_id, task_id, label, label_source, now, **edit):
    for key, record in store.subscription_events.items():
        if record.subscription_id == subscription_id and record.task_id == task_id:
            updated = change_feedback(record, label, label_source, now, **edit)
            if updated is not record:
                store.subscription_events[key] = updated
            return updated
    return change_feedback(None, label, label_source, now, **edit)


def current_versions(store, scope_id, paths):
    return {e.subject_ref: _copy(e) for e in store.events if e.scope_id == scope_id
            and e.source == VERSION_SOURCE and (paths is None or e.subject_ref in paths)}

def covered_versions(store, scope_id, paths):
    versions = current_versions(store, scope_id, paths)
    while True:
        versions = {path: with_registered_chain(event, store.subscriptions) for path, event in versions.items()}
        needed = dependency_paths(versions) - versions.keys()
        if not needed:
            return versions
        found = current_versions(store, scope_id, needed)
        if not found:
            return versions
        versions.update(found)


# Bookkeeping rows in the events table. They are never business events, so the
# scheduler must not replay them, and their own retry is driven by the scheduler.
INTERNAL_SOURCES = frozenset({"scheduler-digest", FAILURE_SOURCE, PREPARE_SOURCE})


class InMemorySubscriptionRepository:
    def __init__(self, store):
        self._s = store
        store.subscriptions = {}
        store.subscription_events = {}

    async def create(self, subscription):
        async with self._s.lock:
            from .dialogue_sessions import memory_check_baseline_live

            memory_check_baseline_live(self._s, subscription)
            if subscription.id in self._s.subscriptions:
                raise ValueError("subscription ID already exists")
            self._s.subscriptions[subscription.id] = _copy(subscription)
            return _copy(subscription)

    async def register_transform_chain(self, subscription):
        async with self._s.lock:
            from .dialogue_sessions import memory_check_baseline_live

            memory_check_baseline_live(self._s, subscription)
            existing = self._s.subscriptions.get(subscription.id)
            if existing is None:
                event = self._current_versions(subscription.scope_id, {subscription.subject_ref}).get(subscription.subject_ref)
                if not event or event.payload.get("lineage", {}).get("run_key") != subscription.watch["initial_run_key"]:
                    raise ValueError("only the current transformation can be registered")
                self._s.subscriptions[subscription.id] = _copy(subscription)
            return _copy(existing or subscription)

    def _get(self, scope_id, subscription_id):
        sub = self._s.subscriptions.get(subscription_id)
        if sub is None or sub.scope_id != scope_id:
            raise NotFound("subscription not found")
        return sub

    async def get(self, scope_id, subscription_id):
        async with self._s.read():
            return _copy(self._get(scope_id, subscription_id))

    async def preferences(self, scope_id, subscription_id, changes, now, *, expected_version=None, confirmation_id=None):
        from .runtime_controls import PREFERENCE_CONFIRMATION_SOURCE, preference_confirmation

        async with self._s.lock:
            sub = self._get(scope_id, subscription_id)
            if confirmation_id:
                existing = self._s.event_keys.get((scope_id, PREFERENCE_CONFIRMATION_SOURCE, confirmation_id))
                if existing and existing.subject_ref == subscription_id:
                    return type(sub).model_validate(existing.payload["subscription"])
            updated = sub.revised(changes, now, expected_version=expected_version)
            if confirmation_id:
                self._s.append_event(preference_confirmation(updated, confirmation_id, now))
            self._s.subscriptions[sub.id] = updated
            return _copy(updated)

    async def list_for_scope(self, scope_id, *, status=None):
        async with self._s.read():
            return [_copy(s) for s in self._s.subscriptions.values()
                    if s.scope_id == scope_id and (status is None or s.status == status)]

    async def list_all(self):
        async with self._s.lock:
            return [_copy(s) for s in self._s.subscriptions.values()]

    async def decisions(self, scope_id, subscription_id, *, limit=None):
        async with self._s.lock:
            self._get(scope_id, subscription_id)
            found = [r for r in self._s.subscription_events.values() if r.subscription_id == subscription_id]
            order = {event.id: index for index, event in enumerate(self._s.events)}
            ordered = sorted(found, key=lambda r: (r.decided_at, order.get(r.event_id, 0)))
            return [_copy(r) for r in (ordered if limit is None else ordered[-limit:])]

    async def label_decision(self, scope_id, subscription_id, task_id, label, now, **edit):
        async with self._s.lock:
            if not active(self._get(scope_id, subscription_id), now):
                raise NotFound("background result is unavailable")
            return _copy(update_feedback(self._s, subscription_id, task_id, label, "explicit", now, **edit))

    async def transform_failure(self, scope_id, logical, run_key):
        async with self._s.read():
            event = next((row for row in reversed(self._s.events) if row.scope_id == scope_id
                          and row.source == FAILURE_SOURCE and (logical is None or row.subject_ref == logical)
                          and row.payload["run_key"] == run_key), None)
            return _copy(event) if event else None

    async def event(self, scope_id, event_id):
        async with self._s.read():
            for event in self._s.events:
                if event.id == event_id and event.scope_id == scope_id:
                    return _copy(event)
            raise NotFound("event not found")

    async def latest_event(self, scope_id, subject_ref):
        async with self._s.read():
            return next((_copy(e) for e in reversed(self._s.events)
                         if e.scope_id == scope_id and e.subject_ref == subject_ref
                         and e.type == EventType.EXTERNAL and e.source != "scheduler"), None)

    async def changes(self, scope_id, subject_ref, since, until, *, source):
        async with self._s.read():
            events = [e for e in self._s.events if e.scope_id == scope_id and e.subject_ref == subject_ref
                      and e.type == EventType.EXTERNAL and e.source == source and since < e.occurred_at <= until]
            return [_copy(e) for e in sorted(events, key=lambda e: (e.occurred_at, e.seq))]

    def _current_versions(self, scope_id, paths):
        return current_versions(self._s, scope_id, paths)

    async def current_versions(self, scope_id, paths):
        async with self._s.read():
            return self._current_versions(scope_id, None if paths is None else set(paths))

    async def version_subject(self, scope_id, version_path):
        event = await self.version_registration(scope_id, version_path)
        return event.subject_ref if event else None

    async def version_registration(self, scope_id, version_path):
        async with self._s.read():
            event = next((row for row in reversed(self._s.events) if row.scope_id == scope_id
                          and row.source == VERSION_SOURCE and row.payload["version_path"] == version_path), None)
            return _copy(event) if event else None

    async def register_version(self, event):
        async with self._s.lock:
            previous = self._current_versions(event.scope_id, {event.subject_ref}).get(event.subject_ref)
            if previous is not None:
                if event.payload["initial"]:
                    return previous
                if previous.payload.get("lineage"):
                    raise ValueError("derived datasets can only be published by a verified transformation")
            return _copy(self._s.append_event(event))

    def _covered_versions(self, scope_id, paths):
        return covered_versions(self._s, scope_id, paths)

    async def pending_events(self):
        async with self._s.lock:
            deferred = {r.event_id for r in self._s.subscription_events.values() if r.decision == "defer"}
            return [_copy(e) for e in self._s.events if e.type == EventType.EXTERNAL
                    and e.source not in INTERNAL_SOURCES
                    and (e.processed_at is None or e.id in deferred)]

    async def mark_processed(self, scope_id, event_id, now):
        async with self._s.lock:
            for i, event in enumerate(self._s.events):
                if event.id == event_id and event.scope_id == scope_id:
                    updated = _replace(event, processed_at=now)
                    self._s.events[i] = updated
                    # ``append`` answers a repeated source_event_id from event_keys,
                    # so both indexes must see the update.
                    if event.source_event_id is not None:
                        self._s.event_keys[(event.scope_id, event.source, event.source_event_id)] = updated
                    return
            raise NotFound("event not found")

    async def admit(self, event, subscription_id, evaluate, now, *, with_runtime_state=False):
        async with self._s.lock:
            sub = self._get(event.scope_id, subscription_id)
            key = (subscription_id, event.id)
            prior = self._s.subscription_events.get(key)
            if prior is not None and (prior.decision != "defer" or prior.task_id is not None):
                return _copy(prior)
            tasks = [t for t in self._s.tasks.values() if t.scope_id == event.scope_id]
            records = [r for r in self._s.subscription_events.values() if r.subscription_id == sub.id]
            own = {t.id for t in tasks if t.subscription_id == sub.id}
            usage = Usage()
            for r in self._s.reservations.values():
                if r.task_id in own and r.settled is not None and r.settled_at.date() == now.date():
                    usage += r.settled
            args = (_copy(sub), [_copy(t) for t in tasks], [_copy(r) for r in records], usage)
            if with_runtime_state:
                versions = self._covered_versions(event.scope_id, set(sub.resources)) if sub.capability_ref in {
                    "analysis_watch@1", RERUN_CAPABILITY,
                } or card_binding(sub) else {}
                paused = bool(self._s.pauses().intersection(pause_keys(sub.scope_id, sub.id, actor_id=sub.owner_id)))
                args += (versions, paused)
            record, task = evaluate(*args)
            from ..tasks.proactive_controller import retain_evaluations
            record = retain_evaluations(record, prior)
            if task is not None:
                self._s.tasks[task.id] = _copy(task)
                self._s.task_keys[(task.scope_id, task.request_key)] = task.id
                self._s.append_event(Event(scope_id=task.scope_id, task_id=task.id,
                    type=EventType.TASK_CREATED, payload={"agent_role": str(task.agent_role),
                    "run_lane": str(task.run_lane), "status": str(task.status)},
                    occurred_at=task.updated_at, received_at=task.updated_at))
            self._s.subscription_events[key] = _copy(record)
            return _copy(record)

    async def results(self, scope_id):
        async with self._s.lock:
            return [_copy(t) for t in self._s.tasks.values() if t.scope_id == scope_id
                    and t.agent_role == AgentRole.PROACTIVE and t.status == TaskStatus.SUCCEEDED]
