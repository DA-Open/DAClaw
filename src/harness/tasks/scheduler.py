"""UTC cron triggers, durable deferred events and the shared recovery tick."""
import asyncio
import json
import logging
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import NamedTemporaryFile

from ..contracts import Event, EventType, NotFound, utcnow
from ..personal.analysis_types import BaselineBody
from ..personal.calendar_source import MockCalendarSource
from ..tools.connectors.data import file_digest
from .proactive_controller import active, resources_allowed
from .recovery import Recovery

log = logging.getLogger(__name__)
HEARTBEAT_FILE = ".scheduler-heartbeat.json"


def next_scheduled_check(sub, now):
    from croniter import croniter

    effective = sub.schedule_effective_at or sub.created_at
    after = max(now, effective - timedelta(microseconds=1))
    return croniter(sub.schedule, after).get_next(type(now))


class Scheduler:
    def __init__(self, repos, controller, recovery: Recovery, calendar: MockCalendarSource, *,
                 habits=None, clock=utcnow, heartbeat_root: Path | None = None,
                 system_clock: Callable[[], datetime] | None = None,
                 dispatch_pending: Callable[[], Awaitable[None]] | None = None):
        self.repos, self.controller, self.recovery, self.clock = repos, controller, recovery, clock
        self.system_clock = system_clock or clock
        self.calendar = calendar
        self.habits = habits
        self.heartbeat_root = heartbeat_root
        self.dispatch_pending = dispatch_pending

    async def tick(self):
        now = self.clock()
        recovered = await self.recovery.tick(self.system_clock())
        for sub in await self.repos.subscriptions.list_all():
            if not sub.schedule or not active(sub, now):
                continue
            from croniter import croniter
            due = croniter(sub.schedule, now + timedelta(microseconds=1)).get_prev(type(now))
            if due < (sub.schedule_effective_at or sub.created_at):
                continue
            if sub.capability_ref == "personal_watch@1":
                await self._personal_window(sub, due, now)
                continue
            if sub.capability_ref == "analysis_watch@1":
                await self._analysis_digest(sub, due, now)
                continue
            source = await self.repos.subscriptions.latest_event(sub.scope_id, sub.subject_ref)
            if source is None:
                continue
            await self.controller.on_event(Event(scope_id=sub.scope_id, type=EventType.EXTERNAL,
                source="scheduler", source_event_id=f"{sub.id}:{due.isoformat()}", subject_ref=sub.subject_ref,
                payload={**source.payload, "kind": "schedule", "subscription_id": sub.id}, occurred_at=due, received_at=now))
        for event in await self.repos.subscriptions.pending_events():
            await self.controller.on_event(event)
        if self.habits is not None:
            await self.habits.maybe_run(now)
        if self.dispatch_pending is not None:
            await self.dispatch_pending()
        return recovered

    async def _analysis_digest(self, sub, due, now):
        """Check registered versions or unmanaged files once per due time."""
        if not resources_allowed(sub, self.controller.policy):
            log.warning("Analysis subscription %s skipped: resources not allowed", sub.id)
            return
        # One durable marker per (subscription, due): a 09:00 digest runs once at
        # 09:00, not again on every tick or right after an off-schedule edit.
        # It stays unprocessed until the scan finishes, so an interrupted scan retries.
        marker = await self.repos.events.append(Event(
            scope_id=sub.scope_id, type=EventType.EXTERNAL, source="scheduler-digest",
            source_event_id=f"{sub.id}:{due.isoformat()}", payload={"subscription_id": sub.id},
            occurred_at=due, received_at=now))
        if marker.processed_at is not None:
            return
        seen = await self._last_seen(sub)
        if not seen:
            return
        versions = await self.repos.subscriptions.current_versions(sub.scope_id, sub.resources)
        if versions:
            await self._registered_digest(sub, due, now, versions, seen)
            await self.repos.subscriptions.mark_processed(sub.scope_id, marker.id, now)
            return
        for path in sub.resources:
            file = Path(path).expanduser()
            sha256 = file_digest(file) if file.is_file() else None
            if sha256 is None or sha256 == seen.get(path):
                continue
            # source="scheduler" plus subscription_id routes this to one subscription
            # instead of broadcasting to every other watcher of the same file.
            # Every changed file gets its event: stopping at the first one would
            # hide a later file whenever the first is reverted to a known version.
            await self.controller.on_event(Event(
                scope_id=sub.scope_id, type=EventType.EXTERNAL, source="scheduler",
                source_event_id=f"{sub.id}:{due.isoformat()}:{path}", subject_ref=sub.subject_ref,
                payload={"kind": "source_changed", "path": path, "sha256": sha256,
                         "size_bytes": file.stat().st_size, "subscription_id": sub.id},
                occurred_at=due, received_at=now))
        await self.repos.subscriptions.mark_processed(sub.scope_id, marker.id, now)

    async def _registered_digest(self, sub, due, now, versions, seen):
        if any(version.received_at > due for version in versions.values()):
            return
        latest = max(
            (version for path, version in versions.items()
             if not version.payload["initial"] and version.payload["sha256"] != seen.get(path)),
            key=lambda version: version.seq, default=None,
        )
        if latest is None:
            return
        # One event per subscription and revision, even if a scan or admission is retried.
        await self.controller.on_event(Event(
            scope_id=sub.scope_id, type=EventType.EXTERNAL, source="scheduler",
            source_event_id=f"{sub.id}:version:{latest.id}", subject_ref=sub.subject_ref,
            payload={**latest.payload, "subscription_id": sub.id, "source_revision": latest.seq},
            occurred_at=due, received_at=now))

    async def _last_seen(self, sub) -> dict[str, str]:
        """The sha256 recorded per file: the baseline plus every admitted change."""
        seen: dict[str, str] = {}
        try:
            _, text = await self.controller.memories.read(sub.scope_id, "harness",
                (sub.baseline_ref or "").removeprefix("memory:").partition("@")[0])
            seen = {s.path: s.sha256 for s in BaselineBody.model_validate_json(text).sources}
        except (ValueError, NotFound):
            pass
        for record in await self.repos.subscriptions.decisions(sub.scope_id, sub.id):
            snapshot = record.input_snapshot
            if record.decision == "admit" and snapshot.get("source_versions"):
                seen.update({path: version["sha256"] for path, version in snapshot["source_versions"].items()})
            elif record.decision == "admit" and snapshot.get("path") and snapshot.get("new_sha256"):
                seen[snapshot["path"]] = snapshot["new_sha256"]
            # A version already judged unchanged (for example a file put back to
            # its baseline) must not be re-examined ahead of the files after it.
            elif (record.decision == "skip" and record.reason == "unchanged_source"
                  and snapshot.get("path") and snapshot.get("new_sha256")):
                seen[snapshot["path"]] = snapshot["new_sha256"]
        return seen

    async def _personal_window(self, sub, due, now):
        records = await self.repos.subscriptions.decisions(sub.scope_id, sub.id)
        since = max((datetime.fromisoformat(r.input_snapshot["until"]) for r in records
                     if r.input_snapshot.get("kind") == "personal_window"), default=sub.created_at)
        if since >= due:
            return
        if resources_allowed(sub, self.controller.policy):
            try:
                changes = self.calendar.changes(sub.subject_ref, since, due)
            except ValueError as exc:
                log.warning("Calendar subscription %s skipped: %s", sub.id, exc)
                return
            for change in changes:
                appended = await self.repos.events.append(Event(
                    scope_id=sub.scope_id, type=EventType.EXTERNAL, source="mock_calendar",
                    source_event_id=f"{change.item_id}@{change.version}", subject_ref=sub.subject_ref,
                    payload=change.model_dump(mode="json"), occurred_at=change.occurred_at, received_at=now))
                await self.repos.subscriptions.mark_processed(sub.scope_id, appended.id, now)
        await self.controller.on_event(Event(
            scope_id=sub.scope_id, type=EventType.EXTERNAL, source="scheduler",
            source_event_id=f"{sub.id}:{due.isoformat()}", subject_ref=sub.subject_ref,
            payload={"kind": "personal_window", "subscription_id": sub.id,
                     "since": since.isoformat(), "until": due.isoformat()}, occurred_at=due, received_at=now))

    async def run_forever(self, *, stop, interval=5):
        while not stop.is_set():
            try:
                await self.tick()
            except Exception as exc:
                self._heartbeat(error=type(exc).__name__)
                log.exception("Scheduler tick failed")
            else:
                self._heartbeat()
            try:
                await asyncio.wait_for(stop.wait(), interval)
            except asyncio.TimeoutError:
                continue

    def _heartbeat(self, *, error=None):
        if self.heartbeat_root is None:
            return
        self.heartbeat_root.mkdir(parents=True, exist_ok=True)
        with NamedTemporaryFile(dir=self.heartbeat_root, mode="w", encoding="utf-8", delete=False) as file:
            path = Path(file.name)
            try:
                json.dump({"at": self.system_clock().isoformat(), "error": error}, file)
                file.close()
                path.replace(self.heartbeat_root / HEARTBEAT_FILE)
            finally:
                file.close()
                path.unlink(missing_ok=True)
