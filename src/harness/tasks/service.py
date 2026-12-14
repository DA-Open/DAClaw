"""TaskService: the only writer of task state (spec 2, 4.1, 5.2).

A thin layer over ``storage.TaskRepository`` that adds what the repository
does not know: deployment limits, which capability packs and profiles this
deployment has, the lease length, the clock, and where checkpoints are
stored. API and ProactiveController create tasks here; Workers claim,
heartbeat, checkpoint and commit here. Nothing else changes task status.

Checks on ``create`` (spec 5.1 POST /tasks, 3.1):

* ``limits`` above the deployment caps -> ``LimitsExceeded`` (HTTP 400);
* an unknown ``capability_ref`` or ``agent_profile_ref`` -> ``NotFound``
  (HTTP 400): a task must not be created for something this deployment
  cannot run;
* a check in ``acceptance`` that the pack does not offer -> ``ValueError``
  (HTTP 400) instead of a task that can never pass verification;
* the same ``request_key`` with the same content returns the original task;
  with other content raises ``IdempotencyConflict`` (HTTP 409).
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from typing import Protocol
from datetime import datetime

import logging

from ..config import HarnessConfig
from ..contracts import (
    HarnessError,
    Actor,
    AgentRole,
    ArtifactInput,
    AttemptLease,
    Checkpoint,
    CheckSpec,
    ErrorCode,
    FeatureFlags,
    InvalidRequest,
    NotFound,
    RunLane,
    Task,
    TaskError,
    TaskOrigin,
    TaskOutcome,
    TaskRequest,
    TaskStatus,
    TriggerType,
    canonical_json,
    utcnow,
)
from ..interfaces import ArtifactStore
from ..personal.dialogue_memory import propose_after_dialogue
from ..personal.memory_lookup import ANALYSIS_V5, MainMemoryLookup, analysis_pack, effective_acceptance, verified_memory_refs
from ..storage.repositories import TaskRepository
from ..personal.transform_types import (
    FIXED_JOB_CAPABILITY, ORDER_REFUND_CAPABILITY, RERUN_CAPABILITY, TRANSFORM_CAPABILITIES, TRANSFORM_CAPABILITY,
)
from ..order_refunds_recipe import ANALYSIS_CAPABILITY as ORDER_REFUND_ANALYSIS

log = logging.getLogger(__name__)


class UnknownCheck(ValueError):
    """The acceptance asks for a check the capability pack does not offer."""


class AfterCommit(Protocol):
    """Runs after a successful commit; never inside the storage transaction."""

    async def __call__(self, task: Task, outcome: TaskOutcome) -> None: ...


class TaskService:
    """``interfaces.TaskService``."""

    def __init__(
        self,
        tasks: TaskRepository,
        config: HarnessConfig,
        *,
        artifacts: ArtifactStore | None = None,
        capabilities=None,
        agents=None,
        clock: Callable[[], datetime] = utcnow,
        system_clock: Callable[[], datetime] | None = None,
        delivery=None,
        after_commit: list[AfterCommit],
        features: Mapping[str, FeatureFlags] | None = None,
        main_memories: MainMemoryLookup | None = None,
    ) -> None:
        self._tasks = tasks
        self._config = config
        self._artifacts = artifacts
        self._capabilities = capabilities
        self._agents = agents
        self._business_clock = clock
        self._clock = system_clock or clock
        self._delivery = delivery
        self._features = features or {}
        self._main_memories = main_memories
        self._after_commit = list(after_commit)
        self.transform = None
        self.watch_commit = None
        self.dialogue = None

    # -- create --------------------------------------------------------------

    async def create(self, request: TaskRequest, actor: Actor, origin: TaskOrigin) -> Task:
        task = await self.prepare_for_storage(request, actor, origin)
        result = await self._tasks.create(task)
        return result.task

    async def prepare_for_storage(self, request: TaskRequest, actor: Actor, origin: TaskOrigin) -> Task:
        if request.capability_ref == FIXED_JOB_CAPABILITY:
            raise InvalidRequest("use the authenticated device fixed-job endpoint")
        if request.capability_ref in {ORDER_REFUND_CAPABILITY, ORDER_REFUND_ANALYSIS}:
            raise InvalidRequest("use the confirmed project order/refund workflow endpoint")
        task = self.prepare(request, actor, origin)
        if task.capability_ref == TRANSFORM_CAPABILITY:
            if self.transform is None:
                raise InvalidRequest("transformation is unavailable")
            task = await self.transform.freeze_task(task)
        return task

    def prepare(self, request: TaskRequest, actor: Actor, origin: TaskOrigin) -> Task:
        """Validate a task without IO; admission inserts it with its decision."""
        self._config.caps.check(request.limits)
        if request.capability_ref in TRANSFORM_CAPABILITIES:
            if request.capability_ref == RERUN_CAPABILITY and origin.agent_role is not AgentRole.PROACTIVE:
                raise InvalidRequest("transformation reruns require a registered chain")
            acceptance = request.acceptance
            checks = list(acceptance.checks)
            if not any(check.id == "transform_lineage" for check in checks):
                checks.append(CheckSpec(id="transform_lineage"))
            request = request.model_copy(update={"acceptance": acceptance.model_copy(update={"checks": checks})})
        self._check_capability(request, actor, origin)
        self._check_profile(origin)
        pilot = self._config.pilot_clock
        created_at = self._business_clock()
        if pilot and origin.trigger_type is TriggerType.USER and pilot.matches(actor.scope_id, actor.actor_id):
            created_at = pilot.read()
        # Business time dates the request. Runtime events and leases start in system time.
        return Task.new(request, actor, origin, now=self._clock()).model_copy(update={"created_at": created_at})

    def _check_capability(self, request: TaskRequest, actor: Actor, origin: TaskOrigin) -> None:
        if self._capabilities is None:
            return
        ref = analysis_pack(request.capability_ref, origin.agent_role, self._features.get(actor.scope_id, FeatureFlags()))
        pack = self._capabilities.resolve(ref)  # NotFound if unknown
        offered = set(pack.verifiers)
        acceptance = effective_acceptance(request.acceptance, request.capability_ref, ref)
        unknown = [c.id for c in acceptance.checks if c.id not in offered]
        if unknown:
            raise UnknownCheck(
                f"{pack.ref} does not offer the check(s) {', '.join(unknown)}; "
                f"it offers {', '.join(pack.verifiers) or 'none'}"
            )
        provided = {c.id for c in acceptance.checks}
        missing = [name for name in pack.required_checks if name not in provided]
        if missing:
            raise InvalidRequest(f"{pack.ref} requires acceptance check(s) {', '.join(missing)}")

    def _check_profile(self, origin: TaskOrigin) -> None:
        if self._agents is None:
            return
        self._agents.resolve_ref(origin.agent_profile_ref)  # NotFound if unknown

    async def get(self, scope_id: str, task_id: str) -> Task:
        return await self._tasks.get(scope_id, task_id)

    # -- worker side -------------------------------------------------------------

    async def claim(self, worker_id: str, allowed_lanes: Iterable[RunLane], *,
                    capabilities: Iterable[str] | None = None) -> AttemptLease | None:
        lanes = [RunLane(l) for l in allowed_lanes]
        if not lanes:
            raise ValueError("a worker must serve at least one lane")
        selection = {} if capabilities is None else {"capabilities": tuple(capabilities)}
        return await self._tasks.claim(worker_id, lanes, self._config.lease_ttl_sec, self._clock(),
                                       background_scope_limit=self._config.background_scope_limit, **selection)

    async def heartbeat(self, lease: AttemptLease) -> Task:
        return await self._tasks.heartbeat(lease, self._config.lease_ttl_sec, self._clock())

    async def checkpoint(self, lease: AttemptLease, state: Checkpoint) -> None:
        """Store the checkpoint as an artifact, then point the task at it."""
        if self._artifacts is None:
            raise NotFound("this TaskService has no ArtifactStore for checkpoints")
        ref = await self._artifacts.put(
            ArtifactInput(
                scope_id=lease.scope_id,
                task_id=None,
                name=f"{lease.task_id}/checkpoint/{state.step_id}",
                media_type="application/json",
                content=canonical_json(state.model_dump(mode="json")).encode("utf-8"),
            )
        )
        await self._tasks.checkpoint(lease, ref.id, self._clock())

    async def commit(self, lease: AttemptLease, outcome: TaskOutcome) -> Task:
        options = {}
        if self._delivery is not None or self.transform is not None:
            task = await self._tasks.get(lease.scope_id, lease.task_id)
            outcome = await self._recheck_memory(task, outcome)
            if self.dialogue and outcome.status is TaskStatus.SUCCEEDED:
                try:
                    await self.dialogue.task_guard(task)
                except NotFound:
                    from ..dialogue import revoked_outcome
                    outcome = revoked_outcome()
            if task.capability_ref in TRANSFORM_CAPABILITIES and self.transform is not None:
                try:
                    options["transform"] = await self.transform.commit_mutation(task, outcome)
                except (HarnessError, OSError, ValueError):
                    outcome = outcome.model_copy(update={
                        "status": TaskStatus.FAILED, "result_ref": None,
                        "error": TaskError(code=ErrorCode.VERIFICATION_FAILED, message="verified transformation is unavailable"),
                    })
            elif self._delivery is not None:
                inbox = await self._delivery.prepare(task, outcome)
                if inbox is not None:
                    options["inbox"] = inbox
                if (self.watch_commit and task.subscription_id and outcome.status == TaskStatus.SUCCEEDED
                        and task.capability_ref in {"analysis_watch@1", "data_card@1"}):
                    watch = await self.watch_commit(task)
                    if watch is not None:
                        options["watch"] = watch
        committed = await self._tasks.commit(lease, outcome, self._clock(), **options)
        if committed.capability_ref != ANALYSIS_V5 or committed.status == outcome.status:
            await self._after_commit_hooks(committed, outcome)
        return committed

    async def _recheck_memory(self, task: Task, outcome: TaskOutcome) -> TaskOutcome:
        if (task.capability_ref != ANALYSIS_V5 or not self._main_memories
                or outcome.status is not TaskStatus.SUCCEEDED or not outcome.verification_ref):
            return outcome
        verdict = await self._main_memories.delivery.repos.verifications.get(outcome.verification_ref)
        try:
            for ref in verified_memory_refs(verdict.checks):
                await self._main_memories.resolve(task, ref)
        except NotFound:
            return outcome.model_copy(update={
                "status": TaskStatus.FAILED, "result_ref": None,
                "error": TaskError(code=ErrorCode.VERIFICATION_FAILED, message="referenced memory is no longer available"),
            })
        return outcome

    async def _after_commit_hooks(self, task: Task, outcome: TaskOutcome) -> None:
        """Hooks run outside the transaction; a failing hook never fails the commit."""
        for hook in self._after_commit:
            try:
                await hook(task, outcome)
            except (HarnessError, OSError, ValueError) as exc:
                log.warning("after-commit hook %r failed for task %s: %s", hook, task.id, exc)
        if self.dialogue and (outcome.personal_preference or task.request_key.startswith("dialogue:")):
            await propose_after_dialogue(self.dialogue, task, outcome)

    async def request_cancel(self, scope_id: str, task_id: str, reason: str) -> Task:
        return await self._tasks.request_cancel(scope_id, task_id, reason, self._clock())

    async def resume(self, scope_id: str, task_id: str, *, expected_version: int, input_refs: list[str]) -> Task:
        if input_refs and (await self._tasks.get(scope_id, task_id)).capability_ref in TRANSFORM_CAPABILITIES:
            raise InvalidRequest("transformation input versions are fixed at task creation")
        return await self._tasks.resume(
            scope_id, task_id, expected_version=expected_version, input_refs=input_refs, now=self._clock()
        )

    async def revoke_subscription(self, scope_id: str, subscription_id: str, *, expected_version=None, owner_id=None):
        return await self._tasks.revoke_subscription(scope_id, subscription_id, self._clock(),
                                                     expected_version=expected_version, owner_id=owner_id)
