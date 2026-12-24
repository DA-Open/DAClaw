"""Shared types for the DaraOS harness runtime.

Every harness module (tasks, context, runtime, tools, results, delivery,
storage) takes its data shapes from this file, so a field change here is a
change for all of them.

Names follow the spec "Harness 架构与开发说明" (2026-11-10), sections 3 and
5.2. Fields the spec does not list are marked "DaraOS addition" with the
reason; most come from review comments on that spec.
"""

from __future__ import annotations

import hashlib
import json
import re
import uuid
from collections.abc import Mapping
from datetime import datetime, timezone
from enum import StrEnum
from typing import Any, Literal, cast

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StrictBool, model_serializer, model_validator

# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex}"


def _json_default(value: Any) -> Any:
    if isinstance(value, BaseModel):
        return value.model_dump(mode="json")
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, (set, frozenset)):
        return sorted(value)
    raise TypeError(f"not JSON serialisable: {type(value).__name__}")


def canonical_json(value: Any) -> str:
    """Stable JSON: sorted keys, no whitespace, UTF-8 kept as is."""
    return json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        default=_json_default,
    )


def canonical_hash(value: Any) -> str:
    """request_hash for task requests and tool arguments (spec 3.2, 6.2)."""
    digest = hashlib.sha256(canonical_json(value).encode("utf-8")).hexdigest()
    return f"sha256:{digest}"


_VERSIONED_REF = re.compile(r"^[a-z][a-z0-9_.-]*@[A-Za-z0-9_.-]+$")


def split_versioned_ref(ref: str) -> tuple[str, str]:
    """'document_draft@1' -> ('document_draft', '1')."""
    if not _VERSIONED_REF.match(ref):
        raise ValueError(f"expected '<name>@<version>', got {ref!r}")
    name, version = ref.split("@", 1)
    return name, version


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", validate_assignment=True)


# ---------------------------------------------------------------------------
# enums
# ---------------------------------------------------------------------------


class AgentRole(StrEnum):
    MAIN = "main"
    PROACTIVE = "proactive"


class RunLane(StrEnum):
    FOREGROUND = "foreground"
    BACKGROUND = "background"


class TriggerType(StrEnum):
    USER = "user"
    EVENT = "event"
    SCHEDULE = "schedule"


class TaskStatus(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    WAITING = "waiting"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLING = "cancelling"
    CANCELLED = "cancelled"

    @property
    def terminal(self) -> bool:
        return self in _TERMINAL


_TERMINAL = frozenset({TaskStatus.SUCCEEDED, TaskStatus.FAILED, TaskStatus.CANCELLED})


class WaitCondition(StrEnum):
    INPUT = "input"
    APPROVAL = "approval"
    DEPENDENCY = "dependency"
    RECONCILIATION = "reconciliation"


class ToolStatus(StrEnum):
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    DENIED = "denied"
    NEEDS_APPROVAL = "needs_approval"
    UNKNOWN = "unknown"


class ActionStatus(StrEnum):
    PLANNED = "planned"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    UNKNOWN = "unknown"
    # A tool with outside side effects, registered and waiting for a human
    # decision; nothing has been executed yet.
    NEEDS_APPROVAL = "needs_approval"


class VerificationStatus(StrEnum):
    PASSED = "passed"
    FAILED = "failed"
    INCONCLUSIVE = "inconclusive"


class StepKind(StrEnum):
    TOOL_CALLS = "tool_calls"
    CANDIDATE_RESULT = "candidate_result"


class EventType(StrEnum):
    TASK_CREATED = "task_created"
    TASK_STATUS_CHANGED = "task_status_changed"
    TOOL_ACTION = "tool_action"
    TOOL_RECONCILE = "tool_reconcile"
    VERIFICATION_RECORDED = "verification_recorded"
    RECOMPUTE_RECORDED = "recompute_recorded"
    BACKGROUND_RESULT_READY = "background_result_ready"
    INBOX_CHANGED = "inbox_changed"
    EXTERNAL = "external"
    # DaraOS additions, see ModelCallRecord and BudgetReminderRecord
    MODEL_CALL = "model_call"
    BUDGET_REMINDER = "budget_reminder"
    CONTEXT_BUILT = "context_built"
    APPROVAL_REQUESTED = "approval_requested"
    APPROVAL_DECIDED = "approval_decided"
    RUNTIME_CONTROL_CHANGED = "runtime_control_changed"


class ErrorCode(StrEnum):
    INVALID_REQUEST = "invalid_request"
    UNAUTHENTICATED = "unauthenticated"
    FORBIDDEN = "forbidden"
    NOT_FOUND = "not_found"
    IDEMPOTENCY_CONFLICT = "idempotency_conflict"
    VERSION_CONFLICT = "version_conflict"
    LIMITS_EXCEEDED = "limits_exceeded"
    PARSER_OOM = "parser_oom"
    BUDGET_EXHAUSTED = "budget_exhausted"
    DEADLINE_EXCEEDED = "deadline_exceeded"
    VERIFICATION_FAILED = "verification_failed"
    TOOL_ERROR = "tool_error"
    MODEL_ERROR = "model_error"
    LEASE_LOST = "lease_lost"
    INVALID_TRANSITION = "invalid_transition"
    CANCELLED = "cancelled"
    INTERNAL = "internal"


class UsageKind(StrEnum):
    MODEL = "model"
    TOOL = "tool"


class ReservationStatus(StrEnum):
    RESERVED = "reserved"
    SETTLED = "settled"
    RELEASED = "released"


class SubscriptionStatus(StrEnum):
    ACTIVE = "active"
    PAUSED = "paused"
    REVOKED = "revoked"
    EXPIRED = "expired"


class NoticeOutcome(StrEnum):
    # We just reserved this notice.
    RESERVED = "reserved"
    # Another path (another channel, or Main's incidental mention) already
    # reserved it; nothing further is sent for this dedup key.
    ALREADY_RESERVED = "already_reserved"
    # Policy said no: quiet hours, quota, expiry or a false claim.
    SUPPRESSED = "suppressed"


class ProactivityLevel(StrEnum):
    """How willing a subscription is to speak up (spec: 主动程度)."""

    QUIET = "quiet"
    NORMAL = "normal"
    EAGER = "eager"


class OutboxStatus(StrEnum):
    PENDING = "pending"
    SENDING = "sending"
    SENT = "sent"
    FAILED = "failed"
    # The channel may have delivered it; needs reconciliation, not a blind retry.
    UNKNOWN = "unknown"
    CANCELLED = "cancelled"


class DeliveryStatus(StrEnum):
    DELIVERED = "delivered"
    FAILED = "failed"
    UNKNOWN = "unknown"
    SUPPRESSED = "suppressed"


class ApprovalDecision(StrEnum):
    APPROVE = "approve"
    REJECT = "reject"


class MemoryKind(StrEnum):
    FACT = "fact"
    PREFERENCE = "preference"
    RESULT = "result"
    ANALYSIS = "analysis"
    EPISODE = "episode"


class MemoryStatus(StrEnum):
    # What the user said, or a model inference that must not be trusted as fact.
    CONFIRMED = "confirmed"
    CANDIDATE = "candidate"


# ---------------------------------------------------------------------------
# errors
# ---------------------------------------------------------------------------


class HarnessError(Exception):
    code: ErrorCode = ErrorCode.INTERNAL
    retryable: bool = False

    def __init__(self, message: str, **details: Any) -> None:
        super().__init__(message)
        self.message = message
        self.details = details


class ApprovalConflict(HarnessError):
    """A decision for this (action, arguments) already exists."""


class InvalidTransition(HarnessError):
    code = ErrorCode.INVALID_TRANSITION


class InvalidRequest(HarnessError):
    code = ErrorCode.INVALID_REQUEST


class VersionConflict(HarnessError):
    code = ErrorCode.VERSION_CONFLICT


class FeedbackConflict(VersionConflict):
    def __init__(self, current: dict[str, Any]) -> None:
        super().__init__("feedback version has changed", current=current)
        self.current = current


class IdempotencyConflict(HarnessError):
    """Same idempotency key, different request content (HTTP 409)."""

    code = ErrorCode.IDEMPOTENCY_CONFLICT


class ActionConflict(HarnessError):
    """Same (task_id, logical_key), different arguments (spec 6.2 step 1)."""

    code = ErrorCode.IDEMPOTENCY_CONFLICT


class StaleLease(HarnessError):
    """The caller no longer holds the task's lease (spec 3.2, 4.4)."""

    code = ErrorCode.LEASE_LOST


class NotFound(HarnessError):
    code = ErrorCode.NOT_FOUND


class VerificationRequired(HarnessError):
    """A task cannot become succeeded without a passed verification."""

    code = ErrorCode.VERIFICATION_FAILED


class LimitsExceeded(HarnessError):
    """Requested limits are above the deployment caps (HTTP 400)."""

    code = ErrorCode.LIMITS_EXCEEDED


# ---------------------------------------------------------------------------
# task state machine (spec 4.3)
# ---------------------------------------------------------------------------

TASK_TRANSITIONS: dict[TaskStatus, frozenset[TaskStatus]] = {
    TaskStatus.QUEUED: frozenset({TaskStatus.RUNNING, TaskStatus.CANCELLED}),
    TaskStatus.RUNNING: frozenset(
        {
            TaskStatus.SUCCEEDED,
            TaskStatus.QUEUED,  # only when a safe retry is allowed
            TaskStatus.WAITING,
            TaskStatus.FAILED,
            TaskStatus.CANCELLING,
        }
    ),
    TaskStatus.WAITING: frozenset({TaskStatus.QUEUED, TaskStatus.CANCELLED}),
    TaskStatus.CANCELLING: frozenset({TaskStatus.CANCELLED}),
    TaskStatus.SUCCEEDED: frozenset(),
    TaskStatus.FAILED: frozenset(),
    TaskStatus.CANCELLED: frozenset(),
}


def can_transition(current: TaskStatus, target: TaskStatus) -> bool:
    return target in TASK_TRANSITIONS[current]


def assert_transition(current: TaskStatus, target: TaskStatus) -> None:
    if not can_transition(current, target):
        raise InvalidTransition(
            f"task cannot move from {current} to {target}",
            current=str(current),
            target=str(target),
        )


# ---------------------------------------------------------------------------
# budget
# ---------------------------------------------------------------------------


class Limits(_Model):
    """Per-task limits. Spec column `tasks.budget`, API field `limits`.

    Defaults are the example values from spec 5.1. All four accumulate over
    the whole task; a new attempt does not reset them (spec 6.2).
    """

    timeout_sec: int = Field(1800, gt=0)
    max_model_calls: int = Field(20, gt=0)
    max_tool_calls: int = Field(50, gt=0)
    max_total_tokens: int = Field(100_000, gt=0)


class Usage(_Model):
    model_calls: int = Field(0, ge=0)
    tool_calls: int = Field(0, ge=0)
    input_tokens: int = Field(0, ge=0)
    output_tokens: int = Field(0, ge=0)

    @property
    def total_tokens(self) -> int:
        return self.input_tokens + self.output_tokens

    def __add__(self, other: Usage) -> Usage:
        return Usage(
            model_calls=self.model_calls + other.model_calls,
            tool_calls=self.tool_calls + other.tool_calls,
            input_tokens=self.input_tokens + other.input_tokens,
            output_tokens=self.output_tokens + other.output_tokens,
        )

    def exceeded(self, limits: Limits) -> list[str]:
        """Names of the count limits this usage is above."""
        over = []
        if self.model_calls > limits.max_model_calls:
            over.append("max_model_calls")
        if self.tool_calls > limits.max_tool_calls:
            over.append("max_tool_calls")
        if self.total_tokens > limits.max_total_tokens:
            over.append("max_total_tokens")
        return over


class RemainingBudget(_Model):
    """`ContextBundle.remaining_budget` (spec 5.2).

    `fraction` is the tightest of the four ratios, from 1.0 (nothing used) to
    0.0 (one limit used up). The budget reminder picks its tier from it.
    """

    model_calls: int
    tool_calls: int
    total_tokens: int
    seconds: float
    fraction: float = Field(ge=0.0, le=1.0)

    @classmethod
    def compute(cls, limits: Limits, usage: Usage, elapsed_sec: float) -> RemainingBudget:
        model_calls = max(limits.max_model_calls - usage.model_calls, 0)
        tool_calls = max(limits.max_tool_calls - usage.tool_calls, 0)
        tokens = max(limits.max_total_tokens - usage.total_tokens, 0)
        seconds = max(limits.timeout_sec - elapsed_sec, 0.0)
        fraction = min(
            model_calls / limits.max_model_calls,
            tool_calls / limits.max_tool_calls,
            tokens / limits.max_total_tokens,
            seconds / limits.timeout_sec,
        )
        return cls(
            model_calls=model_calls,
            tool_calls=tool_calls,
            total_tokens=tokens,
            seconds=seconds,
            fraction=fraction,
        )

    @classmethod
    def for_task(cls, task: Task, now: datetime) -> RemainingBudget:
        """Remaining budget of a task at ``now``, from its settled usage.

        Time counts from the first claim: ``deadline`` is set then and kept
        for every later attempt. Before the first claim the whole timeout is
        left. Open reservations are not subtracted here; one that does not fit
        is refused by ``UsageRepository.reserve``.
        """
        if task.deadline is None:
            elapsed = 0.0
        else:
            elapsed = task.limits.timeout_sec - (task.deadline - now).total_seconds()
        return cls.compute(task.limits, task.usage, max(elapsed, 0.0))


class UsageReservation(_Model):
    """One reserved-then-settled charge, keyed by call_id (spec 6.2).

    DaraOS addition: the spec asks for idempotent accounting per call ID but
    does not name a table; this is the row of `usage_records`.
    """

    call_id: str
    task_id: str
    attempt_id: str
    kind: UsageKind
    reserved: Usage
    settled: Usage | None = None
    status: ReservationStatus = ReservationStatus.RESERVED
    created_at: datetime = Field(default_factory=utcnow)
    settled_at: datetime | None = None


class ReservationResult(_Model):
    granted: bool
    reservation: UsageReservation | None = None
    exceeded: list[str] = Field(default_factory=list)


# ---------------------------------------------------------------------------
# identity and requests
# ---------------------------------------------------------------------------


class Actor(_Model):
    """Who is acting, taken from authentication, never from the request body."""

    actor_id: str = Field(min_length=1)
    scope_id: str = Field(min_length=1)

    @property
    def account_id(self) -> str:
        """Public account identifier used by the workspace and per-account settings."""
        return hashlib.sha256(self.model_dump_json().encode()).hexdigest()


class CheckSpec(BaseModel):
    """One acceptance check, e.g. {"id": "required_sections", "sections": [...]}.

    Extra keys are the checker's parameters, so they are allowed here.
    """

    model_config = ConfigDict(extra="allow")

    id: str = Field(min_length=1)


class Acceptance(_Model):
    """Fixed when the task starts (spec 6.3)."""

    required_artifacts: list[str] = Field(default_factory=list)
    checks: list[CheckSpec] = Field(default_factory=list)
    required_actions: list[str] = Field(default_factory=list)


class TaskRequest(_Model):
    """What a caller may ask for (POST /tasks body plus Idempotency-Key).

    Role, lane and trigger are deliberately absent: they come from TaskOrigin,
    which only trusted entry points build (spec 3.1).
    """

    request_key: str = Field(min_length=1, max_length=200)
    goal: str = Field(min_length=1)
    input_refs: list[str] = Field(default_factory=list)
    capability_ref: str
    acceptance: Acceptance = Field(default_factory=Acceptance)
    limits: Limits = Field(default_factory=Limits)
    prefer_background: bool = False
    conversation_id: str | None = None
    subject_ref: str | None = None
    source_task_id: str | None = None

    @model_validator(mode="after")
    def _check_refs(self) -> TaskRequest:
        split_versioned_ref(self.capability_ref)
        return self

    def request_hash(self) -> str:
        return canonical_hash(self.model_dump(mode="json", exclude={"request_key"}))


def _check_role_fields(
    role: AgentRole, lane: RunLane, subscription_id: str | None, profile_ref: str
) -> None:
    profile_role, _ = split_versioned_ref(profile_ref)
    if profile_role != role:
        raise ValueError(f"agent_profile_ref {profile_ref!r} does not match role {role}")
    if role is AgentRole.PROACTIVE:
        if lane is not RunLane.BACKGROUND:
            raise ValueError("proactive tasks run only on the background lane")
        if not subscription_id:
            raise ValueError("proactive tasks need a subscription_id")


class TaskOrigin(_Model):
    """Set by trusted code: the API entry (always main) or ProactiveController."""

    agent_role: AgentRole
    agent_profile_ref: str
    run_lane: RunLane
    trigger_type: TriggerType
    trigger_ref: str | None = None
    subscription_id: str | None = None
    priority: int = 0

    @model_validator(mode="after")
    def _check(self) -> TaskOrigin:
        _check_role_fields(self.agent_role, self.run_lane, self.subscription_id, self.agent_profile_ref)
        return self


class TaskError(_Model):
    code: ErrorCode
    message: str
    retryable: bool = False


# ---------------------------------------------------------------------------
# tasks and attempts (spec 3, 3.1)
# ---------------------------------------------------------------------------


class Task(_Model):
    id: str
    scope_id: str
    actor_id: str
    request_key: str
    request_hash: str
    goal: str
    input_refs: list[str] = Field(default_factory=list)
    capability_ref: str
    acceptance: Acceptance = Field(default_factory=Acceptance)
    limits: Limits = Field(default_factory=Limits)
    usage: Usage = Field(default_factory=Usage)
    status: TaskStatus = TaskStatus.QUEUED
    wait_condition: WaitCondition | None = None
    priority: int = 0
    deadline: datetime | None = None
    result_ref: str | None = None
    checkpoint_ref: str | None = None
    error: TaskError | None = None
    version: int = Field(1, ge=1)
    # DaraOS addition: the current lease generation and attempt, copied from
    # attempts, so a stale worker is rejected by checking one row.
    lease_epoch: int = Field(0, ge=0)
    current_attempt_id: str | None = None
    cancel_requested_at: datetime | None = None
    cancel_reason: str | None = None

    agent_role: AgentRole
    agent_profile_ref: str
    run_lane: RunLane
    trigger_type: TriggerType
    trigger_ref: str | None = None
    subscription_id: str | None = None
    conversation_id: str | None = None
    subject_ref: str | None = None
    source_task_id: str | None = None
    result_expires_at: datetime | None = None

    created_at: datetime = Field(default_factory=utcnow)
    updated_at: datetime = Field(default_factory=utcnow)

    @model_validator(mode="after")
    def _check(self) -> Task:
        _check_role_fields(self.agent_role, self.run_lane, self.subscription_id, self.agent_profile_ref)
        split_versioned_ref(self.capability_ref)
        if (self.status is TaskStatus.WAITING) != (self.wait_condition is not None):
            raise ValueError("wait_condition is set exactly when status is waiting")
        return self

    @classmethod
    def new(
        cls,
        request: TaskRequest,
        actor: Actor,
        origin: TaskOrigin,
        *,
        now: datetime | None = None,
    ) -> Task:
        now = now or utcnow()
        return cls(
            id=new_id("task"),
            scope_id=actor.scope_id,
            actor_id=actor.actor_id,
            request_key=request.request_key,
            request_hash=request.request_hash(),
            goal=request.goal,
            input_refs=list(request.input_refs),
            capability_ref=request.capability_ref,
            acceptance=request.acceptance,
            limits=request.limits,
            priority=origin.priority,
            agent_role=origin.agent_role,
            agent_profile_ref=origin.agent_profile_ref,
            run_lane=origin.run_lane,
            trigger_type=origin.trigger_type,
            trigger_ref=origin.trigger_ref,
            subscription_id=origin.subscription_id,
            conversation_id=request.conversation_id,
            subject_ref=request.subject_ref,
            source_task_id=request.source_task_id,
            created_at=now,
            updated_at=now,
        )


class TaskRef(_Model):
    """Short task handle: the POST /tasks 202 body, ProactiveController output."""

    task_id: str
    agent_role: AgentRole
    run_lane: RunLane
    status: TaskStatus

    @classmethod
    def of(cls, task: Task) -> TaskRef:
        return cls(
            task_id=task.id,
            agent_role=task.agent_role,
            run_lane=task.run_lane,
            status=task.status,
        )


class Attempt(_Model):
    id: str
    task_id: str
    worker_id: str
    lease_epoch: int = Field(ge=1)
    lease_expires_at: datetime
    heartbeat_at: datetime
    started_at: datetime
    ended_at: datetime | None = None
    agent_profile_version: str | None = None
    model_version: str | None = None
    capability_version: str | None = None
    context_ref: str | None = None
    exit_reason: str | None = None


class AttemptLease(_Model):
    task_id: str
    attempt_id: str
    scope_id: str
    worker_id: str
    lease_epoch: int = Field(ge=1)
    lease_expires_at: datetime
    deadline: datetime | None = None


class ExecutionContext(_Model):
    """What ToolGateway needs to authorise a call. Credentials are not here."""

    lease: AttemptLease
    actor: Actor
    agent_role: AgentRole
    run_lane: RunLane
    grant_refs: list[str] = Field(default_factory=list)


class Checkpoint(_Model):
    """Business checkpoint (spec 4.4)."""

    stage: str
    step_id: str
    completed_action_ids: list[str] = Field(default_factory=list)
    artifact_refs: list[str] = Field(default_factory=list)
    pending_action_ids: list[str] = Field(default_factory=list)
    pending_calls: list[ToolCall] = Field(default_factory=list)
    environment_ref: str | None = None
    created_at: datetime = Field(default_factory=utcnow)


# ---------------------------------------------------------------------------
# events (spec 3)
# ---------------------------------------------------------------------------


class Event(_Model):
    id: str = Field(default_factory=lambda: new_id("evt"))
    # Assigned by the repository, increasing; SSE uses it as Last-Event-ID.
    seq: int = 0
    scope_id: str
    task_id: str | None = None
    attempt_id: str | None = None
    type: EventType
    source: str = "harness"
    source_event_id: str | None = None
    subject_ref: str | None = None
    # Small JSON only (a status change, a reminder). Large content goes to
    # ArtifactStore and is referenced by payload_ref.
    payload: dict[str, Any] = Field(default_factory=dict)
    payload_ref: str | None = None
    occurred_at: datetime = Field(default_factory=utcnow)
    received_at: datetime = Field(default_factory=utcnow)
    processed_at: datetime | None = None


ModelUsageProtocol = Literal["openai_chat", "openai_responses", "anthropic_messages"]
ModelBudgetSource = Literal["adapter_usage", "reserved_on_no_response", "reserved_on_missing_usage", "released", "unknown"]
ModelCallErrorClass = Literal["model_error", "adapter_error"]

_NATIVE_USAGE_FIELDS: dict[ModelUsageProtocol, tuple[str, ...]] = {
    "openai_chat": (
        "prompt_tokens", "completion_tokens", "prompt_tokens_details.cached_tokens",
        "completion_tokens_details.reasoning_tokens",
    ),
    "openai_responses": (
        "input_tokens", "output_tokens", "input_tokens_details.cached_tokens",
        "output_tokens_details.reasoning_tokens",
    ),
    "anthropic_messages": (
        "input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens",
    ),
}


class NativeUsageField(_Model):
    status: Literal["reported", "absent", "invalid"]
    value: int | None = Field(default=None, strict=True, ge=0, exclude_if=lambda value: value is None)
    reason: Literal["null", "not_integer", "negative", "not_object"] | None = Field(
        default=None, exclude_if=lambda reason: reason is None
    )

    @model_validator(mode="after")
    def _check_state(self) -> NativeUsageField:
        if (self.status == "reported") != (self.value is not None):
            raise ValueError("only reported usage has a value")
        if (self.status == "invalid") != (self.reason is not None):
            raise ValueError("only invalid usage has a reason")
        return self


class ModelNativeUsage(_Model):
    """Whitelisted native counters, with no inference from the budget charge."""

    status: Literal["unknown", "observed"] = "unknown"
    protocol: ModelUsageProtocol | None = None
    fields: dict[str, NativeUsageField] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _check_fields(self) -> ModelNativeUsage:
        if self.status == "unknown" and self.fields:
            raise ValueError("unknown usage cannot contain observed fields")
        if self.status == "observed" and self.protocol is None:
            raise ValueError("observed usage needs a known protocol")
        if self.protocol is not None and self.fields.keys() - set(_NATIVE_USAGE_FIELDS[self.protocol]):
            raise ValueError("unsupported native usage fields")
        return self

    @classmethod
    def from_report(
        cls, protocol: str | None, usage: Mapping[str, object] | None
    ) -> ModelNativeUsage:
        if protocol not in _NATIVE_USAGE_FIELDS:
            return cls()
        known_protocol = cast(ModelUsageProtocol, protocol)
        if usage is None:
            return cls(protocol=known_protocol)
        fields = {path: _native_usage_field(usage, path) for path in _NATIVE_USAGE_FIELDS[known_protocol]}
        return cls(status="observed", protocol=known_protocol, fields=fields)


def _native_usage_field(usage: Mapping[str, object], path: str) -> NativeUsageField:
    key, _, subkey = path.partition(".")
    if key not in usage:
        return NativeUsageField(status="absent")
    value = usage[key]
    if value is None:
        return NativeUsageField(status="invalid", reason="null")
    if subkey:
        if not isinstance(value, Mapping):
            return NativeUsageField(status="invalid", reason="not_object")
        if subkey not in value:
            return NativeUsageField(status="absent")
        value = value[subkey]
    if value is None:
        return NativeUsageField(status="invalid", reason="null")
    if type(value) is not int:
        return NativeUsageField(status="invalid", reason="not_integer")
    if value < 0:
        return NativeUsageField(status="invalid", reason="negative")
    return NativeUsageField(status="reported", value=value)


class ModelLogicalMeasurement(_Model):
    started_at: AwareDatetime
    duration_ms: int = Field(ge=0)
    outcome: Literal["succeeded", "failed"]
    error_class: ModelCallErrorClass | None = None


class ModelBudgetMeasurement(_Model):
    status: ReservationStatus
    source: ModelBudgetSource
    reserved: Usage
    settled: Usage | None


class ModelCallEstimate(_Model):
    source: Literal["context_sizes"] = "context_sizes"
    context_input_tokens: int = Field(ge=0)
    image_input_allowance: int = Field(ge=0)
    # The current adapter result carries only the legacy aggregate Usage.
    adapter_estimate: Literal["unknown"] = "unknown"


class ModelAttemptMeasurement(_Model):
    attempt: int = Field(ge=1)
    dispatched_at: AwareDatetime
    response_status: int | None = Field(default=None, ge=100, le=599)
    headers_latency_ms: int | None = Field(default=None, ge=0)
    request_id: str | None = Field(default=None, pattern=r"^[0-9a-f]{32}$")
    elapsed_ms: int | None = Field(default=None, ge=0)
    stream_error: Literal["timeout", "http_error"] | None = None
    native_usage: ModelNativeUsage | None = Field(default=None, exclude_if=lambda usage: usage is None)


class ModelTransportMeasurement(_Model):
    status: Literal["observed", "opaque", "unknown"]
    kind: Literal["sdk", "personal"]
    dispatch_count_lower_bound: int | None = Field(ge=0)
    attempts: list[ModelAttemptMeasurement]
    details_truncated: bool = False
    route: str | None = Field(default=None, pattern=r"^[0-9a-f]{32}$")
    auth_owner: str = Field(pattern=r"^[0-9a-f]{32}$")


class ModelCallMeasurement(_Model):
    version: Literal[1] = 1
    coverage: Literal["runner_next_step"] = "runner_next_step"
    logical: ModelLogicalMeasurement
    budget: ModelBudgetMeasurement
    estimate: ModelCallEstimate
    native_usage: ModelNativeUsage
    transport: Literal["unknown"] | ModelTransportMeasurement = "unknown"
    native_usage_attribution: Literal["terminal_attempt", "logical_final_unattributed", "unknown"] | None = Field(
        default=None, exclude_if=lambda attribution: attribution is None
    )


class ModelCallMeasurementGap(_Model):
    version: Literal[1] = 1
    coverage: Literal["runner_next_step"] = "runner_next_step"
    diagnostic_gap: Literal["measurement_unavailable"]


class ModelCallRecord(_Model):
    """Payload of a `model_call` event.

    DaraOS addition (review comment 9): with the exact model input and output
    stored per call, a trajectory can be exported and turned into training
    data later without changing the tables.
    """

    call_id: str
    model: str
    input_ref: str
    output_ref: str
    usage: Usage
    # Mark conservative charges even if optional call telemetry is disabled.
    usage_source: Literal["reserved_on_missing_usage"] | None = Field(default=None, exclude_if=lambda v: v is None)
    step_kind: StepKind | None = None
    latency_ms: int | None = None
    measurement: ModelCallMeasurement | ModelCallMeasurementGap | None = Field(
        default=None, exclude_if=lambda measurement: measurement is None
    )


class ContextSection(_Model):
    """Size of one part of a model input (see runtime/context_sizes.py)."""

    name: str
    items: int = Field(ge=0)
    chars: int = Field(ge=0)
    est_tokens: int = Field(ge=0)


class ContextSizes(_Model):
    """A model input broken down by section. ``est_tokens`` is the same
    estimate the budget reservation uses, so it can be compared with the
    real usage in the matching ``model_call`` event."""

    sections: list[ContextSection] = Field(default_factory=list)
    total_chars: int = Field(0, ge=0)
    est_tokens: int = Field(0, ge=0)


class FeatureFlags(_Model):
    model_config = ConfigDict(frozen=True)

    silent_digest: StrictBool = False
    guided_actions: StrictBool = False
    pattern_in_observation: StrictBool = False
    main_preferences_in_context: StrictBool = False
    main_memory_lookup: StrictBool = False
    analysis_method_reuse: StrictBool = Field(default=False, exclude_if=lambda value: not value)
    local_devices: StrictBool = Field(default=False, exclude_if=lambda value: not value)
    workspace_evidence: StrictBool = Field(default=False, exclude_if=lambda value: not value)
    workspace_wait: StrictBool = Field(default=False, exclude_if=lambda value: not value)
    table_sync: StrictBool = Field(default=False, exclude_if=lambda value: not value)
    device_fixed_jobs: StrictBool = Field(default=False, exclude_if=lambda value: not value)
    workspace_pages: StrictBool = Field(default=False, exclude_if=lambda value: not value)
    workspace_multi_source: StrictBool = Field(default=False, exclude_if=lambda value: not value)
    dialogue_recovery: StrictBool = Field(default=False, exclude_if=lambda value: not value)
    device_export: StrictBool = Field(default=False, exclude_if=lambda value: not value)
    device_revision: StrictBool = Field(default=False, exclude_if=lambda value: not value)


class ContextBuiltRecord(_Model):
    """Payload of a `context_built` event: what one model call was sent.

    DaraOS addition (review of #12): with per-section sizes in the events,
    "why did this call cost so much" is answered without loading the stored
    input. One event per model call, written just before it.
    """

    call_id: str
    wrap_up: bool = False
    sizes: ContextSizes
    features: FeatureFlags = Field(default_factory=FeatureFlags)


class BudgetReminderRecord(_Model):
    """Payload of a `budget_reminder` event (DaraOS addition, review comment 6)."""

    tier: str
    text: str
    remaining: RemainingBudget


# ---------------------------------------------------------------------------
# tools and actions (spec 3, 5.2, 6.2)
# ---------------------------------------------------------------------------


class ToolSpec(_Model):
    """Declared once per tool (spec 7 step 2)."""

    name: str = Field(min_length=1)
    description: str
    input_schema: dict[str, Any] = Field(default_factory=dict)
    output_schema: dict[str, Any] | None = None
    read_only: bool
    side_effects: bool
    idempotent: bool = False
    supports_reconcile: bool = False

    @model_validator(mode="after")
    def _check(self) -> ToolSpec:
        if self.read_only and self.side_effects:
            raise ValueError("a read-only tool cannot have side effects")
        return self


class ToolCall(_Model):
    """A tool request. The model proposes tool and args only; the Runner sets
    logical_key from the durable step ID (spec 5.2)."""

    tool: str = Field(min_length=1)
    args: dict[str, Any] = Field(default_factory=dict)
    logical_key: str | None = None
    # Provider-side tool call ID, kept so the adapter can pair results.
    native_call_id: str | None = None

    def request_hash(self) -> str:
        return canonical_hash({"tool": self.tool, "args": self.args})


class ToolOutcome(_Model):
    # None when the call was refused before it was registered.
    action_id: str | None = None
    status: ToolStatus
    summary: str = ""
    artifact_refs: list[str] = Field(default_factory=list)
    receipt_ref: str | None = None
    error: TaskError | None = None


class Action(_Model):
    id: str = Field(default_factory=lambda: new_id("act"))
    task_id: str
    attempt_id: str
    logical_key: str
    tool: str
    request_hash: str
    args_ref: str | None = None
    # DaraOS addition (review comment 7): read-only calls can be replayed by
    # the Verifier to check that numbers in a conclusion match the source.
    read_only: bool
    grant_ref: str | None = None
    approval_ref: str | None = None
    status: ActionStatus = ActionStatus.PLANNED
    result_ref: str | None = None
    receipt_ref: str | None = None
    created_at: datetime = Field(default_factory=utcnow)
    updated_at: datetime = Field(default_factory=utcnow)


class ActionRef(_Model):
    """What Connector.reconcile needs to look up one earlier call."""

    action_id: str
    task_id: str
    logical_key: str
    tool: str
    request_hash: str
    receipt_ref: str | None = None
    scope_id: str = ""
    args_ref: str | None = None
    created_at: datetime | None = None


class AuthorizedCall(_Model):
    """A call ToolGateway has checked and registered, handed to a Connector.

    It carries a credential reference, never the secret: the connector
    resolves the reference when it calls the service (spec 3.2, 6.2 step 4).
    """

    action_id: str
    task_id: str
    attempt_id: str
    scope_id: str
    actor_id: str | None = None
    tool: str
    args: dict[str, Any] = Field(default_factory=dict)
    logical_key: str
    agent_role: AgentRole | None = None
    credential_ref: str | None = None
    deadline: datetime | None = None
    # Directories the policy allows this call to touch. Filled by ToolGateway
    # for tools that list them (P0: data.list), never by the model.
    allowed_paths: list[str] = Field(default_factory=list)
    # Runtime-only binding for reads of a previously accepted snapshot.
    expected_source_sha256: str | None = Field(default=None, exclude=True)


_CONNECTOR_STATUSES = frozenset({ToolStatus.SUCCEEDED, ToolStatus.FAILED, ToolStatus.UNKNOWN})


class ToolResult(_Model):
    """What a Connector returns; ToolGateway turns it into a ToolOutcome.

    Only succeeded, failed or unknown: denied and needs_approval are decided
    by the gateway before any connector runs.
    """

    status: ToolStatus
    summary: str = ""
    # Small structured output only; full content goes to ArtifactStore.
    data: dict[str, Any] | None = None
    artifact_refs: list[str] = Field(default_factory=list)
    receipt_ref: str | None = None
    error: TaskError | None = None

    @model_validator(mode="after")
    def _check(self) -> ToolResult:
        if self.status not in _CONNECTOR_STATUSES:
            raise ValueError(f"a connector cannot return {self.status}")
        if self.status is ToolStatus.FAILED and self.error is None:
            raise ValueError("failed needs an error")
        return self


class ReconcileResult(_Model):
    """Answer to "did this earlier call happen?" (spec 4.4, 7 step 3)."""

    status: Literal["succeeded", "failed", "unknown", "unsupported"]
    receipt_ref: str | None = None
    detail: str = ""


# ---------------------------------------------------------------------------
# artifacts and verification (spec 3, 6.3)
# ---------------------------------------------------------------------------


class ArtifactInput(_Model):
    scope_id: str
    task_id: str | None = None
    name: str | None = None
    media_type: str
    content: bytes
    source_refs: list[str] = Field(default_factory=list)


class Artifact(_Model):
    id: str = Field(default_factory=lambda: new_id("art"))
    scope_id: str
    task_id: str | None = None
    # DaraOS addition: CandidateResult names its artifacts ("draft").
    name: str | None = None
    uri: str
    media_type: str
    content_hash: str
    size_bytes: int = Field(ge=0)
    source_refs: list[str] = Field(default_factory=list)
    created_at: datetime = Field(default_factory=utcnow)


class ArtifactRef(_Model):
    """Returned by ArtifactStore.put. ``id`` is the value that ``result_ref``
    and ``artifact_refs`` hold elsewhere."""

    id: str
    scope_id: str
    name: str | None = None
    media_type: str
    content_hash: str
    size_bytes: int = Field(ge=0)

    @classmethod
    def of(cls, artifact: Artifact) -> ArtifactRef:
        return cls(
            id=artifact.id,
            scope_id=artifact.scope_id,
            name=artifact.name,
            media_type=artifact.media_type,
            content_hash=artifact.content_hash,
            size_bytes=artifact.size_bytes,
        )


class ArtifactContent(_Model):
    """Content read back from ArtifactStore, possibly one byte range of it."""

    ref: ArtifactRef
    content: bytes
    offset: int = Field(0, ge=0)

    @property
    def complete(self) -> bool:
        return self.offset == 0 and len(self.content) == self.ref.size_bytes


AnalysisTimeIntent = Literal["historical", "recompute", "compare"]


class CheckResult(_Model):
    id: str
    status: VerificationStatus
    detail: str = ""
    evidence_refs: list[str] = Field(default_factory=list)
    time_intent: AnalysisTimeIntent | None = None
    memory_refs: list[str] = Field(default_factory=list)

    @model_serializer(mode="wrap")
    def preserve_legacy_shape(self, serialize):
        data = serialize(self)
        if self.time_intent is None:
            data.pop("time_intent", None)
            data.pop("memory_refs", None)
        return data


class VerificationResult(_Model):
    id: str = Field(default_factory=lambda: new_id("ver"))
    task_id: str
    result_ref: str
    checker_version: str
    status: VerificationStatus
    checks: list[CheckResult] = Field(default_factory=list)
    unverified_items: list[str] = Field(default_factory=list)
    created_at: datetime = Field(default_factory=utcnow)

    @model_validator(mode="after")
    def _check(self) -> VerificationResult:
        if self.status is VerificationStatus.PASSED:
            not_passed = [c.id for c in self.checks if c.status is not VerificationStatus.PASSED]
            if not_passed:
                raise ValueError(f"status is passed but checks did not pass: {not_passed}")
        return self


# ---------------------------------------------------------------------------
# model steps and results (spec 5.2)
# ---------------------------------------------------------------------------


class PreferenceEvidence(_Model):
    origin: Literal["current", "earlier"]
    text: str = Field(min_length=4, max_length=180)


class PersonalPreferenceProposal(_Model):
    summary: str = Field(min_length=4, max_length=280)
    evidence: list[PreferenceEvidence] = Field(min_length=1, max_length=2)


class CandidateResult(_Model):
    """What the model claims is done. Only the Verifier can make it a result."""

    summary: str
    artifact_refs: dict[str, str] = Field(default_factory=dict)
    evidence_refs: list[str] = Field(default_factory=list)
    required_action_receipts: list[str] = Field(default_factory=list)
    time_intent: AnalysisTimeIntent | None = None
    memory_refs: list[str] = Field(default_factory=list, max_length=50)
    personal_preference: PersonalPreferenceProposal | None = None

    @model_serializer(mode="wrap")
    def preserve_legacy_shape(self, serialize):
        data = serialize(self)
        if self.time_intent is None:
            data.pop("time_intent", None)
        if not self.memory_refs:
            data.pop("memory_refs", None)
        if self.personal_preference is None:
            data.pop("personal_preference", None)
        return data


class AssistantStep(_Model):
    kind: StepKind
    tool_calls: list[ToolCall] = Field(default_factory=list)
    candidate: CandidateResult | None = None
    usage: Usage = Field(default_factory=Usage)
    usage_unavailable: bool = Field(default=False, exclude_if=lambda v: not v)
    model: str
    native_ref: str | None = None
    # Provider message as returned, kept for tool-call pairing.
    message: dict[str, Any] | None = None

    @model_validator(mode="after")
    def _check(self) -> AssistantStep:
        if self.kind is StepKind.TOOL_CALLS:
            if not self.tool_calls or self.candidate is not None:
                raise ValueError("a tool_calls step has tool calls and no candidate")
        elif self.candidate is None or self.tool_calls:
            raise ValueError("a candidate_result step has a candidate and no tool calls")
        return self


_OUTCOME_TARGETS = frozenset(
    {
        TaskStatus.SUCCEEDED,
        TaskStatus.FAILED,
        TaskStatus.WAITING,
        TaskStatus.QUEUED,
        TaskStatus.CANCELLED,
    }
)


class TaskOutcome(_Model):
    """How one attempt ends; TaskService commits it (spec 5.2)."""

    status: TaskStatus
    result_ref: str | None = None
    wait_condition: WaitCondition | None = None
    error: TaskError | None = None
    verification_ref: str | None = None
    checkpoint_ref: str | None = None
    usage_refs: list[str] = Field(default_factory=list)
    # Kept on failure too: "保存错误分类及已有产物，不伪装成成功" (spec 4.3).
    artifact_refs: list[str] = Field(default_factory=list)
    personal_preference: PersonalPreferenceProposal | None = Field(default=None, exclude=True)

    @model_validator(mode="after")
    def _check(self) -> TaskOutcome:
        if self.status not in _OUTCOME_TARGETS:
            raise ValueError(f"an attempt cannot end in {self.status}")
        if self.status is TaskStatus.SUCCEEDED and not (self.result_ref and self.verification_ref):
            raise ValueError("succeeded needs result_ref and verification_ref")
        if (self.status is TaskStatus.WAITING) != (self.wait_condition is not None):
            raise ValueError("wait_condition is set exactly when status is waiting")
        if self.status is TaskStatus.FAILED and self.error is None:
            raise ValueError("failed needs an error")
        return self


# ---------------------------------------------------------------------------
# agent profiles and context (spec 5.2, 6.1)
# ---------------------------------------------------------------------------

DeliveryMode = Literal["reply", "silent", "digest", "notify", "ask"]


class AgentProfile(_Model):
    role: AgentRole
    version: str = Field(min_length=1)
    instructions_ref: str
    context_policy: dict[str, Any] = Field(default_factory=dict)
    tool_policy_ref: str
    default_lane: RunLane
    default_delivery_mode: DeliveryMode

    @property
    def ref(self) -> str:
        return f"{self.role}@{self.version}"

    @model_validator(mode="after")
    def _check(self) -> AgentProfile:
        if self.role is AgentRole.PROACTIVE and self.default_lane is not RunLane.BACKGROUND:
            raise ValueError("the proactive profile runs on the background lane")
        return self


class InjectedMaterial(_Model):
    """A short pointer to a background result, injected into Main (P2).

    DaraOS addition (review comment 4, "这个很重要"): at most about 100 tokens,
    saying how many results, about what, how important, and their IDs; never
    the conclusion text. The model pulls details with a tool when it needs
    them (review comment 2).
    """

    source_task_id: str
    count: int = Field(ge=1)
    topic: str = Field(min_length=1, max_length=120)
    importance: Literal["low", "medium", "high"]
    ref_ids: list[str] = Field(default_factory=list)


class ContextBundle(_Model):
    task_id: str
    goal: str
    acceptance: Acceptance
    constraints: list[str] = Field(default_factory=list)
    messages: list[dict[str, Any]] = Field(default_factory=list)
    tool_specs: list[ToolSpec] = Field(default_factory=list)
    # Per-request selection, never an addition to the authorized catalog.
    tool_choice: str | None = Field(default=None, exclude_if=lambda choice: choice is None)
    artifact_refs: list[str] = Field(default_factory=list)
    memory_refs: list[str] = Field(default_factory=list)
    checkpoint: Checkpoint | None = None
    remaining_budget: RemainingBudget
    # Empty until P2 hands background results to Main.
    injected_materials: list[InjectedMaterial] = Field(default_factory=list)


# ---------------------------------------------------------------------------
# proactive admission (P2; type only)
# ---------------------------------------------------------------------------


FeedbackLabel = Literal["useful", "not_useful", "harmful"]
FeedbackReason = Literal["irrelevant", "bad_timing", "duplicate", "too_frequent", "stale_fact", "missed_alert"]


class FeedbackState(_Model):
    backfill_label: FeedbackLabel | None = None
    label_source: Literal["explicit", "behavior", "manual"] | None = None
    feedback_reason: FeedbackReason | None = None
    feedback_version: int = Field(0, ge=0)

    def feedback(self) -> dict[str, Any]:
        return self.model_dump(include=set(FeedbackState.model_fields))


class AdmissionDecision(FeedbackState):
    """One ProactiveController decision on (subscription, event).

    DaraOS addition (review comment 1): policy version, an input snapshot and a
    later label make the decisions usable for training a "worth handling"
    model. Stored in P2 together with subscription_events; no table in P0.
    """

    subscription_id: str
    event_id: str
    decision: Literal["admit", "skip", "defer"]
    reason: str
    policy_version: str
    input_snapshot_ref: str | None = None
    input_snapshot: dict[str, Any] = Field(default_factory=dict)
    # Earlier distinct evaluations of a deferred event.
    evaluations: list[dict[str, Any]] = Field(default_factory=list)
    kind: Literal["baseline", "diff"] | None = None
    task_id: str | None = None
    decided_at: datetime = Field(default_factory=utcnow)
    backfilled_at: datetime | None = None


# ---------------------------------------------------------------------------
# subscriptions, approvals and delivery (P1/P2; types only)
# ---------------------------------------------------------------------------


class Subscription(_Model):
    """A standing goal the user asked the agent to keep watching (spec 5).

    Created only through the trusted API, never by the model. `event_filter`
    and `schedule` are the two triggers; at least one must be set, and the
    ProactiveController, not the model, decides whether a trigger is worth a
    task. Grant refs and limits are re-checked at task creation and delivery,
    so revoking a subscription stops new work without rewriting old tasks.
    """

    id: str = Field(default_factory=lambda: new_id("sub"))
    scope_id: str
    owner_id: str
    goal: str = Field(min_length=1)
    subject_ref: str | None = None
    # e.g. {"type": "data_updated", "source": "lake"} -- matched by the controller.
    event_filter: dict[str, Any] = Field(default_factory=dict)
    # A cron-like expression for time-based checks; evaluated by the Scheduler.
    schedule: str | None = None
    schedule_effective_at: datetime | None = None
    grant_ref: str | None = None
    capability_ref: str
    limits: Limits = Field(default_factory=Limits)
    # Background budget for this subscription alone, per day; the task's own
    # limits still apply on top of it (spec: 订阅的日预算).
    daily_budget: Usage = Field(default_factory=Usage)
    # How willing it is to speak up; DeliveryService still applies the rules.
    proactivity: ProactivityLevel = ProactivityLevel.NORMAL
    # Four background outcomes: silent / digest / notify / ask (see DeliveryMode).
    delivery_mode: DeliveryMode = "digest"
    # What the subscription may read: directory or file refs, checked against
    # the user's grants when a task is created (spec: 订阅要读的资源).
    resources: list[str] = Field(default_factory=list)
    # UTC hours, with equal endpoints denoting no quiet period.
    quiet_hours: tuple[int, int] = (0, 0)
    focus: list[str] = Field(default_factory=list)
    # The baseline an analysis_watch subscription re-checks, as memory:<id>@<version>.
    baseline_ref: str | None = None
    # Each capability validates its own watch settings, such as a threshold.
    watch: dict[str, Any] | None = None
    # How long a result stays usable; older results are not handed to Main.
    result_ttl_seconds: int = Field(7 * 24 * 3600, gt=0)
    expires_at: datetime | None = None
    status: SubscriptionStatus = SubscriptionStatus.ACTIVE
    version: int = Field(1, ge=1)
    created_at: datetime = Field(default_factory=utcnow)
    updated_at: datetime = Field(default_factory=utcnow)

    @model_validator(mode="after")
    def _check(self) -> Subscription:
        if not self.event_filter and not self.schedule:
            raise ValueError("a subscription needs an event_filter or a schedule")
        if any(not 0 <= hour <= 23 for hour in self.quiet_hours):
            raise ValueError("quiet_hours must contain UTC hours in 0..23")
        return self

    def watch_context(self) -> dict[str, Any]:
        return self.model_dump(mode="json", include={"id", "goal", "focus", "proactivity", "quiet_hours", "version"})

    def revised(self, changes: dict, now: datetime, *, expected_version: int | None = None) -> Subscription:
        if expected_version is not None and self.version != expected_version:
            raise VersionConflict("subscription version has changed")
        if self.status == SubscriptionStatus.REVOKED:
            raise ValueError("subscription has been revoked")
        if "daily_budget" in changes:
            changes = changes | {"daily_budget": self.daily_budget.model_dump() | changes["daily_budget"]}
        schedule = changes.get("schedule", self.schedule)
        if schedule != self.schedule:
            changes = changes | {"schedule_effective_at": now if schedule else None}
        return Subscription.model_validate(self.model_dump() | changes | {
            "version": self.version + 1, "updated_at": now,
        })


class Approval(_Model):
    """A human decision on one action (spec 5, 批准).

    Bound to `action_id` *and* `request_hash`: a changed argument set needs
    a new approval, so an old approval cannot be replayed onto new arguments.
    """

    action_id: str
    request_hash: str
    approver: str
    decision: ApprovalDecision
    reason: str = ""
    expires_at: datetime | None = None
    decided_at: datetime = Field(default_factory=utcnow)


class Grant(_Model):
    """What one subject may do to one resource (spec 5, 授权). P1 only.

    The type exists so approvals can be built against it; nothing reads it yet.
    P0 still authorises with the role whitelist and the user whitelist in
    tools/policy.py, and there is no grants table until P1.

    `key` is `tool:target` (e.g. send_email:ops@company.com); allowing git
    does not allow curl. Written by the trusted API only, never by a model.
    """

    key: str = Field(min_length=1)
    subject: str = Field(min_length=1)
    resource: str = Field(min_length=1)
    action: str = Field(min_length=1)
    audience: str | None = None
    limits: dict[str, Any] = Field(default_factory=dict)
    granted_at: datetime = Field(default_factory=utcnow)
    expires_at: datetime | None = None
    revoked_at: datetime | None = None

    @property
    def active(self) -> bool:
        return self.revoked_at is None and (self.expires_at is None or self.expires_at > utcnow())


class NoticeRequest(_Model):
    """Ask DeliveryService whether this result may reach this user now.

    `dedup_key` is cross-channel: Main's incidental mention and a proactive
    push of the same result must reserve against the same key, so only one of
    them is delivered.
    """

    scope_id: str
    recipient: str = Field(min_length=1)
    result_ref: str
    result_version: str | None = None
    channel: str = Field(min_length=1)
    mode: DeliveryMode = "notify"
    dedup_key: str = Field(min_length=1)
    task_id: str | None = None
    subject_ref: str | None = None
    valid_until: datetime | None = None


class NoticeReservation(_Model):
    """The atomic answer to a NoticeRequest: reserved, or suppressed and why.

    A suppressed request must not reach the outbox. A reservation is released
    only when delivery is confirmed not to have happened; an unknown send keeps
    the record for reconciliation.
    """

    notice_id: str | None = None
    outcome: NoticeOutcome
    dedup_key: str
    reason: str = ""
    expires_at: datetime | None = None


class OutboxItem(_Model):
    """One queued delivery (spec 5, outbox)."""

    id: str = Field(default_factory=lambda: new_id("out"))
    scope_id: str
    task_id: str | None = None
    recipient: str = Field(min_length=1)
    channel: str = Field(min_length=1)
    content_ref: str
    mode: DeliveryMode = "notify"
    dedup_key: str = Field(min_length=1)
    status: OutboxStatus = OutboxStatus.PENDING
    attempts: int = Field(0, ge=0)
    expires_at: datetime | None = None
    receipt_ref: str | None = None
    error: TaskError | None = None
    created_at: datetime = Field(default_factory=utcnow)
    updated_at: datetime = Field(default_factory=utcnow)


class DeliveryOutcome(_Model):
    """What one delivery attempt established.

    "Queued" is not "delivered": only DELIVERED carries a receipt. UNKNOWN keeps
    the item for reconciliation instead of a blind resend.
    """

    status: DeliveryStatus
    receipt_ref: str | None = None
    detail: str = ""
    retryable: bool = False

    @model_validator(mode="after")
    def _check(self) -> DeliveryOutcome:
        if self.status is DeliveryStatus.DELIVERED and not self.receipt_ref:
            raise ValueError("a delivered notice needs a receipt")
        return self


class MemoryObservation(PreferenceEvidence):
    source_ref: str


class MemoryRecord(_Model):
    """One versioned fact, preference or past result (spec 6, MemoryStore).

    The text itself lives in ArtifactStore (`content_ref`); the row only
    carries what retrieval and invalidation need. CANDIDATE means the model
    inferred it and the user has not confirmed it.
    """

    id: str = Field(default_factory=lambda: new_id("mem"))
    scope_id: str
    kind: MemoryKind
    content_ref: str
    source_ref: str
    status: MemoryStatus = MemoryStatus.CANDIDATE
    version: int = Field(1, ge=1)
    expires_at: datetime | None = None
    supersedes_id: str | None = None
    created_at: datetime = Field(default_factory=utcnow)
    updated_at: datetime = Field(default_factory=utcnow)
    summary: str = Field("", max_length=300)
    tags: list[str] = Field(default_factory=list, max_length=16)
    subject_ref: str | None = None
    ended_at: datetime | None = None
    end_reason: Literal["superseded", "retracted", "rejected"] | None = None
    observations: list[MemoryObservation] = Field(default_factory=list, max_length=2)

    @model_serializer(mode="wrap")
    def preserve_legacy_shape(self, serialize):
        data = serialize(self)
        if not self.observations:
            data.pop("observations", None)
        return data

    @model_validator(mode="after")
    def _check(self) -> MemoryRecord:
        if (self.ended_at is None) != (self.end_reason is None):
            raise ValueError("ended_at and end_reason must be set together")
        return self


# ---------------------------------------------------------------------------
# API errors (spec 5.1)
# ---------------------------------------------------------------------------


class ErrorResponse(_Model):
    error_code: ErrorCode
    message: str
    retryable: bool = False
    request_id: str

    @classmethod
    def from_error(cls, error: HarnessError, request_id: str) -> ErrorResponse:
        return cls(
            error_code=error.code,
            message=error.message,
            retryable=error.retryable,
            request_id=request_id,
        )
