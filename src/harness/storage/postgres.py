"""PostgreSQL repositories (asyncpg + SQLAlchemy 2.0 Core, async).

Same behaviour as ``storage.memory``; ``tests/harness_runtime/unit/
test_repositories.py`` runs the same tests on both. What the in-memory store
gets from one lock, this gets from constraints and short transactions:

* each repository method is one transaction (``engine.begin()``); no model,
  tool or network call ever runs inside one;
* claim: ``SELECT ... FOR UPDATE SKIP LOCKED`` on queued rows, so two workers
  never take the same task;
* anything done under a lease locks the task row and checks
  ``current_attempt_id``, ``lease_epoch``, status and the attempt's expiry in
  the same transaction, so a stale worker cannot write;
* budget: the task row is locked before "settled + open reservations +
  this one" is checked against the limits and the reservation inserted, so
  parallel callers cannot both take the last unit;
* idempotency (tasks per request key, actions per logical key, reservations
  per call ID, outside events per source ID) rests on unique constraints.

Rows map to and from the pydantic models in ``contracts.py`` field by field;
``jsonb`` columns hold nested models as JSON.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from contextvars import ContextVar
from datetime import datetime, timedelta
from time import monotonic
from typing import Any

from sqlalchemy import and_, func, or_, select, tuple_, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.engine import RowMapping
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, create_async_engine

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
from ..personal.memory_lookup import memory_coordinates, verified_memory_refs
from ..personal.analysis_types import VERSION_SOURCE
from ..personal.transform_types import FAILURE_SOURCE, PREPARE_SOURCE, chain_identity, version_matches, watch_covered
from . import schema as s
from .repositories import ActionRegistration, CreateResult, Repositories, new_resume_inputs, recovery_status, round_attempts
from .postgres_memory import PgMemoryStore

_LEASED = (TaskStatus.RUNNING.value, TaskStatus.CANCELLING.value)


def _unsettled_actions(task_id):
    return select(s.actions).where(
        s.actions.c.task_id == task_id, s.actions.c.read_only.is_(False),
        s.actions.c.status.in_([ActionStatus.PLANNED.value, ActionStatus.RUNNING.value, ActionStatus.UNKNOWN.value]),
    )


def async_url(dsn: str) -> str:
    """``postgresql://...`` -> ``postgresql+asyncpg://...`` (other forms kept)."""
    for prefix in ("postgresql://", "postgres://"):
        if dsn.startswith(prefix):
            return "postgresql+asyncpg://" + dsn[len(prefix):]
    return dsn


# -- row <-> model --------------------------------------------------------------------


def _dump(model) -> dict[str, Any]:
    return model.model_dump(mode="json")


def _task_row(task: Task) -> dict[str, Any]:
    row = task.model_dump()
    for key in ("acceptance", "limits", "usage"):
        row[key] = _dump(getattr(task, key))
    row["error"] = _dump(task.error) if task.error is not None else None
    row["input_refs"] = list(task.input_refs)
    for key in ("status", "wait_condition", "agent_role", "run_lane", "trigger_type"):
        value = getattr(task, key)
        row[key] = value.value if value is not None else None
    return row


def _task(row: RowMapping) -> Task:
    return Task.model_validate(dict(row))


def _attempt(row: RowMapping) -> Attempt:
    return Attempt.model_validate(dict(row))


def _event_row(event: Event) -> dict[str, Any]:
    row = event.model_dump(mode="json", exclude={"seq"})
    for key in ("occurred_at", "received_at", "processed_at"):
        row[key] = getattr(event, key)
    return row


def _event(row: RowMapping) -> Event:
    return Event.model_validate(dict(row))


def _action_row(action: Action) -> dict[str, Any]:
    row = action.model_dump()
    row["status"] = action.status.value
    return row


def _action(row: RowMapping) -> Action:
    return Action.model_validate(dict(row))


def _artifact(row: RowMapping) -> Artifact:
    return Artifact.model_validate(dict(row))


def _verification(row: RowMapping) -> VerificationResult:
    return VerificationResult.model_validate(dict(row))


def _reservation(row: RowMapping) -> UsageReservation:
    data = {k: row[k] for k in ("call_id", "task_id", "attempt_id", "kind", "reserved", "settled", "status", "created_at", "settled_at")}
    return UsageReservation.model_validate(data)


def _reservation_result(row: RowMapping) -> ReservationResult:
    if not row["granted"]:
        return ReservationResult(granted=False, exceeded=list(row["exceeded"]))
    return ReservationResult(granted=True, reservation=_reservation(row))


# -- shared helpers (run inside the caller's transaction) -----------------------------


from .runtime_controls import CONTROL_SCOPE, GLOBAL, PAUSE_SOURCE, day_start, execution_pause_keys, model_exceeded, pause_event, paused_actors


def _latest_event_seqs(*filters):
    events = s.events
    return select(func.max(events.c.seq)).where(*filters).group_by(events.c.subject_ref)


class _Db:
    def __init__(self, engine: AsyncEngine, *, with_dialogue: bool = True) -> None:
        self.with_dialogue = with_dialogue
        self.engine = engine
        self.inbox_connection: ContextVar[AsyncConnection | None] = ContextVar("inbox_connection", default=None)

    @asynccontextmanager
    async def read(self):
        connection = self.inbox_connection.get()
        if connection is not None:
            yield connection
        else:
            async with self.engine.connect() as connection:
                yield connection

    async def lock_events(self, conn: AsyncConnection, scope_id: str):
        await conn.execute(
            select(func.pg_advisory_xact_lock(func.hashtextextended(f"harness.events:{scope_id}", 0)))
        )

    async def release_reconciliation(self, conn: AsyncConnection, task: Task, now: datetime) -> Task:
        if (task.wait_condition is not WaitCondition.RECONCILIATION
                or await conn.scalar(select(_unsettled_actions(task.id).exists()))):
            return task
        row = (await conn.execute(
            update(s.tasks).where(s.tasks.c.id == task.id).values(
                status=TaskStatus.QUEUED.value, wait_condition=None, version=task.version + 1, updated_at=now,
            ).returning(*s.tasks.c)
        )).mappings().one()
        updated = _task(row)
        await self.status_event(conn, updated, task.status, now)
        return updated

    async def append_event(self, conn: AsyncConnection, event: Event) -> Event:
        # Identity values are allocated before commit. Serialize publication
        # within a scope so an after_seq reader cannot skip an earlier insert
        # that commits later, including events without a task_id. Take this
        # lock after task/usage locks; callers must not acquire those after
        # appending an event. It is released when the whole transaction ends.
        await self.lock_events(conn, event.scope_id)
        row = _event_row(event)
        if event.source_event_id is not None:
            stmt = (
                pg_insert(s.events)
                .values(**row)
                .on_conflict_do_nothing(
                    index_elements=["scope_id", "source", "source_event_id"],
                    index_where=s.events.c.source_event_id.isnot(None),
                )
                .returning(*s.events.c)
            )
            inserted = (await conn.execute(stmt)).mappings().first()
            if inserted is not None:
                return _event(inserted)
            existing = (
                await conn.execute(
                    select(s.events).where(
                        s.events.c.scope_id == event.scope_id,
                        s.events.c.source == event.source,
                        s.events.c.source_event_id == event.source_event_id,
                    )
                )
            ).mappings().one()
            return _event(existing)
        inserted = (await conn.execute(s.events.insert().values(**row).returning(*s.events.c))).mappings().one()
        return _event(inserted)

    async def status_event(
        self,
        conn: AsyncConnection,
        task: Task,
        old: TaskStatus | None,
        now: datetime,
        attempt_id: str | None = None,
        **extra: Any,
    ) -> None:
        payload: dict[str, Any] = {"from": str(old) if old else None, "to": str(task.status)}
        payload.update(extra)
        await self.append_event(
            conn,
            Event(
                scope_id=task.scope_id,
                task_id=task.id,
                attempt_id=attempt_id or task.current_attempt_id,
                type=EventType.TASK_STATUS_CHANGED,
                payload=payload,
                occurred_at=now,
                received_at=now,
            ),
        )

    async def lock_task(self, conn: AsyncConnection, task_id: str) -> Task:
        row = (
            await conn.execute(select(s.tasks).where(s.tasks.c.id == task_id).with_for_update())
        ).mappings().first()
        if row is None:
            raise NotFound(f"task {task_id} not found")
        return _task(row)

    async def check_lease(self, conn: AsyncConnection, lease: AttemptLease, now: datetime) -> tuple[Task, Attempt]:
        """Lock the task row and check the lease is the current, live one."""
        stale = StaleLease(
            f"lease {lease.attempt_id}/{lease.lease_epoch} is not current for task {lease.task_id}",
            task_id=lease.task_id,
        )
        try:
            task = await self.lock_task(conn, lease.task_id)
        except NotFound:
            raise stale from None
        attempt_row = (
            await conn.execute(select(s.attempts).where(s.attempts.c.id == lease.attempt_id))
        ).mappings().first()
        if (
            attempt_row is None
            or task.current_attempt_id != lease.attempt_id
            or task.lease_epoch != lease.lease_epoch
            or task.status.value not in _LEASED
            or attempt_row["ended_at"] is not None
            or attempt_row["lease_expires_at"] <= now
        ):
            raise stale
        return task, _attempt(attempt_row)

    async def open_usage(self, conn: AsyncConnection, task_id: str) -> Usage:
        rows = (
            await conn.execute(
                select(s.usage_reservations.c.reserved).where(
                    s.usage_reservations.c.task_id == task_id,
                    s.usage_reservations.c.status == ReservationStatus.RESERVED.value,
                    s.usage_reservations.c.granted.is_(True),
                )
            )
        ).scalars()
        total = Usage()
        for reserved in rows:
            total = total + Usage.model_validate(reserved)
        return total

    async def reserve(
        self,
        conn: AsyncConnection,
        task_id: str,
        attempt_id: str,
        call_id: str,
        kind: UsageKind,
        amount: Usage,
        now: datetime,
        *, model_limits=None,
    ) -> ReservationResult:
        task = await self.lock_task(conn, task_id)
        if kind == UsageKind.MODEL and task.current_attempt_id != attempt_id:
            raise StaleLease("model reservation requires the current attempt", task_id=task_id)
        existing = (
            await conn.execute(select(s.usage_reservations).where(s.usage_reservations.c.call_id == call_id))
        ).mappings().first()
        if existing is not None:
            return _reservation_result(existing)
        projected = task.usage + await self.open_usage(conn, task_id) + amount
        exceeded = projected.exceeded(task.limits)
        if kind == UsageKind.MODEL:
            await self.lock_model_calls(conn)
            keys = execution_pause_keys(task)
            if (await self.pauses(conn)).intersection(keys):
                exceeded.append("paused")
            if model_limits and any((model_limits.max_concurrent_calls, model_limits.scope_daily_tokens,
                                     model_limits.global_daily_tokens)):
                ledger = s.usage_reservations
                rows = await conn.execute(select(s.tasks.c.scope_id, ledger.c.status, ledger.c.reserved, ledger.c.settled)
                    .select_from(ledger.join(s.tasks, ledger.c.task_id == s.tasks.c.id)).where(
                        ledger.c.kind == UsageKind.MODEL.value, ledger.c.granted.is_(True),
                        or_(ledger.c.status == ReservationStatus.RESERVED.value,
                            ledger.c.settled.is_not(None) & (ledger.c.settled_at >= day_start(now))),
                    ))
                exceeded.extend(model_exceeded(rows, task.scope_id, amount, model_limits))
        row = (
            await conn.execute(
                s.usage_reservations.insert()
                .values(
                    call_id=call_id,
                    task_id=task_id,
                    attempt_id=attempt_id,
                    kind=kind.value,
                    reserved=_dump(amount),
                    settled=None,
                    status=ReservationStatus.RESERVED.value,
                    granted=not exceeded,
                    exceeded=exceeded,
                    created_at=now,
                    settled_at=None,
                )
                .returning(*s.usage_reservations.c)
            )
        ).mappings().one()
        return _reservation_result(row)

    async def lock_model_calls(self, conn):
        await conn.execute(select(func.pg_advisory_xact_lock(func.hashtextextended("harness:model-calls", 0))))

    async def pauses(self, conn):
        events = s.events
        latest_seqs = _latest_event_seqs(events.c.scope_id == CONTROL_SCOPE, events.c.source == PAUSE_SOURCE)
        latest = (await conn.execute(select(events.c.subject_ref, events.c.payload)
                                     .where(events.c.seq.in_(latest_seqs)))).all()
        return {subject for subject, payload in latest if payload["paused"]}


# -- repositories --------------------------------------------------------------------


class PgTaskRepository:
    def __init__(self, db: _Db) -> None:
        self._db = db

    async def recoverable_baselines(self, scopes):
        tasks, memories, verdicts = s.tasks.c, s.memories.c, s.verifications.c
        has_baseline = select(memories.id).where(memories.scope_id == tasks.scope_id,
            memories.kind == "analysis", memories.source_ref == "task:" + tasks.id).exists()
        statement = select(s.tasks, verdicts.id.label("verification_ref")).join(
            s.verifications, and_(verdicts.task_id == tasks.id, verdicts.result_ref == tasks.result_ref,
                                  verdicts.status == "passed")).where(
            tasks.scope_id.in_(scopes), tasks.agent_role == "main", tasks.status == "succeeded",
            tasks.capability_ref.like("data_analysis@%"), ~has_baseline,
        ).distinct(tasks.id).order_by(tasks.id, verdicts.created_at.desc())
        async with self._db.engine.connect() as conn:
            rows = (await conn.execute(statement)).mappings()
            return [(_task({column.name: row[column] for column in s.tasks.c}), row["verification_ref"])
                    for row in rows]

    async def recent_conversation(self, scope_id, conversation_id):
        async with self._db.engine.connect() as conn:
            rows = (await conn.execute(select(s.tasks).where(s.tasks.c.scope_id == scope_id,
                s.tasks.c.conversation_id == conversation_id, s.tasks.c.agent_role == "main")
                .order_by(s.tasks.c.created_at.desc(), s.tasks.c.id).limit(3))).mappings()
            return [_task(r) for r in rows]

    async def create(self, task: Task) -> CreateResult:
        async with self._db.engine.begin() as conn:
            return await self._create(conn, task)

    async def _create(self, conn, task):
        inserted = (
            await conn.execute(
                pg_insert(s.tasks)
                .values(**_task_row(task))
                .on_conflict_do_nothing(index_elements=["scope_id", "request_key"])
                .returning(*s.tasks.c)
            )
        ).mappings().first()
        if inserted is None:
            existing = (
                await conn.execute(
                    select(s.tasks).where(
                        s.tasks.c.scope_id == task.scope_id, s.tasks.c.request_key == task.request_key
                    )
                )
            ).mappings().first()
            if existing is None:  # the id itself collided
                raise HarnessError(f"task id {task.id} already exists")
            stored = _task(existing)
            if stored.request_hash != task.request_hash:
                raise IdempotencyConflict("request_key already used with different content", task_id=stored.id)
            return CreateResult(task=stored, created=False)
        stored = _task(inserted)
        await self._db.append_event(
            conn,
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
            ),
        )
        return CreateResult(task=stored, created=True)

    async def recent_subscription_tasks(self, scope_id, subscription_id, *, terminal, limit):
        task = s.tasks.c
        states = [status.value for status in TaskStatus if status.terminal == terminal]
        query = select(s.tasks).where(task.scope_id == scope_id, task.subscription_id == subscription_id,
                                      task.status.in_(states)).order_by(task.updated_at.desc(), task.id).limit(limit)
        async with self._db.read() as conn:
            return [_task(row) for row in (await conn.execute(query)).mappings()]

    async def get(self, scope_id: str, task_id: str) -> Task:
        async with self._db.read() as conn:
            row = (
                await conn.execute(select(s.tasks).where(s.tasks.c.id == task_id, s.tasks.c.scope_id == scope_id))
            ).mappings().first()
        if row is None:
            raise NotFound(f"task {task_id} not found")
        return _task(row)

    async def claim(
        self,
        worker_id: str,
        lanes: list[RunLane],
        lease_ttl_sec: int,
        now: datetime,
        *, background_scope_limit: int = 2, capabilities: tuple[str, ...] | None = None,
    ) -> AttemptLease | None:
        async with self._db.engine.begin() as conn:
            pauses = await self._db.pauses(conn)
            if GLOBAL in pauses:
                return None
            paused_scopes = [key.removeprefix("scope:") for key in pauses if key.startswith("scope:")]
            paused_subs = [key.removeprefix("subscription:") for key in pauses if key.startswith("subscription:")]
            running = s.tasks.alias("running")
            scope_count = select(func.count()).where(running.c.scope_id == s.tasks.c.scope_id,
                running.c.agent_role == "proactive", running.c.status.in_(_LEASED)).correlate(s.tasks).scalar_subquery()
            from .dialogue_sessions import pg_dialogue_live_at_claim, pg_ordered

            permitted_capabilities = [] if capabilities is None else [s.tasks.c.capability_ref.in_(capabilities)]
            row = (
                await conn.execute(
                    select(s.tasks)
                    .where(
                        s.tasks.c.status == TaskStatus.QUEUED.value,
                        pg_ordered() if self._db.with_dialogue else ~s.tasks.c.request_key.like("dialogue:%"),
                        s.tasks.c.run_lane.in_([RunLane(lane).value for lane in lanes]),
                        or_(s.tasks.c.scope_id.not_in(paused_scopes), s.tasks.c.request_key.like("dialogue:%")),
                        or_(s.tasks.c.subscription_id.is_(None), s.tasks.c.subscription_id.not_in(paused_subs)),
                        or_(s.tasks.c.agent_role != "proactive",
                            tuple_(s.tasks.c.scope_id, s.tasks.c.actor_id).not_in(paused_actors(pauses))),
                        or_(s.tasks.c.agent_role != "proactive", scope_count < background_scope_limit),
                        *permitted_capabilities,
                    )
                    .order_by(s.tasks.c.priority.desc(), s.tasks.c.created_at, s.tasks.c.id)
                    .limit(1)
                    .with_for_update(skip_locked=True)
                )
            ).mappings().first()
            if row is None:
                return None
            task = _task(row)
            if not await pg_dialogue_live_at_claim(conn, task):
                return None
            if task.agent_role == "proactive":
                locked = (await conn.execute(select(func.pg_try_advisory_xact_lock(
                    func.hashtextextended(task.scope_id, 0))))).scalar_one()
                if not locked:
                    return None
                count = (await conn.execute(select(func.count()).select_from(s.tasks).where(
                    s.tasks.c.scope_id == task.scope_id, s.tasks.c.agent_role == "proactive",
                    s.tasks.c.status.in_(_LEASED)))).scalar_one()
                if count >= background_scope_limit:
                    return None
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
            await conn.execute(s.attempts.insert().values(**attempt.model_dump()))
            updated_row = (
                await conn.execute(
                    update(s.tasks)
                    .where(s.tasks.c.id == task.id)
                    .values(
                        status=TaskStatus.RUNNING.value,
                        lease_epoch=epoch,
                        current_attempt_id=attempt.id,
                        deadline=deadline,
                        version=task.version + 1,
                        updated_at=now,
                    )
                    .returning(*s.tasks.c)
                )
            ).mappings().one()
            await self._db.status_event(conn, _task(updated_row), TaskStatus.QUEUED, now, worker_id=worker_id)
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
        async with self._db.engine.begin() as conn:
            task, attempt = await self._db.check_lease(conn, lease, now)
            await conn.execute(
                update(s.attempts)
                .where(s.attempts.c.id == attempt.id)
                .values(heartbeat_at=now, lease_expires_at=now + timedelta(seconds=lease_ttl_sec))
            )
            return task

    async def checkpoint(self, lease: AttemptLease, checkpoint_ref: str, now: datetime) -> Task:
        async with self._db.engine.begin() as conn:
            task, _ = await self._db.check_lease(conn, lease, now)
            row = (
                await conn.execute(
                    update(s.tasks)
                    .where(s.tasks.c.id == task.id)
                    .values(checkpoint_ref=checkpoint_ref, updated_at=now)
                    .returning(*s.tasks.c)
                )
            ).mappings().one()
            return _task(row)

    async def reclaim_expired(self, now: datetime, max_attempts: int) -> int:
        async with self._db.engine.begin() as conn:
            rows = (await conn.execute(
                select(s.tasks)
                .outerjoin(s.attempts, and_(
                    s.attempts.c.task_id == s.tasks.c.id,
                    s.attempts.c.lease_epoch == s.tasks.c.lease_epoch,
                ))
                .where(s.tasks.c.status.in_(_LEASED), or_(
                    s.attempts.c.id.is_(None),
                    s.attempts.c.id.is_distinct_from(s.tasks.c.current_attempt_id),
                    s.attempts.c.ended_at.is_not(None),
                    s.attempts.c.lease_expires_at <= now,
                ))
                .order_by(s.tasks.c.scope_id, s.tasks.c.id)
                .with_for_update(of=s.tasks, skip_locked=True)
            )).mappings().all()
            for row in rows:
                task = _task(row)
                attempt_id = await conn.scalar(select(s.attempts.c.id).where(
                    s.attempts.c.task_id == task.id, s.attempts.c.lease_epoch == task.lease_epoch,
                ))
                unsettled_actions = select(s.actions.c.id).where(
                    s.actions.c.task_id == task.id,
                    s.actions.c.read_only.is_(False),
                    s.actions.c.status.in_([
                        ActionStatus.PLANNED.value, ActionStatus.RUNNING.value, ActionStatus.UNKNOWN.value,
                    ]),
                )
                if attempt_id is not None:
                    unsettled_actions = unsettled_actions.where(s.actions.c.attempt_id == attempt_id)
                unsettled = await conn.scalar(select(unsettled_actions.exists()))
                status, error = recovery_status(task, now, max_attempts, unsettled)
                assert_transition(task.status, status)
                ledger = s.usage_reservations
                charged = (await conn.execute(update(ledger).where(
                    ledger.c.task_id == task.id, ledger.c.kind == UsageKind.MODEL.value, ledger.c.granted.is_(True),
                    ledger.c.status == ReservationStatus.RESERVED.value,
                ).values(status=ReservationStatus.SETTLED.value, settled=ledger.c.reserved, settled_at=now)
                    .returning(ledger.c.reserved))).scalars()
                usage = task.usage + sum((Usage.model_validate(row) for row in charged), Usage())
                updated = (await conn.execute(
                    update(s.tasks).where(s.tasks.c.id == task.id).values(
                        status=status.value, current_attempt_id=None,
                        wait_condition=WaitCondition.RECONCILIATION.value if status is TaskStatus.WAITING else None,
                        error=_dump(error) if error is not None else None,
                        version=task.version + 1, updated_at=now, usage=_dump(usage),
                    ).returning(*s.tasks.c)
                )).mappings().one()
                if attempt_id is not None:
                    await conn.execute(update(s.attempts).where(
                        s.attempts.c.id == attempt_id, s.attempts.c.ended_at.is_(None)
                    ).values(ended_at=now, exit_reason="lease_expired"))
                await self._record_transition(
                    conn, _task(updated), task.status, now, attempt_id=attempt_id
                )
            return len(rows)

    async def list_reconciliation_candidates(self) -> list[Task]:
        query = select(s.tasks).where(
            ((s.tasks.c.status == TaskStatus.WAITING.value)
             & (s.tasks.c.wait_condition == WaitCondition.RECONCILIATION.value))
            | ((s.tasks.c.status == TaskStatus.CANCELLED.value) & _unsettled_actions(s.tasks.c.id).exists())
        ).order_by(s.tasks.c.scope_id, s.tasks.c.id)
        async with self._db.engine.connect() as conn:
            return [_task(row) for row in (await conn.execute(query)).mappings()]

    async def release_reconciliation(self, scope_id: str, task_id: str, now: datetime) -> Task:
        async with self._db.engine.begin() as conn:
            task = await self._db.lock_task(conn, task_id)
            if task.scope_id != scope_id:
                raise NotFound(f"task {task_id} not found")
            return await self._db.release_reconciliation(conn, task, now)

    async def record_run(
        self,
        lease: AttemptLease,
        now: datetime,
        *,
        model_version: str | None = None,
        context_ref: str | None = None,
    ) -> Attempt:
        async with self._db.engine.begin() as conn:
            _, attempt = await self._db.check_lease(conn, lease, now)
            updates = {k: v for k, v in (("model_version", model_version), ("context_ref", context_ref)) if v is not None}
            if not updates:
                return attempt
            row = (
                await conn.execute(
                    update(s.attempts).where(s.attempts.c.id == attempt.id).values(**updates).returning(*s.attempts.c)
                )
            ).mappings().one()
            return _attempt(row)

    async def get_attempt(self, scope_id: str, attempt_id: str) -> Attempt:
        async with self._db.engine.connect() as conn:
            row = (
                await conn.execute(
                    select(s.attempts)
                    .join(s.tasks, s.tasks.c.id == s.attempts.c.task_id)
                    .where(s.attempts.c.id == attempt_id, s.tasks.c.scope_id == scope_id)
                )
            ).mappings().first()
        if row is None:
            raise NotFound(f"attempt {attempt_id} not found")
        return _attempt(row)

    async def commit(self, lease: AttemptLease, outcome: TaskOutcome, now: datetime, *, inbox=None,
                     transform=None, watch=None) -> Task:
        fixed_publication = transform is not None and transform.project_source is not None
        started = monotonic() if fixed_publication else 0
        before_locks = now
        async with self._db.engine.begin() as conn:
            if fixed_publication:
                task, attempt = await self._db.check_lease(conn, lease, now)
            if inbox is not None or transform is not None or watch is not None:
                from .postgres_proactive import lock_scope
                await lock_scope(conn, lease.scope_id)
            if not fixed_publication:
                task, attempt = await self._db.check_lease(conn, lease, now)
            else:
                # Time spent waiting for the scope lock counts against this lease.
                now += timedelta(seconds=monotonic() - started)
                if attempt.lease_expires_at <= now:
                    raise StaleLease("the fixed job lease expired before publication", task_id=task.id)
            # The task lock orders cancellation against completion. If cancel
            # won, finish this attempt as cancelled instead of stranding it.
            if task.status is TaskStatus.CANCELLING and outcome.status is not TaskStatus.CANCELLED:
                outcome = TaskOutcome.model_validate(
                    outcome.model_dump() | {
                        "status": TaskStatus.CANCELLED,
                        "result_ref": None,
                        "verification_ref": None,
                        "wait_condition": None,
                        "error": TaskError(code=ErrorCode.CANCELLED, message=task.cancel_reason or "cancel requested"),
                    }
                )
            if outcome.status is TaskStatus.SUCCEEDED and task.request_key.startswith("dialogue:"):
                from .dialogue_sessions import pg_publishable
                from ..dialogue import revoked_outcome
                if not await pg_publishable(conn, task, now, task_repository=self):
                    outcome, transform = revoked_outcome(), None
            assert_transition(task.status, outcome.status)
            if outcome.status is TaskStatus.SUCCEEDED:
                verification = (
                    await conn.execute(
                        select(s.verifications).where(s.verifications.c.id == (outcome.verification_ref or ""))
                    )
                ).mappings().first()
                if (
                    verification is None
                    or verification["task_id"] != task.id
                    or verification["status"] != VerificationStatus.PASSED.value
                    or verification["result_ref"] != outcome.result_ref
                ):
                    raise VerificationRequired("succeeded needs a passed verification of the result", task_id=task.id)
                # Lock the checked versions before the event-scope lock. Forget and
                # revise use the same memory rows to order against publication.
                coordinates = sorted(map(memory_coordinates, verified_memory_refs(_verification(verification).checks)))
                for memory_id, version in coordinates:
                    row = (await conn.execute(select(s.memories.c.version, s.memories.c.ended_at, s.memories.c.expires_at)
                        .where(s.memories.c.scope_id == task.scope_id, s.memories.c.id == memory_id)
                        .with_for_update())).first()
                    if row is None or row.version != version or row.ended_at or (row.expires_at and row.expires_at <= now):
                        outcome = outcome.model_copy(update={
                            "status": TaskStatus.FAILED, "result_ref": None,
                            "error": TaskError(code=ErrorCode.VERIFICATION_FAILED,
                                               message="referenced memory was changed before publication"),
                        })
                        break
            if outcome.status is TaskStatus.SUCCEEDED and (transform is not None or watch is not None):
                if not await self._allowed_publication(conn, task, now, transform, watch):
                    outcome = outcome.model_copy(update={
                        "status": TaskStatus.FAILED, "result_ref": None,
                        "error": TaskError(code=ErrorCode.VERIFICATION_FAILED,
                                           message="input revisions or permissions changed before publication"),
                    })
            if fixed_publication and outcome.status is TaskStatus.SUCCEEDED:
                now = before_locks + timedelta(seconds=monotonic() - started)
                if attempt.lease_expires_at <= now:
                    raise StaleLease("the fixed job lease expired before publication", task_id=task.id)
                if (transform.authorization_deadline is None or now >= transform.authorization_deadline
                        or (task.deadline and task.deadline <= now)):
                    outcome = outcome.model_copy(update={
                        "status": TaskStatus.FAILED, "result_ref": None,
                        "error": TaskError(code=ErrorCode.VERIFICATION_FAILED, message="fixed job expired before publication"),
                    })
            old = task.status
            row = (
                await conn.execute(
                    update(s.tasks)
                    .where(s.tasks.c.id == task.id)
                    .values(
                        status=outcome.status.value,
                        result_ref=(
                            None if outcome.status is TaskStatus.CANCELLED
                            else outcome.result_ref if outcome.result_ref is not None else task.result_ref
                        ),
                        wait_condition=outcome.wait_condition.value if outcome.wait_condition else None,
                        error=_dump(outcome.error) if outcome.error is not None else None,
                        checkpoint_ref=(
                            outcome.checkpoint_ref if outcome.checkpoint_ref is not None else task.checkpoint_ref
                        ),
                        current_attempt_id=None,
                        version=task.version + 1,
                        updated_at=now,
                    )
                    .returning(*s.tasks.c)
                )
            ).mappings().one()
            await conn.execute(
                update(s.attempts)
                .where(s.attempts.c.id == attempt.id)
                .values(ended_at=now, exit_reason=str(outcome.status))
            )
            updated = _task(row)
            extra: dict[str, Any] = {}
            if outcome.error is not None:
                extra["error_code"] = str(outcome.error.code)
            if outcome.artifact_refs:
                extra["artifact_refs"] = list(outcome.artifact_refs)
            await self._record_transition(conn, updated, old, now, attempt_id=attempt.id, **extra)
            if transform is not None and transform.event.task_id == updated.id and (
                (updated.status is TaskStatus.SUCCEEDED and transform.event.source == VERSION_SOURCE)
                or (updated.status is TaskStatus.FAILED and transform.event.source == FAILURE_SOURCE)
            ):
                event = transform.event
                if event.source == VERSION_SOURCE:
                    from .postgres_proactive import PgSubscriptionRepository

                    latest = (await PgSubscriptionRepository(self._db)._current_versions(
                        conn, task.scope_id, [event.subject_ref],
                    )).get(event.subject_ref)
                    if latest is None:
                        event = event.model_copy(update={"payload": event.payload | {"initial": True}})
                await self._db.append_event(conn, event)
                if transform.project_source is not None:
                    _, sources, _, _, _ = s.dialogue_tables
                    await conn.execute(sources.insert().values(**transform.project_source))
            if inbox is not None and updated.status == TaskStatus.SUCCEEDED:
                from .postgres_delivery import publish
                await publish(self._db, conn, inbox, now)
                await conn.execute(update(s.tasks).where(s.tasks.c.id == updated.id).values(result_expires_at=inbox.valid_until))
                updated = updated.model_copy(update={"result_expires_at": inbox.valid_until})
            return updated

    async def _allowed_publication(self, conn, task, now, transform, watch):
        from .postgres_proactive import PgSubscriptionRepository
        from ..tasks.proactive_controller import active

        subs = PgSubscriptionRepository(self._db)

        async def active_chain(logical, required_id=None):
            try:
                sub = await subs._get(conn, task.scope_id, required_id or chain_identity(task.scope_id, logical))
            except NotFound:
                return required_id is None
            return active(sub, now)

        if task.deadline and now >= task.deadline:
            return False
        if transform is not None:
            if not transform.allowed:
                return False
            event = transform.event
            lineage = event.payload["lineage"]
            expected = lineage["input_versions"]
            current = await subs._covered_versions(conn, task.scope_id, list(expected))
            if not version_matches(expected, {p: current[p] for p in expected if p in current}):
                return False
            if lineage["chain_id"]:
                if not await active_chain(event.subject_ref, lineage["chain_id"]):
                    return False
            else:
                try:
                    await subs._get(conn, task.scope_id, chain_identity(task.scope_id, event.subject_ref))
                except NotFound:
                    pass
                else:
                    return False
            latest = (await subs._current_versions(conn, task.scope_id, [event.subject_ref])).get(event.subject_ref)
            if latest is not None and not latest.payload.get("lineage"):
                return False
            previous = (await conn.execute(select(s.events.c.payload).where(
                s.events.c.scope_id == task.scope_id, s.events.c.source == VERSION_SOURCE,
                s.events.c.source_event_id == event.source_event_id,
            ))).scalar_one_or_none()
            if previous is not None and previous != (event.payload | {"initial": previous["initial"]}):
                return False
        else:
            if not watch.allowed or not await active_chain(task.subject_ref, task.subscription_id):
                return False
            current = await subs._covered_versions(conn, task.scope_id, watch.paths)
            if not watch.input_revisions or any(p not in current or current[p].seq != rev
                                               for p, rev in watch.input_revisions.items()):
                return False
        if not watch_covered(current):
            return False
        for logical, event in current.items():
            if event.payload.get("lineage") and not await active_chain(logical):
                return False
        return True

    async def _invalidate_pending_approvals(self, conn: AsyncConnection, task_id: str, now: datetime) -> list[str]:
        ids = await conn.scalars(update(s.actions).where(
            s.actions.c.task_id == task_id, s.actions.c.status == ActionStatus.NEEDS_APPROVAL.value,
        ).values(status=ActionStatus.FAILED.value, updated_at=now).returning(s.actions.c.id))
        return sorted(ids)

    async def _record_transition(self, conn: AsyncConnection, task: Task, old: TaskStatus, now: datetime,
                                 **extra: Any) -> None:
        if task.status is TaskStatus.CANCELLED:
            voided = await self._invalidate_pending_approvals(conn, task.id, now)
            if voided:
                extra["voided_action_ids"] = voided
        await self._db.status_event(conn, task, old, now, **extra)

    async def request_cancel(self, scope_id: str, task_id: str, reason: str, now: datetime) -> Task:
        async with self._db.engine.begin() as conn:
            task = await self._db.lock_task(conn, task_id)
            if task.scope_id != scope_id:
                raise NotFound(f"task {task_id} not found")
            return await self._cancel_locked(conn, task, reason, now)

    async def _cancel_locked(self, conn, task, reason, now):
        if task.status.terminal or task.status is TaskStatus.CANCELLING:
            return task
        target = TaskStatus.CANCELLED if task.status in (TaskStatus.QUEUED, TaskStatus.WAITING) else TaskStatus.CANCELLING
        assert_transition(task.status, target)
        row = (await conn.execute(update(s.tasks).where(s.tasks.c.id == task.id).values(
            status=target.value, wait_condition=None, cancel_requested_at=now, cancel_reason=reason,
            version=task.version + 1, updated_at=now).returning(*s.tasks.c))).mappings().one()
        updated = _task(row)
        await self._record_transition(conn, updated, task.status, now, reason=reason)
        return updated

    async def resume(
        self, scope_id: str, task_id: str, *, expected_version: int, input_refs: list[str], now: datetime,
    ) -> Task:
        async with self._db.engine.begin() as conn:
            task = await self._db.lock_task(conn, task_id)
            if task.scope_id != scope_id:
                raise NotFound(f"task {task_id} not found")
            added = new_resume_inputs(task, expected_version, input_refs)
            row = (await conn.execute(
                update(s.tasks).where(s.tasks.c.id == task.id).values(
                    input_refs=task.input_refs + added, status=TaskStatus.QUEUED.value,
                    wait_condition=None, version=task.version + 1, updated_at=now,
                ).returning(*s.tasks.c)
            )).mappings().one()
            updated = _task(row)
            await self._db.status_event(
                conn, updated, task.status, now, reason="resumed_with_input", added_input_refs=added,
            )
            return updated

    async def requeue(self, scope_id: str, task_id: str, now: datetime) -> Task:
        async with self._db.engine.begin() as conn:
            row = (
                await conn.execute(
                    select(s.tasks).where(s.tasks.c.id == task_id, s.tasks.c.scope_id == scope_id).with_for_update()
                )
            ).mappings().first()
            if row is None:
                raise NotFound(f"task {task_id} not found")
            task = _task(row)
            if task.status is not TaskStatus.WAITING:
                raise InvalidTransition(f"task {task_id} is {task.status}, not waiting")
            updated_row = (
                await conn.execute(
                    update(s.tasks)
                    .where(s.tasks.c.id == task.id)
                    .values(
                        status=TaskStatus.QUEUED.value,
                        wait_condition=None,
                        version=task.version + 1,
                        updated_at=now,
                    )
                    .returning(*s.tasks.c)
                )
            ).mappings().one()
            updated = _task(updated_row)
            await self._db.status_event(conn, updated, task.status, now, reason="wait condition settled")
            return updated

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
        """Lock the task, action and decision before deciding whether to requeue."""
        async with self._db.engine.begin() as conn:
            row = (
                await conn.execute(
                    select(s.tasks)
                    .where(s.tasks.c.id == task_id, s.tasks.c.scope_id == scope_id)
                    .with_for_update()
                )
            ).mappings().first()
            if row is None:
                raise NotFound(f"task {task_id} not found")
            task = _task(row)
            arow = (
                await conn.execute(
                    select(s.actions)
                    .where(s.actions.c.id == action_id, s.actions.c.task_id == task.id)
                    .with_for_update()
                )
            ).mappings().first()
            if arow is None:
                raise NotFound(f"action {action_id} not found on task {task_id}")
            action = _action(arow)
            key = (s.approvals.c.action_id == action.id, s.approvals.c.request_hash == request_hash)
            body = await conn.scalar(select(s.approvals.c.body).where(*key).with_for_update())
            existing = Approval.model_validate(body) if body is not None else None
            waiting = task.status is TaskStatus.WAITING and task.wait_condition is WaitCondition.APPROVAL
            expired = existing is not None and existing.expires_at is not None and existing.expires_at <= now
            if (
                existing is not None and existing.approver == approver and str(existing.decision) == decision
                and not expired and not waiting and task.status is not TaskStatus.CANCELLED
            ):
                return task, existing
            if not waiting:
                raise InvalidTransition(f"task {task_id} is {task.status}, not waiting for an approval")
            if action.status is not ActionStatus.NEEDS_APPROVAL or action.request_hash != request_hash:
                raise InvalidTransition("the action is not waiting for approval with these arguments")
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
            values = {"decision": str(approval.decision), "body": _dump(approval)}
            if existing is None:
                stmt = (
                    pg_insert(s.approvals)
                    .values(id=f"apr_{action.id}", action_id=action.id, request_hash=request_hash, **values)
                    .on_conflict_do_nothing(index_elements=["action_id", "request_hash"])
                    .returning(s.approvals.c.id)
                )
                if await conn.scalar(stmt) is None:
                    raise ApprovalConflict(f"action {action.id} already has a decision for these arguments")
            else:
                await conn.execute(update(s.approvals).where(*key).values(**values))
            await self._db.append_event(
                conn,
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
                ),
            )
            updated_row = (
                await conn.execute(
                    update(s.tasks)
                    .where(s.tasks.c.id == task.id)
                    .values(
                        status=TaskStatus.QUEUED.value,
                        wait_condition=None,
                        version=task.version + 1,
                        updated_at=now,
                    )
                    .returning(*s.tasks.c)
                )
            ).mappings().one()
            updated = _task(updated_row)
            await self._db.status_event(conn, updated, task.status, now, reason="approval decided")
            return updated, approval

    async def revoke_subscription(self, scope_id, subscription_id, now, *, expected_version=None, owner_id=None):
        from .postgres_proactive import lock_scope, PgSubscriptionRepository
        async with self._db.engine.begin() as conn:
            await lock_scope(conn, scope_id)
            sub = await PgSubscriptionRepository(self._db)._get(conn, scope_id, subscription_id)
            if owner_id is not None and sub.owner_id != owner_id:
                raise NotFound("subscription not found")
            if sub.status == SubscriptionStatus.REVOKED:
                return sub
            if expected_version is not None and sub.version != expected_version:
                raise InvalidTransition("subscription version changed")
            rows = (await conn.execute(select(s.tasks).where(s.tasks.c.subscription_id == sub.id,
                s.tasks.c.status.in_(["queued", "running", "waiting", "cancelling"]))
                .order_by(s.tasks.c.id).with_for_update())).mappings().all()
            for row in rows:
                await self._cancel_locked(conn, _task(row), "subscription revoked", now)
            return await self._revoke_locked(conn, sub, now)

    async def _revoke_locked(self, conn, sub, now):
        if sub.status == SubscriptionStatus.REVOKED:
            return sub
        sub = sub.model_copy(update={"status": SubscriptionStatus.REVOKED, "updated_at": now, "version": sub.version + 1})
        await conn.execute(update(s.subscriptions).where(s.subscriptions.c.id == sub.id)
                           .values(status=sub.status.value, body=_dump(sub)))
        inbox = s.inbox_items
        await conn.execute(update(inbox).where(inbox.c.subscription_id == sub.id,
                           inbox.c.status == "pending").values(status="cancelled"))
        bodies = (await conn.execute(select(inbox.c.body).where(inbox.c.subscription_id == sub.id,
                    inbox.c.scope_id == sub.scope_id, inbox.c.body["mode"].astext != "silent"))).scalars()
        for body in bodies:
            await self._db.append_event(conn, inbox_mutation(sub.scope_id, body["id"], now, "invalidate"))
        return sub

class PgEventRepository:
    def __init__(self, db: _Db) -> None:
        self._db = db

    def _latest_notice_events(self, sources, *filters):
        events = s.events.c
        item_id = events.payload["inbox_item_id"].as_string()
        status = events.payload["status"].as_string()
        stopped = events.source_event_id.endswith(":stop").is_(True)
        # A late unconfirmed result cannot reopen a notice whose replay was stopped.
        rank = func.row_number().over(
            partition_by=(events.scope_id, item_id),
            order_by=((status == "succeeded").desc(), stopped.desc(),
                      func.coalesce(events.payload["attempt"].as_integer(), 0).desc(), events.seq.desc()),
        )
        latest = select(s.events, rank.label("notice_rank")).where(
            events.type == EventType.TOOL_ACTION.value, events.source.in_(sources), *filters,
        ).subquery()
        return select(*(latest.c[column.name] for column in events)).where(latest.c.notice_rank == 1)

    async def unsettled_notices(self, sources):
        events = s.events.c
        latest = self._latest_notice_events(sources, events.payload.has_key("attempt")).subquery()
        query = select(latest).where(latest.c.payload["status"].as_string().in_(("pending", "unknown")))
        async with self._db.engine.connect() as conn:
            return [_event(row) for row in (await conn.execute(query)).mappings()]

    async def latest_notice_events(self, scope_id, item_ids, sources):
        events = s.events.c
        query = self._latest_notice_events(sources, events.scope_id == scope_id,
                                           events.payload["inbox_item_id"].as_string().in_(item_ids))
        async with self._db.read() as conn:
            return {row["payload"]["inbox_item_id"]: _event(row)
                    for row in (await conn.execute(query)).mappings()}

    async def pauses(self):
        async with self._db.engine.connect() as conn:
            return await self._db.pauses(conn)

    async def prepared_path_in_use(self, path):
        registered = (s.events.c.source == VERSION_SOURCE) & (s.events.c.payload["version_path"].astext == path)
        preparing = (
            (s.events.c.source == PREPARE_SOURCE) & (s.events.c.payload["output"]["path"].astext == path)
            & (s.events.c.attempt_id == s.tasks.c.current_attempt_id) & s.tasks.c.status.in_(_LEASED)
        )
        joined = s.events.outerjoin(s.tasks, s.tasks.c.id == s.events.c.task_id)
        async with self._db.read() as conn:
            return (await conn.execute(select(s.events.c.id).select_from(joined).where(
                registered | preparing,
            ).limit(1))).scalar_one_or_none() is not None

    async def _pause_revision(self, conn, key):
        rows = s.events.c
        query = select(func.max(rows.seq)).where(
            rows.scope_id == CONTROL_SCOPE, rows.source == PAUSE_SOURCE, rows.subject_ref == key)
        return (await conn.execute(query)).scalar_one() or 0

    async def pause_revision(self, key):
        async with self._db.read() as conn:
            return await self._pause_revision(conn, key)

    async def set_pause(self, key, paused, now, *, expected_revision=None, action_id=None,
                        owner=None, subscription_version=None):
        async with self._db.engine.begin() as conn:
            if owner is not None:
                subscription = (await conn.execute(select(s.subscriptions.c.body).where(
                    s.subscriptions.c.id == key.removeprefix("subscription:"),
                    s.subscriptions.c.scope_id == owner.scope_id).with_for_update())).scalar_one_or_none()
                if not subscription or subscription["owner_id"] != owner.actor_id or subscription["status"] == "revoked":
                    raise NotFound("subscription not found")
                if subscription["version"] != subscription_version:
                    raise InvalidTransition("subscription version changed")
            await self._db.lock_model_calls(conn)
            if action_id and (await conn.execute(select(s.events.c.id).where(
                    s.events.c.scope_id == CONTROL_SCOPE, s.events.c.source == PAUSE_SOURCE,
                    s.events.c.source_event_id == action_id))).scalar_one_or_none():
                return
            if expected_revision is not None and expected_revision != await self._pause_revision(conn, key):
                raise InvalidTransition("pause version changed")
            event = pause_event(key, paused, now).model_copy(update={"source_event_id": action_id})
            await self._db.append_event(conn, event)

    async def append(self, event: Event) -> Event:
        async with self._db.engine.begin() as conn:
            return await self._db.append_event(conn, event)

    async def list(
        self,
        scope_id: str,
        task_id: str | None = None,
        after_seq: int = 0,
        limit: int = 100,
        *, source: str | None = None,
    ) -> list[Event]:
        query = select(s.events).where(s.events.c.scope_id == scope_id, s.events.c.seq > after_seq)
        if source is not None:
            query = query.where(s.events.c.source == source)
        if task_id is not None:
            query = query.where(s.events.c.task_id == task_id)
        async with self._db.read() as conn:
            rows = (await conn.execute(query.order_by(s.events.c.seq).limit(limit))).mappings().all()
        return [_event(r) for r in rows]


class PgActionRepository:
    def __init__(self, db: _Db) -> None:
        self._db = db

    async def register(self, action: Action, reserve: Usage | None = None) -> ActionRegistration:
        async with self._db.engine.begin() as conn:
            # Locking the task row orders registrations of one task, so the
            # key lookup, the budget check and the insert see one state.
            await self._db.lock_task(conn, action.task_id)
            existing = (
                await conn.execute(
                    select(s.actions).where(
                        s.actions.c.task_id == action.task_id, s.actions.c.logical_key == action.logical_key
                    )
                )
            ).mappings().first()
            if existing is not None:
                if existing["request_hash"] != action.request_hash:
                    raise ActionConflict("logical_key already used with different arguments", action_id=existing["id"])
                return ActionRegistration(action=_action(existing), created=False)
            budget = None
            if reserve is not None:
                budget = await self._db.reserve(
                    conn, action.task_id, action.attempt_id, action.id, UsageKind.TOOL, reserve, action.created_at
                )
                if not budget.granted:
                    return ActionRegistration(action=None, created=False, budget=budget)
            row = (await conn.execute(s.actions.insert().values(**_action_row(action)).returning(*s.actions.c))).mappings().one()
            return ActionRegistration(action=_action(row), created=True, budget=budget)

    async def get(self, task_id: str, logical_key: str) -> Action | None:
        async with self._db.engine.connect() as conn:
            row = (
                await conn.execute(
                    select(s.actions).where(s.actions.c.task_id == task_id, s.actions.c.logical_key == logical_key)
                )
            ).mappings().first()
        return _action(row) if row is not None else None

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
        values: dict[str, Any] = {"status": status.value, "updated_at": now}
        if result_ref is not None:
            values["result_ref"] = result_ref
        if receipt_ref is not None:
            values["receipt_ref"] = receipt_ref
        if approval_ref is not None:
            values["approval_ref"] = approval_ref
        async with self._db.engine.begin() as conn:
            row = (
                await conn.execute(
                    update(s.actions).where(s.actions.c.id == action_id).values(**values).returning(*s.actions.c)
                )
            ).mappings().first()
        if row is None:
            raise NotFound(f"action {action_id} not found")
        return _action(row)

    async def list_for_task(self, task_id: str) -> list[Action]:
        async with self._db.engine.connect() as conn:
            rows = (
                await conn.execute(
                    select(s.actions).where(s.actions.c.task_id == task_id).order_by(s.actions.c.created_at, s.actions.c.id)
                )
            ).mappings().all()
        return [_action(r) for r in rows]

    async def list_unsettled(self, task_id: str) -> list[Action]:
        async with self._db.engine.connect() as conn:
            rows = (await conn.execute(
                _unsettled_actions(task_id).order_by(s.actions.c.created_at, s.actions.c.id)
            )).mappings()
            return [_action(row) for row in rows]

    async def decide(
        self, scope_id: str, task_id: str, action_id: str, status: ActionStatus, *,
        result_ref: str | None, receipt_ref: str | None, usage: Usage, event: Event, now: datetime, expected_attempt: int,
    ) -> Action | None:
        async with self._db.engine.begin() as conn:
            task = await self._db.lock_task(conn, task_id)
            row = (await conn.execute(select(s.actions).where(
                s.actions.c.id == action_id, s.actions.c.task_id == task_id,
            ).with_for_update())).mappings().first()
            if task.scope_id != scope_id or row is None:
                raise NotFound(f"action {action_id} not found")
            if row["status"] not in (ActionStatus.PLANNED.value, ActionStatus.RUNNING.value, ActionStatus.UNKNOWN.value):
                return None
            if task.status is not TaskStatus.CANCELLED and task.wait_condition is not WaitCondition.RECONCILIATION:
                return None
            statuses = (await conn.execute(select(s.events.c.payload["status"].astext).where(
                s.events.c.task_id == task_id, s.events.c.type == EventType.TOOL_RECONCILE.value,
                s.events.c.payload["action_id"].astext == action_id,
            ).order_by(s.events.c.seq))).scalars()
            attempt = 1 + round_attempts(statuses)
            if expected_attempt != attempt:
                return None
            updated = (await conn.execute(update(s.actions).where(s.actions.c.id == action_id).values(
                status=status.value, updated_at=now, result_ref=func.coalesce(result_ref, s.actions.c.result_ref),
                receipt_ref=func.coalesce(receipt_ref, s.actions.c.receipt_ref),
            ).returning(*s.actions.c))).mappings().one()
            if status in (ActionStatus.SUCCEEDED, ActionStatus.FAILED):
                reservations = (await conn.execute(select(s.usage_reservations).where(
                    s.usage_reservations.c.task_id == task_id, s.usage_reservations.c.granted.is_(True),
                    s.usage_reservations.c.status == ReservationStatus.RESERVED.value,
                    (s.usage_reservations.c.call_id == action_id)
                    | s.usage_reservations.c.call_id.startswith(f"{action_id}.retry-", autoescape=True),
                ).with_for_update())).mappings().all()
                for reservation in reservations:
                    settled = status is ActionStatus.SUCCEEDED
                    await conn.execute(update(s.usage_reservations).where(
                        s.usage_reservations.c.call_id == reservation["call_id"]
                    ).values(status=ReservationStatus.SETTLED.value if settled else ReservationStatus.RELEASED.value,
                             settled=_dump(usage) if settled else reservation["settled"], settled_at=now))
                    if settled:
                        task = task.model_copy(update={"usage": task.usage + usage})
                        await conn.execute(update(s.tasks).where(s.tasks.c.id == task_id).values(
                            usage=_dump(task.usage), updated_at=now,
                        ))
            await self._db.append_event(conn, event.model_copy(update={"payload": {**event.payload, "attempt": attempt}}))
            await self._db.release_reconciliation(conn, task, now)
            return _action(updated)


class PgArtifactRepository:
    def __init__(self, db: _Db) -> None:
        self._db = db

    async def add(self, artifact: Artifact) -> Artifact:
        async with self._db.engine.begin() as conn:
            row = (
                await conn.execute(
                    pg_insert(s.artifacts)
                    .values(**artifact.model_dump())
                    .on_conflict_do_nothing(index_elements=["id"])
                    .returning(*s.artifacts.c)
                )
            ).mappings().first()
        if row is None:
            raise HarnessError(f"artifact id {artifact.id} already exists")
        return _artifact(row)

    async def get(self, scope_id: str, artifact_id: str) -> Artifact:
        async with self._db.engine.connect() as conn:
            row = (
                await conn.execute(
                    select(s.artifacts).where(s.artifacts.c.id == artifact_id, s.artifacts.c.scope_id == scope_id)
                )
            ).mappings().first()
        if row is None:
            raise NotFound(f"artifact {artifact_id} not found")
        return _artifact(row)

    async def list_for_task(self, scope_id: str, task_id: str) -> list[Artifact]:
        async with self._db.engine.connect() as conn:
            rows = (
                await conn.execute(
                    select(s.artifacts)
                    .where(s.artifacts.c.scope_id == scope_id, s.artifacts.c.task_id == task_id)
                    .order_by(s.artifacts.c.created_at, s.artifacts.c.id)
                )
            ).mappings().all()
        return [_artifact(r) for r in rows]


class PgVerificationRepository:
    def __init__(self, db: _Db) -> None:
        self._db = db

    async def add(self, verification: VerificationResult) -> VerificationResult:
        async with self._db.engine.begin() as conn:
            exists = (await conn.execute(select(s.tasks.c.id).where(s.tasks.c.id == verification.task_id))).first()
            if exists is None:
                raise NotFound(f"task {verification.task_id} not found")
            row = verification.model_dump(mode="json")
            row["created_at"] = verification.created_at
            inserted = (
                await conn.execute(
                    pg_insert(s.verifications)
                    .values(**row)
                    .on_conflict_do_nothing(index_elements=["id"])
                    .returning(*s.verifications.c)
                )
            ).mappings().first()
        if inserted is None:
            raise HarnessError(f"verification id {verification.id} already exists")
        return _verification(inserted)

    async def get(self, verification_id: str) -> VerificationResult:
        async with self._db.engine.connect() as conn:
            row = (
                await conn.execute(select(s.verifications).where(s.verifications.c.id == verification_id))
            ).mappings().first()
        if row is None:
            raise NotFound(f"verification {verification_id} not found")
        return _verification(row)

    async def list_for_task(self, task_id: str) -> list[VerificationResult]:
        async with self._db.read() as conn:
            rows = (
                await conn.execute(
                    select(s.verifications)
                    .where(s.verifications.c.task_id == task_id)
                    .order_by(s.verifications.c.created_at, s.verifications.c.id)
                )
            ).mappings().all()
        return [_verification(r) for r in rows]


class PgUsageRepository:
    def __init__(self, db: _Db) -> None:
        self._db = db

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
        async with self._db.engine.begin() as conn:
            return await self._db.reserve(conn, task_id, attempt_id, call_id, kind, amount, now, model_limits=model_limits)

    async def _granted(self, conn: AsyncConnection, call_id: str) -> RowMapping:
        row = (
            await conn.execute(
                select(s.usage_reservations)
                .where(s.usage_reservations.c.call_id == call_id, s.usage_reservations.c.granted.is_(True))
                .with_for_update()
            )
        ).mappings().first()
        if row is None:
            raise NotFound(f"no reservation for call {call_id}")
        return row

    async def settle(self, call_id: str, actual: Usage, now: datetime) -> UsageReservation:
        async with self._db.engine.begin() as conn:
            # Lock the task first (same order as reserve) so settling and
            # reserving on one task never deadlock.
            task_id = (
                await conn.execute(
                    select(s.usage_reservations.c.task_id).where(
                        s.usage_reservations.c.call_id == call_id, s.usage_reservations.c.granted.is_(True)
                    )
                )
            ).scalar()
            if task_id is None:
                raise NotFound(f"no reservation for call {call_id}")
            task = await self._db.lock_task(conn, task_id)
            reservation = await self._granted(conn, call_id)
            if reservation["status"] == ReservationStatus.SETTLED.value:
                return _reservation(reservation)
            if reservation["status"] == ReservationStatus.RELEASED.value:
                raise HarnessError(f"reservation {call_id} was released and cannot be settled")
            await conn.execute(
                update(s.tasks)
                .where(s.tasks.c.id == task_id)
                .values(usage=_dump(task.usage + actual), updated_at=now)
            )
            row = (
                await conn.execute(
                    update(s.usage_reservations)
                    .where(s.usage_reservations.c.call_id == call_id)
                    .values(settled=_dump(actual), status=ReservationStatus.SETTLED.value, settled_at=now)
                    .returning(*s.usage_reservations.c)
                )
            ).mappings().one()
            return _reservation(row)

    async def release(self, call_id: str, now: datetime) -> UsageReservation:
        async with self._db.engine.begin() as conn:
            reservation = await self._granted(conn, call_id)
            if reservation["status"] == ReservationStatus.SETTLED.value:
                raise HarnessError(f"reservation {call_id} is settled and cannot be released")
            if reservation["status"] == ReservationStatus.RELEASED.value:
                return _reservation(reservation)
            row = (
                await conn.execute(
                    update(s.usage_reservations)
                    .where(s.usage_reservations.c.call_id == call_id)
                    .values(status=ReservationStatus.RELEASED.value, settled_at=now)
                    .returning(*s.usage_reservations.c)
                )
            ).mappings().one()
            return _reservation(row)

    async def model_call_ids(self, scope_id: str, task_id: str) -> list[str]:
        ledger = s.usage_reservations
        query = select(ledger.c.call_id).select_from(s.tasks.outerjoin(
            ledger, (ledger.c.task_id == s.tasks.c.id) & (ledger.c.kind == UsageKind.MODEL.value),
        )).where(s.tasks.c.id == task_id, s.tasks.c.scope_id == scope_id)
        async with self._db.read() as conn:
            keys = (await conn.execute(query)).scalars().all()
        if not keys:
            raise NotFound(f"task {task_id} not found")
        return [key for key in keys if key is not None]

    async def open_reservations(self, task_id: str) -> list[UsageReservation]:
        async with self._db.engine.connect() as conn:
            rows = (
                await conn.execute(
                    select(s.usage_reservations)
                    .where(
                        s.usage_reservations.c.task_id == task_id,
                        s.usage_reservations.c.status == ReservationStatus.RESERVED.value,
                        s.usage_reservations.c.granted.is_(True),
                    )
                    .order_by(s.usage_reservations.c.created_at, s.usage_reservations.c.call_id)
                )
            ).mappings().all()
        return [_reservation(r) for r in rows]


class PgRepositories(Repositories):
    """All six repositories over one async engine.

    ``engine`` is owned by the caller (``from_dsn`` creates one); call
    ``close()`` when done. Tables must exist: run the migrations first
    (``python -m harness.storage.migrate upgrade``).
    """

    def __init__(self, engine: AsyncEngine, *, with_dialogue: bool = True) -> None:
        db = _Db(engine, with_dialogue=with_dialogue)
        from .postgres_approvals import PgApprovalRepository
        from .postgres_proactive import PgSubscriptionRepository
        from .postgres_delivery import PgDeliveryRepository
        from .postgres_suggestions import PgSuggestionRepository
        from .dialogue import DialogueRepository
        from .dialogue_sessions import PgDialogue
        task_repo = PgTaskRepository(db)
        super().__init__(
            tasks=task_repo, dialogue=DialogueRepository(PgDialogue(db, task_repo)) if with_dialogue else None,
            events=PgEventRepository(db),
            actions=PgActionRepository(db),
            artifacts=PgArtifactRepository(db),
            verifications=PgVerificationRepository(db),
            usage=PgUsageRepository(db),
            subscriptions=PgSubscriptionRepository(db),
            delivery=PgDeliveryRepository(db),
            memories=PgMemoryStore(db),
            approvals=PgApprovalRepository(db),
        )
        object.__setattr__(self, "suggestions", PgSuggestionRepository(db))
        object.__setattr__(self, "engine", engine)

    @classmethod
    def from_dsn(cls, dsn: str, *, with_dialogue: bool = True, **engine_kwargs: Any) -> PgRepositories:
        engine_kwargs.setdefault("pool_pre_ping", True)
        return cls(create_async_engine(async_url(dsn), **engine_kwargs), with_dialogue=with_dialogue)

    async def check_ready(self) -> None:
        """Require a reachable, migrated database without changing its schema."""
        async with self.engine.connect() as conn:
            await conn.execute(select(s.tasks.c.id).union_all(
                select(s.subscriptions.c.id), select(s.subscription_events.c.event_id),
                select(s.inbox_items.c.id), select(s.delivery_counters.c.dedup_key),
                select(s.memories.c.id), select(s.approvals.c.id), select(s.suggestions.c.id),
                *([
                    select(s.dialogue_data_workflows.c.id),
                    select(s.web_watch_rules.c.id), select(s.web_watch_changes.c.id),
                    select(s.scheduled_task_rules.c.id), select(s.scheduled_task_runs.c.id),
                    select(s.research_runs.c.id), select(s.research_run_exports.c.id),
                    select(s.research_evaluation_runs.c.id),
                    select(s.research_formal_evaluation_runs.c.id),
                    select(s.dialogue_profiles.c.actor_id).where(s.dialogue_profiles.c.model_envelope.is_(None),
                                                                 s.dialogue_profiles.c.feishu_envelope.is_(None)),
                ] if self.dialogue is not None else []),
            ).limit(0))

    async def close(self) -> None:
        await self.engine.dispose()


__all__ = ["PgRepositories", "async_url"]
