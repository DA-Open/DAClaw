"""UTC cron triggers, durable deferred events and the shared recovery tick."""
import asyncio
import json
import logging
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import NamedTemporaryFile

from ..contracts import AdmissionDecision, Event, EventType, NotFound, utcnow
from ..personal.analysis_admission import POLICY_VERSION
from ..personal.analysis_types import BaselineBody
from ..personal.calendar_source import MockCalendarSource
from ..storage.runtime_controls import pause_keys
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
                 habits=None, data_workflows=None, web_watches=None, scheduled_tasks=None, research_archive=None,
                 feishu_inbound=None, research_evaluations=None,
                 clock=utcnow, heartbeat_root: Path | None = None,
                 system_clock: Callable[[], datetime] | None = None,
                 dispatch_pending: Callable[[], Awaitable[None]] | None = None,
                 dispatch_configuration: Callable[[], dict] | None = None):
        self.repos, self.controller, self.recovery, self.clock = repos, controller, recovery, clock
        self.system_clock = system_clock or clock
        self.calendar = calendar
        self.habits = habits
        self.data_workflows = data_workflows
        self.web_watches = web_watches
        self.scheduled_tasks = scheduled_tasks
        self.research_archive = research_archive
        self.research_evaluations = research_evaluations
        self.feishu_inbound = feishu_inbound
        self.heartbeat_root = heartbeat_root
        self.dispatch_pending = dispatch_pending
        self.dispatch_configuration = dispatch_configuration

    async def tick(self):
        recovered = await self._core_tick()
        if self.web_watches is not None:
            await self.web_watches.tick()
        if self.scheduled_tasks is not None:
            await self.scheduled_tasks.tick()
        if self.research_archive is not None:
            await self.research_archive.tick()
        if self.research_evaluations is not None:
            await self.research_evaluations.tick()
        if self.feishu_inbound is not None:
            await self.feishu_inbound.tick()
        return recovered

    async def _core_tick(self):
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
        if self.data_workflows is not None:
            await self.data_workflows.advance_ready()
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
        upstream = await self.controller.transform_status(sub.scope_id, sub.resources)
        if upstream:
            def skip_upstream(current, tasks, records, usage, versions, paused):
                if not active(current, now):
                    reason = "subscription_inactive"
                elif upstream["reason"] == "forbidden" or not resources_allowed(current, self.controller.policy):
                    reason = "resource_permission_revoked"
                else:
                    reason = "paused" if paused else upstream["reason"]
                return AdmissionDecision(
                    subscription_id=current.id, event_id=marker.id, decision="skip",
                    reason=reason, policy_version=POLICY_VERSION, decided_at=now,
                ), None

            await self.repos.subscriptions.admit(marker, sub.id, skip_upstream, now, with_runtime_state=True)
            await self.repos.subscriptions.mark_processed(sub.scope_id, marker.id, now)
            return
        seen = await self._last_seen(sub)
        if not seen:
            return
        versions = await self.repos.subscriptions.current_versions(sub.scope_id, sub.resources)
        if versions:
            check = self._registered_check(sub, due, now, versions, seen)
            if check:
                await self.controller.on_event(check)
        else:
            for check in self._file_checks(sub, due, now, seen):
                await self.controller.on_event(check)
        await self.repos.subscriptions.mark_processed(sub.scope_id, marker.id, now)

    async def check_analysis(self, sub):
        """Immediately check one Watch subscription via the ordinary admission rules."""
        now = self.clock()
        if not active(sub, now):
            return {"decision": "skip", "reason": "subscription_inactive", "tasks": []}
        if not resources_allowed(sub, self.controller.policy):
            raise PermissionError("subscription resources are unavailable")
        if (await self.repos.events.pauses()).intersection(pause_keys(sub.scope_id, sub.id, actor_id=sub.owner_id)):
            return {"decision": "defer", "reason": "paused", "tasks": []}
        upstream = await self.controller.transform_status(sub.scope_id, sub.resources)
        if upstream:
            if upstream["reason"] == "forbidden":
                raise PermissionError("upstream transform resources are unavailable")
            return {"decision": "skip", "reason": upstream["reason"], "upstream_transform": upstream, "tasks": []}
        seen = await self._last_seen(sub)
        if not seen:
            return {"decision": "skip", "reason": "baseline_ended", "tasks": []}
        versions = await self.repos.subscriptions.current_versions(sub.scope_id, sub.resources)
        if versions:
            candidate = self._registered_check(sub, now, now, versions, seen)
            if candidate is not None and not sub.schedule:
                # Upload-triggered Watches reuse the original registration event.
                candidate = versions[candidate.payload["path"]]
        else:
            candidate = next(self._file_checks(sub, now, now, seen), None)
        if candidate is None:
            return {"decision": "skip", "reason": "unchanged_source", "tasks": []}
        event = await self.repos.events.append(candidate)
        tasks = await self.controller.on_event(event, subscription_id=sub.id)
        records = await self.repos.subscriptions.decisions(sub.scope_id, sub.id)
        decision = next((row for row in records if row.event_id == event.id), None)
        if decision is None:
            return {"decision": "skip", "reason": "subscription_no_longer_matches", "tasks": []}
        return {"decision": decision.decision, "reason": decision.reason, "tasks": tasks}

    def _file_checks(self, sub, due, now, seen):
        for path in sub.resources:
            file = Path(path).expanduser()
            sha256 = file_digest(file) if file.is_file() else None
            if sha256 is None or sha256 == seen.get(path):
                continue
            # source="scheduler" plus subscription_id routes this to one subscription
            # instead of broadcasting to every other watcher of the same file.
            # Every changed file gets its event: stopping at the first one would
            # hide a later file whenever the first is reverted to a known version.
            yield Event(
                scope_id=sub.scope_id, type=EventType.EXTERNAL, source="scheduler",
                source_event_id=f"{sub.id}:{due.isoformat()}:{path}", subject_ref=sub.subject_ref,
                payload={"kind": "source_changed", "path": path, "sha256": sha256,
                         "size_bytes": file.stat().st_size, "subscription_id": sub.id},
                occurred_at=due, received_at=now)

    def _registered_check(self, sub, due, now, versions, seen):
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
        return Event(
            scope_id=sub.scope_id, type=EventType.EXTERNAL, source="scheduler",
            source_event_id=f"{sub.id}:version:{latest.id}", subject_ref=sub.subject_ref,
            payload={**latest.payload, "subscription_id": sub.id, "source_revision": latest.seq},
            occurred_at=due, received_at=now)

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
        evaluation_loop = None
        try:
            async with asyncio.TaskGroup() as group:
                if self.web_watches is not None:
                    group.create_task(self._loop(self.web_watches.tick, stop, interval, heartbeat=False))
                if self.scheduled_tasks is not None:
                    group.create_task(self._loop(self.scheduled_tasks.tick, stop, interval, heartbeat=False))
                if self.research_archive is not None:
                    group.create_task(self._loop(self.research_archive.tick, stop, interval, heartbeat=False))
                if self.research_evaluations is not None:
                    evaluation_loop = group.create_task(
                        self._loop(self.research_evaluations.tick, stop, interval, heartbeat=False))
                if self.feishu_inbound is not None:
                    group.create_task(self._loop(self.feishu_inbound.tick, stop, interval, heartbeat=False))
                await self._loop(self._core_tick, stop, interval, heartbeat=True)
                if evaluation_loop is not None:
                    evaluation_loop.cancel()
        finally:
            if self.feishu_inbound is not None:
                await self.feishu_inbound.close()

    async def _loop(self, tick, stop, interval, *, heartbeat):
        while not stop.is_set():
            try:
                await tick()
            except Exception as exc:
                if heartbeat:
                    self._heartbeat(error=type(exc).__name__)
                log.exception("Scheduler tick failed")
            else:
                if heartbeat:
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
                status = {"at": self.system_clock().isoformat(), "error": error}
                if self.dispatch_configuration is not None:
                    status["feishu"] = self.dispatch_configuration()
                json.dump(status, file)
                file.close()
                path.replace(self.heartbeat_root / HEARTBEAT_FILE)
            finally:
                file.close()
                path.unlink(missing_ok=True)
