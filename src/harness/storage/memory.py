"""In-memory repositories with the same behaviour as the PostgreSQL ones
(``storage/postgres.py``).

One ``asyncio.Lock`` guards all tables, so every method is one atomic
"transaction". Good for unit tests and single-process development; state is
lost when the process ends.
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from time import monotonic
from typing import Any, TypeVar

from pydantic import BaseModel

from ..contracts import (
    InvalidTransition,
    ApprovalDecision,
    ApprovalConflict,
    Approval,
    Action,
    ActionConflict,
    ActionStatus,
    Artifact,
    Attempt,
    AttemptLease,
    ErrorCode,
    Event,
    EventType,
    HarnessError,
    IdempotencyConflict,
    NotFound,
    ReservationResult,
    ReservationStatus,
    RunLane,
    StaleLease,
    Task,
    TaskError,
    TaskOutcome,
    TaskStatus,
    SubscriptionStatus,
    Usage,
    UsageKind,
    UsageReservation,
    VerificationRequired,
    VerificationResult,
    VerificationStatus,
    WaitCondition,
    assert_transition,
    new_id,
)
from ..delivery.inbox import inbox_mutation
from .repositories import ActionRegistration, CreateResult, Repositories, new_resume_inputs, recovery_status, round_attempts
from ..personal.memory_lookup import memory_coordinates, verified_memory_refs
from ..personal.analysis_types import VERSION_SOURCE
from ..personal.transform_types import FAILURE_SOURCE, PREPARE_SOURCE, chain_identity, version_matches, watch_covered
from .memory_store import InMemoryMemoryStore, is_current

M = TypeVar("M", bound=BaseModel)

_LEASED = frozenset({TaskStatus.RUNNING, TaskStatus.CANCELLING})


def _copy(model: M) -> M:
    return model.model_copy(deep=True)


def _replace(model: M, **updates: Any) -> M:
    """Copy with updates, re-running validation (model_copy does not)."""
    data = model.model_dump()
    data.update(updates)
    return type(model).model_validate(data)


from .runtime_controls import CONTROL_SCOPE, GLOBAL, PAUSE_SOURCE, day_start, execution_pause_keys, model_exceeded, pause_event


class _Store:
    def __init__(self) -> None:
        self.lock = asyncio.Lock()
        self.inbox_reader: asyncio.Task | None = None
        self.tasks: dict[str, Task] = {}
        self.task_keys: dict[tuple[str, str], str] = {}
        self.attempts: dict[str, Attempt] = {}
        self.events: list[Event] = []
        self.event_keys: dict[tuple[str, str, str], Event] = {}
        self.actions: dict[str, Action] = {}
        self.action_keys: dict[tuple[str, str], str] = {}
        self.artifacts: dict[str, Artifact] = {}
        self.verifications: dict[str, VerificationResult] = {}
        self.reservations: dict[str, UsageReservation] = {}
        self.reservation_results: dict[str, ReservationResult] = {}
        self.model_call_ids: dict[str, list[str]] = {}
        self.approvals: dict[tuple[str, str], Approval] = {}

    @asynccontextmanager
    async def read(self):
        if self.inbox_reader is asyncio.current_task():
            yield
        else:
            async with self.lock:
                yield

    def unsettled(self, task_id: str) -> list[Action]:
        return [
            a for a in self.actions.values() if a.task_id == task_id and not a.read_only
            and a.status in (ActionStatus.PLANNED, ActionStatus.RUNNING, ActionStatus.UNKNOWN)
        ]

    # -- helpers, call with the lock held ------------------------------------

    def release_reconciliation(self, task: Task, now: datetime) -> Task:
        if task.wait_condition is not WaitCondition.RECONCILIATION or self.unsettled(task.id):
            return task
        updated = _replace(
            task, status=TaskStatus.QUEUED, wait_condition=None,
            version=task.version + 1, updated_at=now,
        )
        self.tasks[task.id] = updated
        self.status_event(updated, task.status, now)
        return updated

    def append_event(self, event: Event) -> Event:
        if event.source_event_id is not None:
            key = (event.scope_id, event.source, event.source_event_id)
            if key in self.event_keys:
                return self.event_keys[key]
        stored = _replace(event, seq=len(self.events) + 1)
        self.events.append(stored)
        if stored.source_event_id is not None:
            self.event_keys[(stored.scope_id, stored.source, stored.source_event_id)] = stored
        return stored

    def status_event(
        self,
        task: Task,
        old: TaskStatus | None,
        now: datetime,
        attempt_id: str | None = None,
        **extra: Any,
    ) -> None:
        payload: dict[str, Any] = {"from": str(old) if old else None, "to": str(task.status)}
        payload.update(extra)
        self.append_event(
            Event(
                scope_id=task.scope_id,
                task_id=task.id,
                attempt_id=attempt_id or task.current_attempt_id,
                type=EventType.TASK_STATUS_CHANGED,
                payload=payload,
                occurred_at=now,
                received_at=now,
            )
        )

    def task(self, task_id: str) -> Task:
        try:
            return self.tasks[task_id]
        except KeyError:
            raise NotFound(f"task {task_id} not found") from None

    def check_lease(self, lease: AttemptLease, now: datetime) -> tuple[Task, Attempt]:
        task = self.task(lease.task_id)
        attempt = self.attempts.get(lease.attempt_id)
        if (
            attempt is None
            or task.current_attempt_id != lease.attempt_id
            or task.lease_epoch != lease.lease_epoch
            or task.status not in _LEASED
            or attempt.ended_at is not None
            or attempt.lease_expires_at <= now
        ):
            raise StaleLease(
                f"lease {lease.attempt_id}/{lease.lease_epoch} is not current for task {lease.task_id}",
                task_id=lease.task_id,
            )
        return task, attempt

    def open_usage(self, task_id: str) -> Usage:
        total = Usage()
        for r in self.reservations.values():
            if r.task_id == task_id and r.status is ReservationStatus.RESERVED:
                total = total + r.reserved
        return total

    def reserve(
        self,
        task_id: str,
        attempt_id: str,
        call_id: str,
        kind: UsageKind,
        amount: Usage,
        now: datetime,
        *, model_limits=None,
    ) -> ReservationResult:
        task = self.task(task_id)
        if kind == UsageKind.MODEL and task.current_attempt_id != attempt_id:
            raise StaleLease("model reservation requires the current attempt", task_id=task_id)
        if call_id in self.reservation_results:
            return self.reservation_results[call_id]
        projected = task.usage + self.open_usage(task_id) + amount
        exceeded = projected.exceeded(task.limits)
        if kind == UsageKind.MODEL:
            keys = execution_pause_keys(task)
            if self.pauses().intersection(keys):
                exceeded.append("paused")
            if model_limits and any((model_limits.max_concurrent_calls, model_limits.scope_daily_tokens,
                                     model_limits.global_daily_tokens)):
                start = day_start(now)
                rows = ((self.task(r.task_id).scope_id, r.status, r.reserved, r.settled)
                        for r in self.reservations.values() if r.kind == UsageKind.MODEL
                        and (r.status == ReservationStatus.RESERVED or (r.settled is not None and r.settled_at >= start)))
                exceeded.extend(model_exceeded(rows, task.scope_id, amount, model_limits))
        if exceeded:
            result = ReservationResult(granted=False, exceeded=exceeded)
        else:
            reservation = UsageReservation(
                call_id=call_id,
                task_id=task_id,
                attempt_id=attempt_id,
                kind=kind,
                reserved=amount,
                created_at=now,
            )
            self.reservations[call_id] = reservation
            result = ReservationResult(granted=True, reservation=_copy(reservation))
        self.reservation_results[call_id] = result
        if kind == UsageKind.MODEL:
            self.model_call_ids.setdefault(task_id, []).append(call_id)
        return result

    def pauses(self):
        latest = {e.subject_ref: e.payload["paused"] for e in self.events
                  if e.scope_id == CONTROL_SCOPE and e.source == PAUSE_SOURCE}
        return {key for key, value in latest.items() if value}


class InMemoryTaskRepository:
    def __init__(self, store: _Store) -> None:
        self._s = store

    async def recoverable_baselines(self, scopes):
        async with self._s.lock:
            baselines = {(row.scope_id, row.source_ref) for row in self._s.memories.values() if row.kind == "analysis"}
            passed = {(row.task_id, row.result_ref): row.id for row in self._s.verifications.values()
                      if row.status == "passed"}
            return [(_copy(task), passed[task.id, task.result_ref]) for task in self._s.tasks.values()
                    if task.scope_id in scopes and task.agent_role == "main" and task.status == "succeeded"
                    and task.capability_ref.startswith("data_analysis@") and (task.id, task.result_ref) in passed
                    and (task.scope_id, f"task:{task.id}") not in baselines]

    async def recent_conversation(self, scope_id, conversation_id):
        async with self._s.lock:
            tasks = [t for t in self._s.tasks.values() if t.scope_id == scope_id
                     and t.conversation_id == conversation_id and t.agent_role == "main"]
            return [_copy(t) for t in sorted(tasks, key=lambda t: t.created_at, reverse=True)[:3]]

    async def create(self, task: Task) -> CreateResult:
        async with self._s.lock:
            return self._create(task)

    def _create(self, task):
        key = (task.scope_id, task.request_key)
        existing_id = self._s.task_keys.get(key)
        if existing_id is not None:
            existing = self._s.tasks[existing_id]
            if existing.request_hash != task.request_hash:
                raise IdempotencyConflict(
                    "request_key already used with different content",
                    task_id=existing.id,
                )
            return CreateResult(task=_copy(existing), created=False)
        if task.id in self._s.tasks:
            raise HarnessError(f"task id {task.id} already exists")
        stored = _copy(task)
        self._s.tasks[stored.id] = stored
        self._s.task_keys[key] = stored.id
        self._s.append_event(
            Event(
                scope_id=stored.scope_id,
                task_id=stored.id,
                type=EventType.TASK_CREATED,
                payload={
                    "agent_role": str(stored.agent_role),
                    "run_lane": str(stored.run_lane),
                    "status": str(stored.status),
                },
                occurred_at=stored.updated_at,
                received_at=stored.updated_at,
            )
        )
        return CreateResult(task=_copy(stored), created=True)

    async def recent_subscription_tasks(self, scope_id, subscription_id, *, terminal, limit):
        async with self._s.read():
            tasks = [task for task in self._s.tasks.values() if task.scope_id == scope_id
                     and task.subscription_id == subscription_id and task.status.terminal == terminal]
            return [_copy(task) for task in sorted(tasks, key=lambda task: (-task.updated_at.timestamp(), task.id))[:limit]]

    async def get(self, scope_id: str, task_id: str) -> Task:
        async with self._s.read():
            task = self._s.tasks.get(task_id)
            if task is None or task.scope_id != scope_id:
                raise NotFound(f"task {task_id} not found")
            return _copy(task)

    async def claim(
        self,
        worker_id: str,
        lanes: list[RunLane],
        lease_ttl_sec: int,
        now: datetime,
        *, background_scope_limit: int = 2, capabilities: tuple[str, ...] | None = None,
    ) -> AttemptLease | None:
        async with self._s.lock:
            pauses = self._s.pauses()
            if GLOBAL in pauses:
                return None
            candidates = [
                t
                for t in self._s.tasks.values()
                if t.status is TaskStatus.QUEUED and t.run_lane in lanes
                and (capabilities is None or t.capability_ref in capabilities)
                and not pauses.intersection(execution_pause_keys(t))
                and self._s.dialogue.ordered(t, t.conversation_id)
                and (t.agent_role != "proactive" or sum(
                    running.agent_role == "proactive" and running.scope_id == t.scope_id
                    and running.status in _LEASED for running in self._s.tasks.values()) < background_scope_limit)
            ]
            if not candidates:
                return None
            candidates.sort(key=lambda t: (-t.priority, t.created_at, t.id))
            task = candidates[0]
            assert_transition(task.status, TaskStatus.RUNNING)
            epoch = task.lease_epoch + 1
            expires = now + timedelta(seconds=lease_ttl_sec)
            deadline = task.deadline or now + timedelta(seconds=task.limits.timeout_sec)
            attempt = Attempt(
                id=new_id("att"),
                task_id=task.id,
                worker_id=worker_id,
                lease_epoch=epoch,
                lease_expires_at=expires,
                heartbeat_at=now,
                started_at=now,
                agent_profile_version=task.agent_profile_ref,
                capability_version=task.capability_ref,
            )
            self._s.attempts[attempt.id] = attempt
            updated = _replace(
                task,
                status=TaskStatus.RUNNING,
                lease_epoch=epoch,
                current_attempt_id=attempt.id,
                deadline=deadline,
                version=task.version + 1,
                updated_at=now,
            )
            self._s.tasks[task.id] = updated
            self._s.status_event(updated, TaskStatus.QUEUED, now, worker_id=worker_id)
            return AttemptLease(
                task_id=task.id,
                attempt_id=attempt.id,
                scope_id=task.scope_id,
                worker_id=worker_id,
                lease_epoch=epoch,
                lease_expires_at=expires,
                deadline=deadline,
            )

    async def heartbeat(self, lease: AttemptLease, lease_ttl_sec: int, now: datetime) -> Task:
        async with self._s.lock:
            task, attempt = self._s.check_lease(lease, now)
            self._s.attempts[attempt.id] = _replace(
                attempt,
                heartbeat_at=now,
                lease_expires_at=now + timedelta(seconds=lease_ttl_sec),
            )
            return _copy(task)

    async def checkpoint(self, lease: AttemptLease, checkpoint_ref: str, now: datetime) -> Task:
        async with self._s.lock:
            task, _ = self._s.check_lease(lease, now)
            updated = _replace(task, checkpoint_ref=checkpoint_ref, updated_at=now)
            self._s.tasks[task.id] = updated
            return _copy(updated)

    async def reclaim_expired(self, now: datetime, max_attempts: int) -> int:
        async with self._s.lock:
            attempts = {(a.task_id, a.lease_epoch): a for a in self._s.attempts.values()}
            recovered = 0
            for task in self._s.tasks.values():
                if task.status not in _LEASED:
                    continue
                attempt = attempts.get((task.id, task.lease_epoch))
                if (attempt is not None and attempt.id == task.current_attempt_id
                        and attempt.ended_at is None and attempt.lease_expires_at > now):
                    continue
                unsettled = any(
                    action.task_id == task.id and (attempt is None or action.attempt_id == attempt.id)
                    and not action.read_only
                    and action.status in (ActionStatus.PLANNED, ActionStatus.RUNNING, ActionStatus.UNKNOWN)
                    for action in self._s.actions.values()
                )
                status, error = recovery_status(task, now, max_attempts, unsettled)
                assert_transition(task.status, status)
                charged = task.usage
                for call_id, reservation in self._s.reservations.items():
                    if (reservation.task_id == task.id and reservation.kind == UsageKind.MODEL
                            and reservation.status == ReservationStatus.RESERVED):
                        charged += reservation.reserved
                        self._s.reservations[call_id] = _replace(reservation, settled=reservation.reserved,
                            status=ReservationStatus.SETTLED, settled_at=now)
                updated = _replace(
                    task, status=status, current_attempt_id=None,
                    wait_condition=WaitCondition.RECONCILIATION if status is TaskStatus.WAITING else None,
                    error=error, version=task.version + 1, updated_at=now, usage=charged,
                )
                if attempt is not None and attempt.ended_at is None:
                    self._s.attempts[attempt.id] = _replace(attempt, ended_at=now, exit_reason="lease_expired")
                self._s.tasks[task.id] = updated
                self._record_transition(updated, task.status, now, attempt_id=attempt.id if attempt else None)
                recovered += 1
            return recovered

    async def list_reconciliation_candidates(self) -> list[Task]:
        found = [
            task for task in self._s.tasks.values()
            if (task.status is TaskStatus.WAITING and task.wait_condition is WaitCondition.RECONCILIATION)
            or (task.status is TaskStatus.CANCELLED and self._s.unsettled(task.id))
        ]
        return [_copy(task) for task in sorted(found, key=lambda task: (task.scope_id, task.id))]

    async def release_reconciliation(self, scope_id: str, task_id: str, now: datetime) -> Task:
        async with self._s.lock:
            task = self._s.task(task_id)
            if task.scope_id != scope_id:
                raise NotFound(f"task {task_id} not found")
            return _copy(self._s.release_reconciliation(task, now))

    async def record_run(
        self,
        lease: AttemptLease,
        now: datetime,
        *,
        model_version: str | None = None,
        context_ref: str | None = None,
    ) -> Attempt:
        async with self._s.lock:
            _, attempt = self._s.check_lease(lease, now)
            updates = {
                k: v
                for k, v in (("model_version", model_version), ("context_ref", context_ref))
                if v is not None
            }
            updated = _replace(attempt, **updates)
            self._s.attempts[attempt.id] = updated
            return _copy(updated)

    async def get_attempt(self, scope_id: str, attempt_id: str) -> Attempt:
        async with self._s.lock:
            attempt = self._s.attempts.get(attempt_id)
            task = self._s.tasks.get(attempt.task_id) if attempt else None
            if attempt is None or task is None or task.scope_id != scope_id:
                raise NotFound(f"attempt {attempt_id} not found")
            return _copy(attempt)

    async def commit(self, lease: AttemptLease, outcome: TaskOutcome, now: datetime, *, inbox=None,
                     transform=None, watch=None) -> Task:
        fixed_publication = transform is not None and transform.project_source is not None
        started = monotonic() if fixed_publication else 0
        async with self._s.lock:
            if fixed_publication:
                now += timedelta(seconds=monotonic() - started)
            task, attempt = self._s.check_lease(lease, now)
            # Cancellation and completion race for this same lock. A cancel
            # already accepted must finish the attempt, not reject its outcome
            # and leave the task stuck in cancelling.
            if task.status is TaskStatus.CANCELLING and outcome.status is not TaskStatus.CANCELLED:
                outcome = _replace(
                    outcome,
                    status=TaskStatus.CANCELLED,
                    result_ref=None,
                    verification_ref=None,
                    wait_condition=None,
                    error=TaskError(code=ErrorCode.CANCELLED, message=task.cancel_reason or "cancel requested"),
                )
            if (outcome.status is TaskStatus.SUCCEEDED and task.request_key.startswith("dialogue:")
                    and not self._s.dialogue.publishable(task, now)):
                from ..dialogue import revoked_outcome
                outcome, transform = revoked_outcome(), None
            assert_transition(task.status, outcome.status)
            if outcome.status is TaskStatus.SUCCEEDED:
                verification = self._s.verifications.get(outcome.verification_ref or "")
                if (
                    verification is None
                    or verification.task_id != task.id
                    or verification.status is not VerificationStatus.PASSED
                    or verification.result_ref != outcome.result_ref
                ):
                    raise VerificationRequired(
                        "succeeded needs a passed verification of the result",
                        task_id=task.id,
                    )
                for ref in verified_memory_refs(verification.checks):
                    memory_id, version = memory_coordinates(ref)
                    row = self._s.memories.get(memory_id)
                    if row is None or row.scope_id != task.scope_id or row.version != version or not is_current(row, now):
                        outcome = outcome.model_copy(update={
                            "status": TaskStatus.FAILED, "result_ref": None,
                            "error": TaskError(code=ErrorCode.VERIFICATION_FAILED,
                                               message="referenced memory was changed before publication"),
                        })
                        break
            if outcome.status is TaskStatus.SUCCEEDED and (transform is not None or watch is not None):
                if not self._allowed_publication(task, now, transform, watch):
                    outcome = outcome.model_copy(update={
                        "status": TaskStatus.FAILED, "result_ref": None,
                        "error": TaskError(code=ErrorCode.VERIFICATION_FAILED,
                                           message="input revisions or permissions changed before publication"),
                    })
            old = task.status
            updated = _replace(
                task,
                status=outcome.status,
                result_ref=(
                    None if outcome.status is TaskStatus.CANCELLED
                    else outcome.result_ref if outcome.result_ref is not None else task.result_ref
                ),
                wait_condition=outcome.wait_condition,
                error=outcome.error,
                checkpoint_ref=(
                    outcome.checkpoint_ref if outcome.checkpoint_ref is not None else task.checkpoint_ref
                ),
                current_attempt_id=None,
                version=task.version + 1,
                updated_at=now,
            )
            self._s.attempts[attempt.id] = _replace(
                attempt, ended_at=now, exit_reason=str(outcome.status)
            )
            self._s.tasks[task.id] = updated
            extra: dict[str, Any] = {}
            if outcome.error is not None:
                extra["error_code"] = str(outcome.error.code)
            if outcome.artifact_refs:
                extra["artifact_refs"] = list(outcome.artifact_refs)
            self._record_transition(updated, old, now, attempt_id=attempt.id, **extra)
            if transform is not None and transform.event.task_id == updated.id and (
                (updated.status is TaskStatus.SUCCEEDED and transform.event.source == VERSION_SOURCE)
                or (updated.status is TaskStatus.FAILED and transform.event.source == FAILURE_SOURCE)
            ):
                event = transform.event
                if event.source == VERSION_SOURCE:
                    from .memory_proactive import current_versions

                    if not current_versions(self._s, task.scope_id, {event.subject_ref}):
                        event = event.model_copy(update={"payload": event.payload | {"initial": True}})
                self._s.append_event(event)
                if transform.project_source is not None:
                    source = transform.project_source
                    self._s.dialogue.rows["sources"][source["id"]] = source.copy()
            if inbox is not None and updated.status == TaskStatus.SUCCEEDED:
                from .memory_delivery import publish
                publish(self._s, inbox, now)
                updated = _replace(updated, result_expires_at=inbox.valid_until)
                self._s.tasks[task.id] = updated
            return _copy(updated)

    def _allowed_publication(self, task, now, transform, watch):
        from .memory_proactive import covered_versions, current_versions
        from ..tasks.proactive_controller import active

        def active_chain(logical, required_id=None):
            sub = self._s.subscriptions.get(required_id or chain_identity(task.scope_id, logical))
            return (required_id is None if sub is None else sub.scope_id == task.scope_id and active(sub, now))

        if task.deadline and now >= task.deadline:
            return False
        if transform is not None:
            if not transform.allowed:
                return False
            event = transform.event
            lineage = event.payload["lineage"]
            expected = lineage["input_versions"]
            current = covered_versions(self._s, task.scope_id, list(expected))
            if not version_matches(expected, {p: current[p] for p in expected if p in current}):
                return False
            if lineage["chain_id"]:
                if not active_chain(event.subject_ref, lineage["chain_id"]):
                    return False
            elif chain_identity(task.scope_id, event.subject_ref) in self._s.subscriptions:
                return False
            latest = current_versions(self._s, task.scope_id, {event.subject_ref}).get(event.subject_ref)
            if latest is not None and not latest.payload.get("lineage"):
                return False
            previous = self._s.event_keys.get((task.scope_id, VERSION_SOURCE, event.source_event_id))
            if previous is not None and previous.payload != (event.payload | {"initial": previous.payload["initial"]}):
                return False
        else:
            if not watch.allowed or not active_chain(task.subject_ref, task.subscription_id):
                return False
            current = covered_versions(self._s, task.scope_id, watch.paths)
            if not watch.input_revisions or any(p not in current or current[p].seq != rev
                                               for p, rev in watch.input_revisions.items()):
                return False
        return watch_covered(current) and all(active_chain(logical) for logical, event in current.items()
                                              if event.payload.get("lineage"))

    def _invalidate_pending_approvals(self, task_id: str, now: datetime) -> list[str]:
        voided = []
        for action in self._s.actions.values():
            if action.task_id == task_id and action.status is ActionStatus.NEEDS_APPROVAL:
                self._s.actions[action.id] = _replace(action, status=ActionStatus.FAILED, updated_at=now)
                voided.append(action.id)
        return sorted(voided)

    def _record_transition(self, task: Task, old: TaskStatus, now: datetime, **extra: Any) -> None:
        if task.status is TaskStatus.CANCELLED:
            voided = self._invalidate_pending_approvals(task.id, now)
            if voided:
                extra["voided_action_ids"] = voided
        self._s.status_event(task, old, now, **extra)

    async def request_cancel(self, scope_id: str, task_id: str, reason: str, now: datetime) -> Task:
        async with self._s.lock:
            task = self._s.tasks.get(task_id)
            if task is None or task.scope_id != scope_id:
                raise NotFound(f"task {task_id} not found")
            return _copy(self._cancel_locked(task, reason, now))

    def _cancel_locked(self, task, reason, now):
        if task.status.terminal or task.status is TaskStatus.CANCELLING:
            return task
        target = TaskStatus.CANCELLED if task.status in (TaskStatus.QUEUED, TaskStatus.WAITING) else TaskStatus.CANCELLING
        assert_transition(task.status, target)
        updated = _replace(task, status=target, wait_condition=None, cancel_requested_at=now,
                           cancel_reason=reason, version=task.version + 1, updated_at=now)
        self._s.tasks[task.id] = updated
        self._record_transition(updated, task.status, now, reason=reason)
        return updated

    async def resume(
        self, scope_id: str, task_id: str, *, expected_version: int, input_refs: list[str], now: datetime,
    ) -> Task:
        async with self._s.lock:
            task = self._s.task(task_id)
            if task.scope_id != scope_id:
                raise NotFound(f"task {task_id} not found")
            added = new_resume_inputs(task, expected_version, input_refs)
            updated = _replace(
                task, input_refs=task.input_refs + added, status=TaskStatus.QUEUED,
                wait_condition=None, version=task.version + 1, updated_at=now,
            )
            self._s.tasks[task.id] = updated
            self._s.status_event(updated, task.status, now, reason="resumed_with_input", added_input_refs=added)
            return _copy(updated)

    async def decide_approval(
        self,
        scope_id: str,
        task_id: str,
        action_id: str,
        *,
        request_hash: str,
        approver: str,
        decision: str,
        reason: str,
        expires_at: datetime | None,
        now: datetime,
    ) -> tuple[Task, Approval]:
        async with self._s.lock:
            task = self._s.tasks.get(task_id)
            if task is None or task.scope_id != scope_id:
                raise NotFound(f"task {task_id} not found")
            action = self._s.actions.get(action_id)
            if action is None or action.task_id != task.id:
                raise NotFound(f"action {action_id} not found on task {task_id}")
            key = (action.id, request_hash)
            existing = self._s.approvals.get(key)
            waiting = task.status is TaskStatus.WAITING and task.wait_condition is WaitCondition.APPROVAL
            expired = existing is not None and existing.expires_at is not None and existing.expires_at <= now
            if (
                existing is not None and existing.approver == approver and str(existing.decision) == decision
                and not expired and not waiting and task.status is not TaskStatus.CANCELLED
            ):
                return _copy(task), _copy(existing)
            if not waiting:
                raise InvalidTransition(f"task {task_id} is {task.status}, not waiting for an approval")
            if action.status is not ActionStatus.NEEDS_APPROVAL or action.request_hash != request_hash:
                raise InvalidTransition(
                    "the action is not waiting for approval with these arguments"
                )
            if existing is not None and not (existing.decision is ApprovalDecision.APPROVE and expired):
                raise ApprovalConflict(f"action {action.id} already has a decision for these arguments")
            approval = Approval(
                action_id=action.id,
                request_hash=request_hash,
                approver=approver,
                decision=ApprovalDecision(decision),
                reason=reason,
                expires_at=expires_at,
                decided_at=now,
            )
            self._s.approvals[key] = approval
            self._s.append_event(
                Event(
                    scope_id=task.scope_id,
                    task_id=task.id,
                    type=EventType.APPROVAL_DECIDED,
                    payload={
                        "action_id": action.id,
                        "tool": action.tool,
                        "decision": str(approval.decision),
                        "approver": approver,
                    },
                    occurred_at=now,
                    received_at=now,
                )
            )
            updated = _replace(
                task,
                status=TaskStatus.QUEUED,
                wait_condition=None,
                version=task.version + 1,
                updated_at=now,
            )
            self._s.tasks[task.id] = updated
            self._s.status_event(updated, task.status, now, reason="approval decided")
            return _copy(updated), _copy(approval)

    async def requeue(self, scope_id: str, task_id: str, now: datetime) -> Task:
        async with self._s.lock:
            task = self._s.tasks.get(task_id)
            if task is None or task.scope_id != scope_id:
                raise NotFound(f"task {task_id} not found")
            if task.status is not TaskStatus.WAITING:
                raise InvalidTransition(f"task {task_id} is {task.status}, not waiting")
            old = task.status
            updated = _replace(
                task,
                status=TaskStatus.QUEUED,
                wait_condition=None,
                version=task.version + 1,
                updated_at=now,
            )
            self._s.tasks[task.id] = updated
            self._s.status_event(updated, old, now, reason="wait condition settled")
            return _copy(updated)

    async def revoke_subscription(self, scope_id, subscription_id, now, *, expected_version=None, owner_id=None):
        async with self._s.lock:
            sub = self._s.subscriptions.get(subscription_id)
            if sub is None or sub.scope_id != scope_id or (owner_id is not None and sub.owner_id != owner_id):
                raise NotFound("subscription not found")
            if sub.status == SubscriptionStatus.REVOKED:
                return _copy(sub)
            if expected_version is not None and sub.version != expected_version:
                raise InvalidTransition("subscription version changed")
            for task in list(self._s.tasks.values()):
                if task.subscription_id == sub.id:
                    self._cancel_locked(task, "subscription revoked", now)
            return _copy(self._revoke_locked(sub, now))

    def _revoke_locked(self, sub, now):
        if sub.status == SubscriptionStatus.REVOKED:
            return sub
        sub = _replace(sub, status=SubscriptionStatus.REVOKED, version=sub.version + 1, updated_at=now)
        self._s.subscriptions[sub.id] = sub
        for item in self._s.inbox.values():
            if item.subscription_id == sub.id:
                if item.status == "pending":
                    self._s.inbox[item.id] = _replace(item, status="cancelled")
                if item.mode != "silent":
                    self._s.append_event(inbox_mutation(sub.scope_id, item.id, now, "invalidate"))
        return sub

class InMemoryEventRepository:
    def __init__(self, store: _Store) -> None:
        self._s = store

    def _latest_notice_events(self, events, sources):
        latest = {}
        for event in events:
            if event.type != EventType.TOOL_ACTION or event.source not in sources:
                continue
            key = (event.scope_id, event.payload["inbox_item_id"])
            stopped = bool(event.source_event_id and event.source_event_id.endswith(":stop"))
            rank = (event.payload["status"] == "succeeded", stopped, event.payload.get("attempt", 0), event.seq)
            if key not in latest or rank > latest[key][0]:
                latest[key] = rank, event
        return latest.values()

    async def unsettled_notices(self, sources):
        async with self._s.lock:
            attempts = (event for event in self._s.events if "attempt" in event.payload)
            return [_copy(event) for _, event in self._latest_notice_events(attempts, sources)
                    if event.payload["status"] in ("pending", "unknown")]

    async def latest_notice_events(self, scope_id, item_ids, sources):
        async with self._s.read():
            events = (event for event in self._s.events if event.scope_id == scope_id
                      and event.payload.get("inbox_item_id") in item_ids)
            return {event.payload["inbox_item_id"]: _copy(event)
                    for _, event in self._latest_notice_events(events, sources)}

    async def pauses(self):
        async with self._s.lock:
            return self._s.pauses()

    async def prepared_path_in_use(self, path):
        async with self._s.read():
            for event in self._s.events:
                if event.source == VERSION_SOURCE and event.payload["version_path"] == path:
                    return True
                if event.source == PREPARE_SOURCE and event.payload["output"]["path"] == path:
                    task = self._s.tasks.get(event.task_id)
                    if task and task.current_attempt_id == event.attempt_id and task.status in _LEASED:
                        return True
            return False

    def _pause_revision(self, key):
        return next((event.seq for event in reversed(self._s.events)
                     if event.scope_id == CONTROL_SCOPE and event.source == PAUSE_SOURCE and event.subject_ref == key), 0)

    async def pause_revision(self, key):
        async with self._s.lock:
            return self._pause_revision(key)

    async def set_pause(self, key, paused, now, *, expected_revision=None, action_id=None,
                        owner=None, subscription_version=None):
        async with self._s.lock:
            if owner is not None:
                subscription = self._s.subscriptions.get(key.removeprefix("subscription:"))
                if (not subscription or subscription.scope_id != owner.scope_id
                        or subscription.owner_id != owner.actor_id or subscription.status == "revoked"):
                    raise NotFound("subscription not found")
                if subscription.version != subscription_version:
                    raise InvalidTransition("subscription version changed")
            if action_id and (CONTROL_SCOPE, PAUSE_SOURCE, action_id) in self._s.event_keys:
                return
            if expected_revision is not None and expected_revision != self._pause_revision(key):
                raise InvalidTransition("pause version changed")
            event = pause_event(key, paused, now).model_copy(update={"source_event_id": action_id})
            self._s.append_event(event)

    async def append(self, event: Event) -> Event:
        async with self._s.lock:
            return _copy(self._s.append_event(event))

    async def list(
        self,
        scope_id: str,
        task_id: str | None = None,
        after_seq: int = 0,
        limit: int = 100,
        *, source: str | None = None,
    ) -> list[Event]:
        async with self._s.read():
            found = [
                e
                for e in self._s.events
                if e.scope_id == scope_id
                and e.seq > after_seq
                and (task_id is None or e.task_id == task_id)
                and (source is None or e.source == source)
            ]
            return [_copy(e) for e in found[:limit]]


class InMemoryActionRepository:
    def __init__(self, store: _Store) -> None:
        self._s = store

    async def register(self, action: Action, reserve: Usage | None = None) -> ActionRegistration:
        async with self._s.lock:
            self._s.task(action.task_id)
            key = (action.task_id, action.logical_key)
            existing_id = self._s.action_keys.get(key)
            if existing_id is not None:
                existing = self._s.actions[existing_id]
                if existing.request_hash != action.request_hash:
                    raise ActionConflict(
                        "logical_key already used with different arguments",
                        action_id=existing.id,
                    )
                return ActionRegistration(action=_copy(existing), created=False)
            budget = None
            if reserve is not None:
                budget = self._s.reserve(
                    action.task_id,
                    action.attempt_id,
                    action.id,
                    UsageKind.TOOL,
                    reserve,
                    action.created_at,
                )
                if not budget.granted:
                    return ActionRegistration(action=None, created=False, budget=budget)
            stored = _copy(action)
            self._s.actions[stored.id] = stored
            self._s.action_keys[key] = stored.id
            return ActionRegistration(action=_copy(stored), created=True, budget=budget)

    async def get(self, task_id: str, logical_key: str) -> Action | None:
        async with self._s.lock:
            action_id = self._s.action_keys.get((task_id, logical_key))
            return _copy(self._s.actions[action_id]) if action_id else None

    async def update(
        self,
        action_id: str,
        status: ActionStatus,
        *,
        result_ref: str | None = None,
        receipt_ref: str | None = None,
        approval_ref: str | None = None,
        now: datetime,
    ) -> Action:
        async with self._s.lock:
            action = self._s.actions.get(action_id)
            if action is None:
                raise NotFound(f"action {action_id} not found")
            updated = _replace(
                action,
                status=status,
                result_ref=result_ref if result_ref is not None else action.result_ref,
                approval_ref=approval_ref if approval_ref is not None else action.approval_ref,
                receipt_ref=receipt_ref if receipt_ref is not None else action.receipt_ref,
                updated_at=now,
            )
            self._s.actions[action_id] = updated
            return _copy(updated)

    async def list_for_task(self, task_id: str) -> list[Action]:
        async with self._s.lock:
            found = [a for a in self._s.actions.values() if a.task_id == task_id]
            found.sort(key=lambda a: (a.created_at, a.id))
            return [_copy(a) for a in found]

    async def list_unsettled(self, task_id: str) -> list[Action]:
        async with self._s.lock:
            return [_copy(a) for a in sorted(self._s.unsettled(task_id), key=lambda a: (a.created_at, a.id))]

    async def decide(
        self, scope_id: str, task_id: str, action_id: str, status: ActionStatus, *,
        result_ref: str | None, receipt_ref: str | None, usage: Usage, event: Event, now: datetime, expected_attempt: int,
    ) -> Action | None:
        async with self._s.lock:
            task = self._s.task(task_id)
            action = self._s.actions.get(action_id)
            if task.scope_id != scope_id or action is None or action.task_id != task_id:
                raise NotFound(f"action {action_id} not found")
            if action.status not in (ActionStatus.PLANNED, ActionStatus.RUNNING, ActionStatus.UNKNOWN):
                return None
            if task.status is not TaskStatus.CANCELLED and task.wait_condition is not WaitCondition.RECONCILIATION:
                return None
            attempt = 1 + round_attempts(
                e.payload["status"] for e in self._s.events if e.type is EventType.TOOL_RECONCILE
                and e.task_id == task_id and e.payload["action_id"] == action_id
            )
            if expected_attempt != attempt:
                return None
            updated = _replace(action, status=status, updated_at=now,
                               result_ref=action.result_ref if result_ref is None else result_ref,
                               receipt_ref=action.receipt_ref if receipt_ref is None else receipt_ref)
            if status in (ActionStatus.SUCCEEDED, ActionStatus.FAILED):
                for reservation in self._s.reservations.values():
                    if (reservation.task_id == task_id and reservation.status is ReservationStatus.RESERVED
                            and (reservation.call_id == action_id or reservation.call_id.startswith(f"{action_id}.retry-"))):
                        settled = status is ActionStatus.SUCCEEDED
                        self._s.reservations[reservation.call_id] = _replace(
                            reservation, status=ReservationStatus.SETTLED if settled else ReservationStatus.RELEASED,
                            settled=usage if settled else reservation.settled, settled_at=now,
                        )
                        if settled:
                            task = _replace(task, usage=task.usage + usage, updated_at=now)
            self._s.tasks[task_id] = task
            self._s.actions[action_id] = updated
            self._s.append_event(_replace(event, payload={**event.payload, "attempt": attempt}))
            self._s.release_reconciliation(task, now)
            return _copy(updated)


class InMemoryArtifactRepository:
    def __init__(self, store: _Store) -> None:
        self._s = store

    async def add(self, artifact: Artifact) -> Artifact:
        async with self._s.lock:
            if artifact.id in self._s.artifacts:
                raise HarnessError(f"artifact id {artifact.id} already exists")
            self._s.artifacts[artifact.id] = _copy(artifact)
            return _copy(artifact)

    async def get(self, scope_id: str, artifact_id: str) -> Artifact:
        async with self._s.lock:
            artifact = self._s.artifacts.get(artifact_id)
            if artifact is None or artifact.scope_id != scope_id:
                raise NotFound(f"artifact {artifact_id} not found")
            return _copy(artifact)

    async def list_for_task(self, scope_id: str, task_id: str) -> list[Artifact]:
        async with self._s.lock:
            found = [
                a
                for a in self._s.artifacts.values()
                if a.scope_id == scope_id and a.task_id == task_id
            ]
            found.sort(key=lambda a: (a.created_at, a.id))
            return [_copy(a) for a in found]


class InMemoryVerificationRepository:
    def __init__(self, store: _Store) -> None:
        self._s = store

    async def add(self, verification: VerificationResult) -> VerificationResult:
        async with self._s.lock:
            self._s.task(verification.task_id)
            if verification.id in self._s.verifications:
                raise HarnessError(f"verification id {verification.id} already exists")
            self._s.verifications[verification.id] = _copy(verification)
            return _copy(verification)

    async def get(self, verification_id: str) -> VerificationResult:
        async with self._s.lock:
            verification = self._s.verifications.get(verification_id)
            if verification is None:
                raise NotFound(f"verification {verification_id} not found")
            return _copy(verification)

    async def list_for_task(self, task_id: str) -> list[VerificationResult]:
        async with self._s.read():
            found = [v for v in self._s.verifications.values() if v.task_id == task_id]
            found.sort(key=lambda v: (v.created_at, v.id))
            return [_copy(v) for v in found]


class InMemoryUsageRepository:
    def __init__(self, store: _Store) -> None:
        self._s = store

    async def reserve(
        self,
        task_id: str,
        attempt_id: str,
        call_id: str,
        kind: UsageKind,
        amount: Usage,
        now: datetime,
        *, model_limits=None,
    ) -> ReservationResult:
        async with self._s.lock:
            return _copy(self._s.reserve(task_id, attempt_id, call_id, kind, amount, now, model_limits=model_limits))

    async def settle(self, call_id: str, actual: Usage, now: datetime) -> UsageReservation:
        async with self._s.lock:
            reservation = self._s.reservations.get(call_id)
            if reservation is None:
                raise NotFound(f"no reservation for call {call_id}")
            if reservation.status is ReservationStatus.SETTLED:
                return _copy(reservation)
            if reservation.status is ReservationStatus.RELEASED:
                raise HarnessError(f"reservation {call_id} was released and cannot be settled")
            task = self._s.task(reservation.task_id)
            self._s.tasks[task.id] = _replace(task, usage=(task.usage + actual).model_dump(), updated_at=now)
            settled = _replace(
                reservation,
                settled=actual.model_dump(),
                status=ReservationStatus.SETTLED,
                settled_at=now,
            )
            self._s.reservations[call_id] = settled
            return _copy(settled)

    async def release(self, call_id: str, now: datetime) -> UsageReservation:
        async with self._s.lock:
            reservation = self._s.reservations.get(call_id)
            if reservation is None:
                raise NotFound(f"no reservation for call {call_id}")
            if reservation.status is ReservationStatus.SETTLED:
                raise HarnessError(f"reservation {call_id} is settled and cannot be released")
            if reservation.status is ReservationStatus.RELEASED:
                return _copy(reservation)
            released = _replace(reservation, status=ReservationStatus.RELEASED, settled_at=now)
            self._s.reservations[call_id] = released
            return _copy(released)

    async def model_call_ids(self, scope_id: str, task_id: str) -> list[str]:
        async with self._s.read():
            if self._s.task(task_id).scope_id != scope_id:
                raise NotFound(f"task {task_id} not found")
            return list(self._s.model_call_ids.get(task_id, ()))

    async def open_reservations(self, task_id: str) -> list[UsageReservation]:
        async with self._s.lock:
            return [
                _copy(r)
                for r in self._s.reservations.values()
                if r.task_id == task_id and r.status is ReservationStatus.RESERVED
            ]


class InMemoryRepositories(Repositories):
    """All six repositories over one shared in-memory store."""

    def __init__(self) -> None:
        store = _Store()
        from .memory_approvals import InMemoryApprovalRepository
        from .memory_proactive import InMemorySubscriptionRepository
        from .memory_delivery import InMemoryDeliveryRepository
        from .suggestions_store import InMemorySuggestionRepository
        from .dialogue import DialogueRepository
        from .dialogue_sessions import MemoryDialogue
        task_repo = InMemoryTaskRepository(store)
        store.dialogue = MemoryDialogue(store, task_repo)
        super().__init__(
            tasks=task_repo, dialogue=DialogueRepository(store.dialogue),
            events=InMemoryEventRepository(store),
            actions=InMemoryActionRepository(store),
            artifacts=InMemoryArtifactRepository(store),
            verifications=InMemoryVerificationRepository(store),
            usage=InMemoryUsageRepository(store),
            subscriptions=InMemorySubscriptionRepository(store),
            delivery=InMemoryDeliveryRepository(store),
            memories=InMemoryMemoryStore(store),
            approvals=InMemoryApprovalRepository(store),
        )
        object.__setattr__(self, "suggestions", InMemorySuggestionRepository(store))
