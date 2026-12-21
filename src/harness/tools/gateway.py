"""ToolGateway: every tool call passes through here (spec 2, 6.2).

The five steps of spec 6.2, in order:

1. Normalise arguments, compute ``request_hash``, look up an earlier action
   with the same ``logical_key``. Same key with other arguments is a conflict;
   an earlier success is reused without running the tool again. An earlier
   ``unknown`` outcome, or a call that changes things and never finished
   (``planned`` / ``running``, e.g. its worker died), is not run again: it
   needs reconciliation. A failed call, or an unfinished read-only one, is
   retried and charged again (review of #16).
2. Check the lease, cancellation, deadline, tool scope and grants. Tools
   that are visible outside or hard to undo need approval (none in P0).
3. Register the action and reserve one tool call in one step
   (``ActionRepository.register(..., reserve=...)``).
4. Call the connector. Credentials are resolved by reference, never passed
   in arguments. Settle real usage afterwards; an unknown outcome keeps its
   reservation.
5. Store the receipt and result, mark the action, and record a
   ``tool_action`` event. A side effect whose outcome is uncertain is marked
   ``unknown`` and not retried blindly.

Calls that are refused (steps 1-3) never reach a connector. Refusals before
registration return no ``action_id``.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Callable, Iterable
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ..contracts import (
    ApprovalDecision,
    UsageKind,
    new_id,
    Action,
    ActionConflict,
    ActionRef,
    ActionStatus,
    Actor,
    AgentRole,
    ArtifactInput,
    AuthorizedCall,
    ErrorCode,
    Event,
    EventType,
    ExecutionContext,
    HarnessError,
    NotFound,
    ReconcileResult,
    StaleLease,
    Task,
    TaskError,
    TaskStatus,
    ToolCall,
    ToolOutcome,
    ToolResult,
    ToolSpec,
    ToolStatus,
    Usage,
    canonical_json,
    utcnow,
)
from ..interfaces import ArtifactStore, Connector
from ..personal.transform_types import TRANSFORM_CAPABILITY, TRANSFORM_TOOL
from ..capabilities.analysis import ANALYSIS_V5, MAIN_MEMORY_TOOLS, is_dialogue_analysis
from ..personal.memory_lookup import MainMemoryLookup
from ..personal.analysis_methods import METHOD_KEY, project_method
from .connectors.memory import MemoryReadConnector, MemorySearchConnector
from ..storage.repositories import EventRepository, Repositories
from ..storage.runtime_controls import execution_pause_keys
from .feishu_routes import personal_recipients
from .local_process import LocalTaskCancelled, run_while_active
from .policy import Decision, WhitelistPolicy

if TYPE_CHECKING:
    from .connectors.data import DataConnector, DataRegistration

log = logging.getLogger(__name__)

TOOL_CALL = Usage(tool_calls=1)
# Tools whose arguments name a file the policy must check (P0: files.read).
PATH_ARGS = {"files.read": "path", "data.connect": "path", "data.profile": "path"}
READ_TOOLS = frozenset({*PATH_ARGS, "data.query", "artifacts.read", "workspace.read_page"})
RECIPIENT_ARGS = {"feishu.send_message": ("receive_id_type", "receive_id")}
REPLAY_RECONCILE_TOOLS = frozenset({"feishu.send_message"})
# Tools that are handed the directories the user allows, so they can list them.
PATH_SCOPE_TOOLS = {"data.list"}

_ACTION_FOR_RESULT = {
    ToolStatus.SUCCEEDED: ActionStatus.SUCCEEDED,
    ToolStatus.FAILED: ActionStatus.FAILED,
    ToolStatus.UNKNOWN: ActionStatus.UNKNOWN,
}


def _refused(status: ToolStatus, code: ErrorCode, message: str, action_id: str | None = None) -> ToolOutcome:
    return ToolOutcome(action_id=action_id, status=status, error=TaskError(code=code, message=message))


def _workbook_profile(args):
    from .connectors.data_profile import WORKBOOK_PROFILE_SUFFIXES

    return Path(args["path"]).suffix.lower() in WORKBOOK_PROFILE_SUFFIXES


class _ReadBlocked(Exception):
    def __init__(self, status: ToolStatus, code: ErrorCode, message: str) -> None:
        self.outcome = _refused(status, code, message)
        super().__init__(message)

    def result(self) -> ToolResult:
        return ToolResult(status=ToolStatus.FAILED, error=self.outcome.error)


def _not_retryable(action: Action) -> ToolOutcome | None:
    """Refuse to run an earlier call again when that could do it twice."""
    if action.status is ActionStatus.UNKNOWN:
        return _refused(
            ToolStatus.UNKNOWN,
            ErrorCode.TOOL_ERROR,
            "an earlier attempt of this call has an unknown outcome; it needs reconciliation",
            action.id,
        )
    if action.status in (ActionStatus.PLANNED, ActionStatus.RUNNING) and not action.read_only:
        return _refused(
            ToolStatus.UNKNOWN,
            ErrorCode.TOOL_ERROR,
            "an earlier attempt of this call did not finish, so whether it took effect is unknown; "
            "it needs reconciliation",
            action.id,
        )
    return None


def _schema_problem(spec: ToolSpec, args: dict[str, Any]) -> str | None:
    """Validate arguments against the tool's input schema (spec 7 step 2)."""
    if not spec.input_schema:
        return None
    try:
        import jsonschema
    except ImportError:  # pragma: no cover - jsonschema ships with the repo
        return None
    try:
        jsonschema.validate(args, spec.input_schema)
    except jsonschema.ValidationError as exc:
        where = "/".join(str(p) for p in exc.absolute_path)
        return f"invalid arguments{' at ' + where if where else ''}: {exc.message}"
    return None


class ToolGateway:
    """``interfaces.ToolGateway`` for P0.

    ``profiles`` maps an agent profile ref (``main@1``) to its
    ``tool_policy_ref``; the gateway needs it to apply the role whitelist and
    cannot trust the model to say which profile it runs under.
    """

    def __init__(
        self,
        repos: Repositories,
        artifacts: ArtifactStore,
        policy: WhitelistPolicy,
        connectors: Iterable[Connector],
        *,
        profiles: dict[str, str],
        actor_bindings=None,
        clock: Callable[[], datetime] = utcnow,
        business_clock: Callable[[], datetime] | None = None,
        delivery=None,
        data_sessions: DataConnector | None = None,
        suggestions=None,
        main_memories: MainMemoryLookup | None = None,
    ) -> None:
        self._actor_bindings = actor_bindings
        self.feishu_bots = None
        self._repos = repos
        self._artifacts = artifacts
        self._policy = policy
        self._connectors = {c.spec.name: c for c in connectors}
        self._profiles = dict(profiles)
        self._clock = clock
        self._business_clock = business_clock or clock
        self._delivery = delivery
        self._data_sessions = data_sessions
        self._suggestions = suggestions
        self._main_memories = main_memories
        self.versions = self.transform = None

    async def feishu_route_allowed(self, task, recipient):
        if not self._policy.check_recipient("feishu.send_message", recipient, scope_id=task.scope_id,
                                            role=task.agent_role).allowed:
            return False
        # Standalone, human-approved messages may target an explicitly granted group.
        if recipient.startswith("chat_id:"):
            return task.agent_role == "main" and task.capability_ref == "feishu_message@1" and not task.subscription_id
        actor = Actor(scope_id=task.scope_id, actor_id=task.actor_id)
        if self.feishu_bots is not None and self.feishu_bots.manages(actor):
            # A separately approved tool call targets the deployment application
            # and its recipient; never replay it through a different app.
            selected = await self.feishu_bots.selected(actor)
            if not selected or selected["id"] != "deployment":
                return False
        allowed = self._policy.allowed_recipients.get("feishu.send_message", ())
        allowed = [target for target in allowed if self._policy.check_recipient(
            "feishu.send_message", target, scope_id=task.scope_id, role=task.agent_role).allowed]
        routes = personal_recipients(self._actor_bindings, task.scope_id, task.actor_id, allowed)
        return len(routes) == 1 and recipient in routes

    @property
    def specs(self) -> list[ToolSpec]:
        return [c.spec for c in self._connectors.values()]

    async def invoke_query_pair(
        self, execution: ExecutionContext, calls: list[ToolCall],
    ) -> list[ToolOutcome | BaseException] | None:
        """Return None before dispatch if this session needs the ordinary sequential loop."""
        from .connectors.data import DataQueryConnector
        from .query_pair import QueryPair

        if len(calls) != 2 or any(c.tool != "data.query" for c in calls):
            raise ValueError("expected two data.query calls")
        connector = self._connectors.get("data.query")
        if not isinstance(connector, DataQueryConnector) or not connector.can_pair(execution.lease):
            return None

        pair = QueryPair()

        async def invoke_one(call):
            try:
                return await self.invoke(execution, call, query_pair=pair)
            finally:
                pair.close()

        # Each action still goes through normal policy, budget, persistence and replay.
        return await asyncio.gather(*(invoke_one(call) for call in calls), return_exceptions=True)

    async def invoke(self, execution: ExecutionContext, call: ToolCall, *, query_pair=None) -> ToolOutcome:
        if not call.logical_key:
            raise ValueError("ToolGateway needs call.logical_key; the Runner sets it from the step ID")
        lease = execution.lease
        if call.tool == TRANSFORM_TOOL:
            # A prepared receipt is bound to the attempt that wrote its output.
            call = call.model_copy(update={"logical_key": f"{call.logical_key}@{lease.attempt_id}"})
        task = await self._repos.tasks.get(lease.scope_id, lease.task_id)
        read = call.tool in READ_TOOLS
        if read and (
            (execution.actor.scope_id, execution.actor.actor_id, execution.agent_role)
            != (task.scope_id, task.actor_id, task.agent_role)
        ):
            return _refused(ToolStatus.DENIED, ErrorCode.FORBIDDEN, "execution actor does not match the task")
        pause_scope = execution_pause_keys(task)
        if (await self._repos.events.pauses()).intersection(pause_scope):
            return _refused(ToolStatus.DENIED, ErrorCode.BUDGET_EXHAUSTED, "tool execution is paused")
        connector = self._connectors.get(call.tool)
        main_lookup = task.capability_ref == ANALYSIS_V5 and call.tool in MAIN_MEMORY_TOOLS
        if main_lookup and (not self._main_memories or not self._main_memories.tool_allowed(task, call.tool)):
            return _refused(ToolStatus.DENIED, ErrorCode.FORBIDDEN, "memory lookup is not granted")
        if call.tool in RECIPIENT_ARGS and connector is not None and not _schema_problem(connector.spec, call.args):
            type_arg, id_arg = RECIPIENT_ARGS[call.tool]
            if not await self.feishu_route_allowed(task, f"{call.args[type_arg]}:{call.args[id_arg]}"):
                return _refused(ToolStatus.DENIED, ErrorCode.FORBIDDEN, "recipient is outside the actor route")
        # Cached content must obey current permissions, including subscription
        # revocation and (for incidental Main reads) freshness.
        if connector is not None and call.tool in {"background_results.read", "background_results.mention"}:
            problem = _schema_problem(connector.spec, call.args)
            if problem is not None:
                return _refused(ToolStatus.FAILED, ErrorCode.INVALID_REQUEST, problem)
            try:
                if str(call.args["id"]).startswith("sug_"):
                    if self._suggestions is None or not await self._suggestions.accessible(
                            task.scope_id, call.args["id"], actor_id=task.actor_id):
                        return _refused(ToolStatus.DENIED, ErrorCode.FORBIDDEN, "suggestion is no longer available")
                elif self._delivery is not None:
                    item = await self._repos.delivery.get(task.scope_id, call.args["id"])
                    if not await self._delivery.accessible(task.scope_id, item, actor_id=task.actor_id,
                                                           explicit=call.args.get("explicit", False)):
                        return _refused(ToolStatus.DENIED, ErrorCode.FORBIDDEN, "background result is no longer accessible")
            except NotFound:
                return _refused(ToolStatus.FAILED, ErrorCode.NOT_FOUND, "result or artifact not found")
        dialogue = getattr(self, "dialogue", None)
        if dialogue is not None and not read:
            try:
                await dialogue.tool_source(task, call.tool)
            except (NotFound, ValueError):
                return _refused(ToolStatus.DENIED, ErrorCode.FORBIDDEN, "resource is outside the dialogue turn")
        if task.subscription_id and not read:
            from ..tasks.proactive_controller import active, resources_allowed
            sub = await self._repos.subscriptions.get(task.scope_id, task.subscription_id)
            if not active(sub, self._business_clock()) or not resources_allowed(sub, self._policy):
                return _refused(ToolStatus.DENIED, ErrorCode.FORBIDDEN, "subscription is inactive or its resources were revoked")
            permission = self._policy.check_tool(call.tool, scope_id=task.scope_id, role=task.agent_role,
                tool_policy_ref=self._profiles[task.agent_profile_ref], capability_ref=task.capability_ref)
            if not permission.allowed:
                return _refused(ToolStatus.DENIED, ErrorCode.FORBIDDEN, permission.reason)
        # -- step 1: same key seen before? --------------------------------
        request_hash = call.request_hash()
        earlier = await self._repos.actions.get(task.id, call.logical_key)
        if earlier is not None:
            if earlier.request_hash != request_hash:
                raise ActionConflict(
                    f"action key {call.logical_key} was already used with other arguments",
                    action_id=earlier.id,
                )
            if earlier.status is ActionStatus.SUCCEEDED:
                return await self._reuse(task, earlier, call)
            refused = _not_retryable(earlier)
            if refused is not None:
                return refused

        # -- step 2: may this call run at all? -----------------------------
        now = self._clock()
        if task.current_attempt_id != lease.attempt_id or task.lease_epoch != lease.lease_epoch:
            raise StaleLease(f"lease {lease.attempt_id} is no longer current", task_id=task.id)
        if task.status is TaskStatus.CANCELLING or task.cancel_requested_at is not None:
            return _refused(ToolStatus.DENIED, ErrorCode.CANCELLED, "the task is being cancelled")
        if task.deadline is not None and now >= task.deadline:
            return _refused(ToolStatus.DENIED, ErrorCode.DEADLINE_EXCEEDED, "the task deadline has passed")
        if connector is None:
            return _refused(ToolStatus.DENIED, ErrorCode.FORBIDDEN, f"unknown tool {call.tool!r}")
        tool_policy_ref = self._profiles.get(task.agent_profile_ref)
        if tool_policy_ref is None:
            return _refused(ToolStatus.DENIED, ErrorCode.FORBIDDEN, f"no tool policy for profile {task.agent_profile_ref}")
        decision = self._tool_decision(task, call.tool, tool_policy_ref) if read else self._policy.check_tool(
            call.tool, scope_id=execution.actor.scope_id, role=execution.agent_role,
            tool_policy_ref=tool_policy_ref, capability_ref=task.capability_ref,
        )
        if not decision.allowed:
            return _refused(ToolStatus.DENIED, ErrorCode.FORBIDDEN, decision.reason)
        spec = connector.spec
        if main_lookup:
            spec = MemorySearchConnector.main_execution_spec if call.tool == "memory.search" else MemoryReadConnector.main_spec
        problem = _schema_problem(spec, call.args)
        if problem is not None:
            return _refused(ToolStatus.FAILED, ErrorCode.INVALID_REQUEST, problem)
        args = dict(call.args)
        if read:
            try:
                args, decision = await self._read_access(task, call.tool, args, delivered=False)
            except _ReadBlocked as exc:
                return exc.outcome
        if call.tool in RECIPIENT_ARGS:
            type_arg, id_arg = RECIPIENT_ARGS[call.tool]
            decision = self._policy.check_recipient(
                call.tool, f"{args[type_arg]}:{args[id_arg]}", scope_id=execution.actor.scope_id, role=execution.agent_role,
            )
            if not decision.allowed:
                return _refused(ToolStatus.DENIED, ErrorCode.FORBIDDEN, decision.reason)
        # A tool that changes things outside the task waits for a human decision.
        # Without an approvals store there is nothing to decide against, so such
        # tools stay closed (spec 8: only connectors with a side-effect test may
        # write to outside systems).
        if connector.spec.side_effects and self._repos.approvals is None:
            return _refused(
                ToolStatus.NEEDS_APPROVAL,
                ErrorCode.FORBIDDEN,
                f"{call.tool} changes things outside the task and needs approval",
            )

        # -- step 3: register and reserve together -------------------------
        args_ref = await self._store_json(task.scope_id, task.id, f"tool_args/{call.logical_key}", args)
        action = Action(
            task_id=task.id,
            attempt_id=lease.attempt_id,
            logical_key=call.logical_key,
            tool=call.tool,
            request_hash=request_hash,
            args_ref=args_ref,
            read_only=connector.spec.read_only,
            grant_ref=decision.grant_ref,
            # Written in the waiting state so a crash between registration and
            # parking cannot leave a side effect looking like an unknown run.
            status=ActionStatus.NEEDS_APPROVAL if connector.spec.side_effects else ActionStatus.PLANNED,
            created_at=now,
            updated_at=now,
        )
        registration = await self._repos.actions.register(
            action, reserve=None if connector.spec.side_effects else TOOL_CALL
        )
        if registration.action is None:
            exceeded = registration.budget.exceeded if registration.budget else []
            return _refused(
                ToolStatus.DENIED,
                ErrorCode.BUDGET_EXHAUSTED,
                f"no tool budget left ({', '.join(exceeded) or 'limits'})",
            )
        action = registration.action
        if not registration.created:
            if action.status is ActionStatus.SUCCEEDED:
                # Another worker finished the same call between our lookup
                # and registration; reuse it.
                return await self._reuse(task, action, call)
            refused = _not_retryable(action)
            if refused is not None:
                return refused
        # A side effect runs only with an approval bound to exactly these
        # arguments. Without one the action is parked in needs_approval and the
        # task waits; nothing is executed and no tool budget is spent.
        approval_ref: str | None = None
        if connector.spec.side_effects:
            verdict, detail = await self._valid_approval(action, now)
            if verdict == "rejected":
                # The human said no: fail the action so the model sees a refusal
                # instead of being asked again for the same thing.
                await self._repos.actions.update(action.id, ActionStatus.FAILED, now=self._clock())
                return _refused(
                    ToolStatus.DENIED,
                    ErrorCode.FORBIDDEN,
                    f"{call.tool} was rejected: {detail}",
                    action.id,
                )
            if verdict is None:
                repark = action.status is ActionStatus.FAILED
                if repark:
                    await self._repos.actions.update(action.id, ActionStatus.NEEDS_APPROVAL, now=now)
                if registration.created or repark:
                    await self._repos.events.append(
                        Event(
                            scope_id=task.scope_id,
                            task_id=task.id,
                            attempt_id=lease.attempt_id,
                            type=EventType.APPROVAL_REQUESTED,
                            payload={
                                "action_id": action.id, "tool": call.tool, "logical_key": call.logical_key,
                                "request_hash": action.request_hash,
                            },
                            occurred_at=now,
                            received_at=now,
                        )
                    )
                return _refused(
                    ToolStatus.NEEDS_APPROVAL,
                    ErrorCode.FORBIDDEN,
                    f"{call.tool} changes things outside the task; approve action {action.id} to run it",
                    action.id,
                )
            approval_ref = detail
        # The budget charge for this run of the call. A new action that may run
        # now was charged by register(); a retry, or a side effect that was just
        # approved, is charged here under its own call ID.
        charge_id = action.id if registration.created and registration.budget is not None else None
        if charge_id is None:
            charge_id = f"{action.id}.{'retry' if not registration.created else 'run'}-{new_id('r')}"
            budget = await self._repos.usage.reserve(
                task.id, lease.attempt_id, charge_id, UsageKind.TOOL, TOOL_CALL, now
            )
            if not budget.granted:
                return _refused(
                    ToolStatus.DENIED,
                    ErrorCode.BUDGET_EXHAUSTED,
                    f"no tool budget left ({', '.join(budget.exceeded) or 'limits'})",
                    action.id,
                )
        await self._repos.actions.update(
            action.id, ActionStatus.RUNNING, now=self._clock(), approval_ref=approval_ref
        )

        # -- step 4: run it -------------------------------------------------
        allowed_paths: list[str] = []
        if call.tool in PATH_SCOPE_TOOLS:
            grant = self._policy.user_grant(execution.actor.scope_id, execution.agent_role)
            allowed_paths = [str(Path(p).expanduser().resolve()) for p in (grant.paths if grant else ())]
        authorized = AuthorizedCall(
            allowed_paths=allowed_paths,
            action_id=action.id,
            task_id=task.id,
            attempt_id=lease.attempt_id,
            scope_id=task.scope_id,
            actor_id=task.actor_id,
            agent_role=task.agent_role,
            tool=call.tool,
            args=args,
            logical_key=call.logical_key,
            credential_ref=None,
            deadline=task.deadline,
        )
        # Spec 4.4: "ToolGateway 在实际调用前重查" -- a cancel request that
        # arrived after step 2 must still stop the call. Nothing has run, so
        # the reservation is released and the action marked failed.
        latest = await self._repos.tasks.get(lease.scope_id, lease.task_id)
        if latest.status is TaskStatus.CANCELLING or latest.cancel_requested_at is not None:
            now = self._clock()
            if charge_id is not None:
                await self._repos.usage.release(charge_id, now)
            await self._repos.actions.update(action.id, ActionStatus.FAILED, now=now)
            return _refused(ToolStatus.DENIED, ErrorCode.CANCELLED, "the task is being cancelled", action.id)
        if (await self._repos.events.pauses()).intersection(pause_scope):
            now = self._clock()
            if charge_id is not None:
                await self._repos.usage.release(charge_id, now)
            await self._repos.actions.update(action.id, ActionStatus.FAILED, now=now)
            return _refused(ToolStatus.DENIED, ErrorCode.BUDGET_EXHAUSTED, "tool execution is paused", action.id)

        timeout = None
        if task.deadline is not None:
            timeout = (task.deadline - self._clock()).total_seconds()

        async def execute() -> ToolResult:
            checked = authorized
            if read:
                try:
                    await self._read_access(task, call.tool, authorized.args, recorded=True)
                    if self.versions and call.tool in PATH_ARGS and (
                        (is_dialogue_analysis(task))
                        or (task.capability_ref == "data_card@1" and task.subscription_id)
                    ):
                        digest = await self.versions.expected_version_digest(task, Path(authorized.args["path"]))
                        checked = authorized.model_copy(update={"expected_source_sha256": digest})
                except _ReadBlocked as exc:
                    return exc.result()
                except (NotFound, PermissionError):
                    return _ReadBlocked(ToolStatus.DENIED, ErrorCode.FORBIDDEN, "selected version is unavailable").result()
            restored = await self._restore_data_session(task, execution, authorized)
            if restored is not None:
                return restored
            if call.tool == "data.query":
                try:
                    await self._check_live_query_sources(task, lease)
                except _ReadBlocked as exc:
                    return exc.result()
                if query_pair is not None:
                    return await connector.execute(checked, query_pair=query_pair)
            return await connector.execute(checked)

        try:
            if timeout is not None and timeout <= 0:
                raise asyncio.TimeoutError
            if call.tool in {"data.connect", "data.query", "data.profile"}:
                result = await run_while_active(execute(), self._repos, task, self._clock)
            elif timeout is None:
                result = await execute()
            else:
                result = await asyncio.wait_for(execute(), timeout)
        except StaleLease:
            raise
        except LocalTaskCancelled as exc:
            result = ToolResult(status=ToolStatus.FAILED, error=TaskError(code=ErrorCode.CANCELLED, message=str(exc)))
        except asyncio.TimeoutError:
            # The call may still have done its work (spec 4.4: 接口超时也不代表"没有执行").
            message = f"{call.tool} did not finish before the task deadline"
            log.warning("connector %s timed out on action %s", call.tool, action.id)
            result = ToolResult(
                status=ToolStatus.FAILED if connector.spec.read_only else ToolStatus.UNKNOWN,
                error=TaskError(code=ErrorCode.DEADLINE_EXCEEDED, message=message),
            )
        except Exception as exc:  # noqa: BLE001 - connector bug or unexpected error
            log.exception("connector %s raised on action %s", call.tool, action.id)
            if connector.spec.read_only:
                # Nothing changed outside, so the call surely had no effect.
                result = ToolResult(
                    status=ToolStatus.FAILED,
                    error=TaskError(code=ErrorCode.TOOL_ERROR, message=f"{type(exc).__name__}: {exc}"),
                )
            else:
                result = ToolResult(
                    status=ToolStatus.UNKNOWN,
                    error=TaskError(code=ErrorCode.TOOL_ERROR, message=f"{type(exc).__name__}: {exc}"),
                )

        if read and result.status is ToolStatus.SUCCEEDED:
            try:
                await self._read_access(task, call.tool, authorized.args, recorded=True)
                if call.tool == "data.query":
                    await self._check_live_query_sources(task, lease)
            except _ReadBlocked as exc:
                # The read ran. Charge it normally, but persist no returned content.
                result = exc.result()
                if call.tool == "data.connect" and self._data_sessions is not None:
                    self._data_sessions.release(lease)

        # Keep the optional hint out of the durable connector summary.
        hint = ""
        if (call.tool == "data.connect" and result.status is ToolStatus.SUCCEEDED
                and is_dialogue_analysis(task)
                and task.usage.tool_calls == 0):
            if method := await project_method(self._main_memories, task, result.data):
                hint, binding = method
                result = result.model_copy(update={"data": {**result.data, METHOD_KEY: binding}})

        # -- step 5: settle, record, answer ---------------------------------
        now = self._clock()
        if charge_id is not None:
            if result.status is ToolStatus.UNKNOWN:
                pass  # keep the reservation until reconciled (spec 6.2 step 4)
            else:
                await self._repos.usage.settle(charge_id, TOOL_CALL, now)
        result_ref = await self._store_json(
            task.scope_id, task.id, f"tool_result/{call.logical_key}", result.model_dump(mode="json")
        )
        await self._repos.actions.update(
            action.id,
            _ACTION_FOR_RESULT[result.status],
            result_ref=result_ref,
            receipt_ref=result.receipt_ref,
            now=now,
        )
        await self._repos.events.append(
            Event(
                scope_id=task.scope_id,
                task_id=task.id,
                attempt_id=lease.attempt_id,
                type=EventType.TOOL_ACTION,
                payload={
                    "action_id": action.id,
                    "tool": call.tool,
                    "logical_key": call.logical_key,
                    "status": str(result.status),
                    "read_only": connector.spec.read_only,
                    "args_ref": args_ref,
                    "result_ref": result_ref,
                },
                occurred_at=now,
                received_at=now,
            )
        )
        return ToolOutcome(
            action_id=action.id,
            status=result.status,
            summary=hint + result.summary,
            artifact_refs=list(result.artifact_refs),
            receipt_ref=result.receipt_ref,
            error=result.error,
        )

    def _tool_decision(self, task: Task, tool: str, policy_ref: str) -> Decision:
        return self._policy.check_tool(
            tool, scope_id=task.scope_id, role=task.agent_role, tool_policy_ref=policy_ref,
            capability_ref=task.capability_ref,
        )

    async def _read_subscription(self, task: Task):
        if not task.subscription_id:
            return None
        from ..tasks.proactive_controller import active, resources_allowed

        try:
            sub = await self._repos.subscriptions.get(task.scope_id, task.subscription_id)
        except NotFound:
            sub = None
        if sub is None or not active(sub, self._business_clock()) or not resources_allowed(sub, self._policy):
            raise _ReadBlocked(ToolStatus.DENIED, ErrorCode.FORBIDDEN, "subscription is inactive or its resources were revoked")
        return sub

    async def _artifact_read_access(
        self, task: Task, artifact_id: str, *, delivered: bool, checkpoint: bool = False,
    ) -> None:
        from ..delivery.service import result_sources_allowed, verified_result
        from ..tasks.proactive_controller import active, resources_allowed
        from ..workspace_pages import PRIVATE_URI

        try:
            artifact = await self._repos.artifacts.get(task.scope_id, artifact_id)
        except NotFound as exc:
            raise _ReadBlocked(ToolStatus.FAILED, ErrorCode.NOT_FOUND, "result or artifact not found") from exc
        if artifact.uri == PRIVATE_URI and (not checkpoint or artifact.task_id != task.id):
            raise _ReadBlocked(ToolStatus.DENIED, ErrorCode.FORBIDDEN, "workspace artifacts cannot be imported into another turn")
        dialogue = getattr(self, "dialogue", None)
        if dialogue is not None:
            try:
                await dialogue.artifact_owner(Actor(scope_id=task.scope_id, actor_id=task.actor_id), artifact)
                # An attempt can carry its own authorized outputs without
                # offering an artifacts.read tool (for example, a preview).
                if not checkpoint or artifact.task_id != task.id:
                    await dialogue.tool_source(task, "artifacts.read", artifact=artifact)
            except (NotFound, ValueError) as exc:
                raise _ReadBlocked(ToolStatus.DENIED, ErrorCode.FORBIDDEN, "resource is outside the dialogue turn") from exc
        delivery = self._delivery or getattr(self._connectors.get("artifacts.read"), "delivery", None)
        if task.agent_role is AgentRole.MAIN:
            if artifact.task_id is None:
                raise _ReadBlocked(ToolStatus.DENIED, ErrorCode.FORBIDDEN, "internal artifact is unavailable to Main")
            if artifact.task_id != task.id:
                try:
                    source = await self._repos.tasks.get(task.scope_id, artifact.task_id)
                    if source.subscription_id:
                        sub = await self._repos.subscriptions.get(task.scope_id, source.subscription_id)
                        if (delivery is None or not await delivery._actor_can_use_result(sub, task.actor_id)
                                or not active(sub, self._business_clock()) or not resources_allowed(sub, self._policy)
                                or not self._policy.check_path(Path(sub.subject_ref).resolve(), scope_id=task.scope_id,
                                                               role=task.agent_role).allowed
                                or not await verified_result(self._repos, source, artifact.id)
                                or not await result_sources_allowed(self._repos, self._policy, source)):
                            raise NotFound("background artifact is unavailable")
                except NotFound as exc:
                    raise _ReadBlocked(ToolStatus.DENIED, ErrorCode.FORBIDDEN, "background artifact is unavailable") from exc
        if task.subscription_id and (artifact.task_id is None or artifact.task_id not in {task.id, task.source_task_id}):
            raise _ReadBlocked(ToolStatus.DENIED, ErrorCode.FORBIDDEN, "proactive cannot read Main or unrelated artifacts")
        if delivered and delivery is not None:
            try:
                allowed = await delivery.artifact_permitted(artifact, require_read_sources=True)
            except (HarnessError, OSError, ValueError, KeyError, TypeError):
                allowed = False
            if not allowed:
                raise _ReadBlocked(ToolStatus.FAILED, ErrorCode.NOT_FOUND, "result or artifact not found")
        if artifact.task_id and artifact.media_type == "application/json" and (artifact.name or "").startswith("data-result-act_"):
            action_id = artifact.name.removeprefix("data-result-")
            action = next((item for item in await self._repos.actions.list_for_task(artifact.task_id)
                           if item.id == action_id and item.tool == "data.profile"), None)
            if action is not None:
                try:
                    producer = task if artifact.task_id == task.id else await self._repos.tasks.get(
                        task.scope_id, artifact.task_id,
                    )
                except NotFound as exc:
                    raise _ReadBlocked(ToolStatus.FAILED, ErrorCode.NOT_FOUND, "workbook profile source is unavailable") from exc
                args = await self._recorded_read_args(producer, action)
                if _workbook_profile(args):
                    self._check_workbook_profile(await self._recorded_read_result(producer, action))

    async def _read_access(
        self, task: Task, tool: str, args: dict[str, Any], *, recorded: bool = False, delivered: bool = True,
        verify_connection: bool = False,
    ) -> tuple[dict[str, Any], Decision]:
        """Authorize current read sources without running a tool or reserving usage."""
        policy_ref = self._profiles.get(task.agent_profile_ref)
        if policy_ref is None or tool not in self._connectors:
            raise _ReadBlocked(ToolStatus.DENIED, ErrorCode.FORBIDDEN, "read tool is no longer available")
        decision = self._tool_decision(task, tool, policy_ref)
        if not decision.allowed:
            raise _ReadBlocked(ToolStatus.DENIED, ErrorCode.FORBIDDEN, decision.reason)
        sub = await self._read_subscription(task)
        if tool == "artifacts.read":
            await self._artifact_read_access(task, args["artifact_id"], delivered=delivered)
            return args, decision

        key = PATH_ARGS.get(tool)
        dialogue = getattr(self, "dialogue", None)
        if key and args[key].startswith("project://selected/"):
            # Resolve before Path normalization. Never accept selectors as durable read evidence.
            if (recorded or dialogue is None or not is_dialogue_analysis(task)):
                raise _ReadBlocked(ToolStatus.DENIED, ErrorCode.FORBIDDEN, "selection unavailable")
            try:
                args = {**args, key: await dialogue.selected_path(task, args[key])}
            except NotFound as exc:
                raise _ReadBlocked(ToolStatus.DENIED, ErrorCode.FORBIDDEN, "selection unavailable") from exc
        requested = Path(args[key]).expanduser() if key else None
        path = requested.resolve() if requested else None
        logical = Path(args["logical_source"]).expanduser() if recorded and args.get("logical_source") else None
        source = logical.resolve() if logical else path
        if tool == "workspace.read_page":
            try:
                pages = dialogue.workspace_pages if dialogue else None
                if pages is None:
                    raise NotFound("workspace snapshot is unavailable")
                await pages.authorize_tool(task, args["snapshot_id"])
            except (NotFound, KeyError) as exc:
                raise _ReadBlocked(ToolStatus.DENIED, ErrorCode.FORBIDDEN, "workspace snapshot is unavailable") from exc
            return args, decision
        pinned = None
        try:
            if dialogue is not None:
                if recorded and path is not None and source == path and task.capability_ref == "data_card@1" and self.versions:
                    subject = await self.versions.subscriptions.version_subject(task.scope_id, str(path))
                    if subject:
                        source = Path(subject).resolve()
                pinned = await dialogue.tool_source(task, tool, str(source) if source is not None else None)
            # Project bindings already use canonical names. A later redirect
            # must not substitute another selected table in this same turn.
            if is_dialogue_analysis(task) and (
                (requested and requested.absolute() != path) or (logical and logical != source)
            ):
                raise NotFound("the selected source changed")
        except (NotFound, ValueError) as exc:
            raise _ReadBlocked(ToolStatus.DENIED, ErrorCode.FORBIDDEN, "resource is outside the dialogue turn") from exc
        if path is None:
            return args, decision
        if sub is not None and source not in {Path(p).expanduser().resolve() for p in sub.resources}:
            raise _ReadBlocked(ToolStatus.DENIED, ErrorCode.FORBIDDEN, "resource is outside the subscription")

        try:
            resolved = path
            if self.versions is not None:
                if recorded:
                    # The authority is the actual stored path. Paths under the
                    # version root still need a registered, authorized lineage.
                    if pinned is not None and pinned != path:
                        raise PermissionError
                    bound = await self.versions.resolve_task_read(task, path)
                    if source != path:
                        current = await self.versions.resolve_task_read(task, source)
                        if logical and task.capability_ref != TRANSFORM_CAPABILITY:
                            bound = current
                    if verify_connection and bound != path:
                        raise PermissionError
                    resolved = path
                else:
                    resolved = pinned or await self.versions.resolve_task_read(task, path)
                    if self.transform and task.capability_ref == TRANSFORM_CAPABILITY:
                        frozen = await self.transform.frozen_versions(task)
                        if pin := frozen.get(str(source)):
                            resolved = Path(pin.payload["version_path"])
        except (PermissionError, NotFound) as exc:
            raise _ReadBlocked(ToolStatus.DENIED, ErrorCode.FORBIDDEN, "dataset is no longer authorized") from exc
        path_decision = self._policy.check_path(resolved, scope_id=task.scope_id, role=task.agent_role)
        if not path_decision.allowed:
            raise _ReadBlocked(ToolStatus.DENIED, ErrorCode.FORBIDDEN, path_decision.reason)
        if not recorded:
            args = {**args, key: str(resolved)}
            if tool == "data.connect" and resolved != path and self.versions is not None:
                args["logical_source"] = str(path)
                if not args.get("name"):
                    args["name"] = path.stem
        return args, path_decision if path_decision.grant_ref else decision

    async def _restore_data_session(
        self, task: Task, execution: ExecutionContext, call: AuthorizedCall,
    ) -> ToolResult | None:
        data = self._data_sessions
        lease = execution.lease
        if (data is None or call.tool not in {"data.connect", "data.query"}
                or lease.lease_epoch <= 1 or data.has_session(lease)):
            return None

        try:
            sub = await self._read_subscription(task)
            include = None
            if sub is not None:
                snapshot = {Path(ref).expanduser().resolve() for ref in task.input_refs}
                active = {Path(ref).expanduser().resolve() for ref in sub.resources}
                permitted = snapshot & active
                include = lambda path, logical: Path(logical or path).resolve() in permitted
            registrations = await self._connection_registrations(
                task, await self._query_connections(task, None), include=include,
            )
        except _ReadBlocked as exc:
            return exc.result()
        if not registrations:
            return None
        latest = await self._repos.tasks.get(lease.scope_id, lease.task_id)
        if latest.current_attempt_id != lease.attempt_id or latest.lease_epoch != lease.lease_epoch:
            raise StaleLease(f"lease {lease.attempt_id} is no longer current", task_id=task.id)
        if latest.cancel_requested_at is not None or latest.status is TaskStatus.CANCELLING:
            return ToolResult(status=ToolStatus.FAILED, error=TaskError(
                code=ErrorCode.CANCELLED, message="the task is being cancelled",
            ))
        return await data.restore(lease, call, registrations)

    async def _recorded_read_args(self, task: Task, action: Action) -> dict[str, Any]:
        connector = self._connectors.get(action.tool)
        if action.task_id != task.id or connector is None or not action.read_only:
            raise _ReadBlocked(ToolStatus.FAILED, ErrorCode.FORBIDDEN, "recorded read is unavailable")
        try:
            if not action.args_ref:
                raise ValueError("missing read arguments")
            args = await self._read_json(task.scope_id, action.args_ref)
            if not isinstance(args, dict):
                raise ValueError("invalid read arguments")
            schema_args = dict(args)
            if action.tool == "data.connect":
                logical = schema_args.pop("logical_source", None)
                if logical is not None and (not isinstance(logical, str) or not Path(logical).is_absolute()):
                    raise ValueError("invalid logical data source")
            key = PATH_ARGS.get(action.tool)
            if _schema_problem(connector.spec, schema_args) or (key and not Path(args[key]).is_absolute()):
                raise ValueError("invalid read arguments")
        except (HarnessError, OSError, ValueError, TypeError, KeyError) as exc:
            raise _ReadBlocked(ToolStatus.FAILED, ErrorCode.TOOL_ERROR, "could not verify a previously recorded read") from exc
        return args

    async def _recorded_read_result(self, task: Task, action: Action) -> ToolResult:
        try:
            if not action.result_ref:
                raise ValueError("missing read result")
            result = ToolResult.model_validate(await self._read_json(task.scope_id, action.result_ref))
            if result.status is not ToolStatus.SUCCEEDED:
                raise ValueError("invalid read result")
        except (HarnessError, OSError, ValueError, TypeError, KeyError) as exc:
            raise _ReadBlocked(ToolStatus.FAILED, ErrorCode.TOOL_ERROR, "could not verify a previously recorded read") from exc
        return result

    async def _recorded_read(self, task: Task, action: Action) -> tuple[dict[str, Any], ToolResult]:
        args = await self._recorded_read_args(task, action)
        result = await self._recorded_read_result(task, action)
        await self._read_access(task, action.tool, args, recorded=True)
        if action.tool == "data.connect" and METHOD_KEY in (result.data or {}):
            binding = result.data[METHOD_KEY]
            method = binding and await project_method(self._main_memories, task, result.data, expected=binding)
            if not method:
                raise _ReadBlocked(ToolStatus.DENIED, ErrorCode.FORBIDDEN, "saved analysis method unavailable")
            result = result.model_copy(update={"summary": method[0] + result.summary})
        if action.tool == "data.profile" and _workbook_profile(args):
            self._check_workbook_profile(result)
        if action.tool == "artifacts.read" and "byte_cursor" in args:
            try:
                content = await self._artifacts.read(args["artifact_id"], Actor(scope_id=task.scope_id, actor_id=task.actor_id))
            except NotFound as exc:
                raise _ReadBlocked(ToolStatus.FAILED, ErrorCode.NOT_FOUND, "result or artifact not found") from exc
            except (HarnessError, OSError) as exc:
                raise _ReadBlocked(ToolStatus.FAILED, ErrorCode.TOOL_ERROR, "could not verify the stored artifact") from exc
            if not result.data or result.data.get("content_sha256") != content.ref.content_hash.removeprefix("sha256:"):
                raise _ReadBlocked(ToolStatus.FAILED, ErrorCode.TOOL_ERROR, "recorded byte page is not from this artifact")
            await self._read_access(task, action.tool, args, recorded=True)
        return args, result

    @staticmethod
    def _check_workbook_profile(result):
        from .connectors.data_profile import WORKSHEET_VISIBILITY

        profile = (result.data or {}).get("profile")
        if not isinstance(profile, dict) or profile.get("worksheet_visibility") != WORKSHEET_VISIBILITY:
            raise _ReadBlocked(ToolStatus.FAILED, ErrorCode.INVALID_REQUEST,
                               "recorded workbook profile did not check worksheet visibility; run data.profile again")

    async def _query_connections(self, task: Task, query: Action | None) -> list[Action]:
        actions = await self._repos.actions.list_for_task(task.id)
        connections = [action for action in actions if action.tool == "data.connect"
                       and action.status is ActionStatus.SUCCEEDED]
        if query is None or not connections:
            return connections
        # The persisted order covers Runner and direct callers, even when
        # their action keys and timestamps do not reflect execution order.
        sequence = {}
        after = 0
        while True:
            events = await self._repos.events.list(task.scope_id, task_id=task.id, after_seq=after, limit=200)
            for event in events:
                if event.type is EventType.TOOL_ACTION and event.payload.get("status") == "succeeded":
                    sequence[event.payload.get("action_id")] = event.seq
            if len(events) < 200:
                break
            after = events[-1].seq
        if query.id not in sequence or any(action.id not in sequence for action in connections):
            raise _ReadBlocked(ToolStatus.FAILED, ErrorCode.TOOL_ERROR, "could not establish previous query sources")
        return [action for action in connections if sequence[action.id] < sequence[query.id]]

    async def _connection_registrations(
        self, task: Task, connections: list[Action], *, include: Callable[[Path, str | None], bool] | None = None,
    ) -> list[DataRegistration]:
        from .connectors.data import DataRegistration

        registrations = []
        for action in connections:
            try:
                args = await self._recorded_read_args(task, action)
                path = Path(args["path"]).resolve()
                logical = args.get("logical_source")
                if include is not None and not include(path, logical):
                    continue
                result = await self._recorded_read_result(task, action)
                await self._read_access(task, action.tool, args, recorded=True, verify_connection=True)
                data = result.data or {}
                table, tables = data.get("table"), data.get("tables")
                if not isinstance(table, str) or not table or (tables is not None and (
                    not isinstance(tables, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in tables.items())
                )):
                    raise _ReadBlocked(ToolStatus.FAILED, ErrorCode.TOOL_ERROR, "invalid recorded data connection")
            except _ReadBlocked as exc:
                if exc.outcome.error and exc.outcome.error.code is ErrorCode.FORBIDDEN:
                    raise _ReadBlocked(ToolStatus.FAILED, ErrorCode.FORBIDDEN, "a previously connected source is no longer authorized") from exc
                raise
            registrations.append(DataRegistration(path, table, tables, logical, args.get("xlsx_grid") is True,
                                                  data.get("sha256")))

        return registrations

    async def _check_live_query_sources(self, task: Task, lease) -> None:
        from .connectors.data import DataRegistration

        if self._data_sessions is None:
            return
        live = self._data_sessions.registered_sources(lease)
        if not live:
            return  # The connector retains its ordinary "connect first" error.
        live_paths = {(source.path, source.logical_source) for source in live}
        registrations = await self._connection_registrations(
            task, await self._query_connections(task, None),
            include=lambda path, logical: (path, logical) in live_paths,
        )
        for source in live:
            # Old connection receipts may omit the optional table map.
            if source not in registrations and DataRegistration(
                source.path, source.table, None, source.logical_source, source.grid_requested,
            ) not in registrations:
                raise _ReadBlocked(ToolStatus.FAILED, ErrorCode.FORBIDDEN, "query catalog has an unauthorized source")

    async def _check_recorded_query_sources(self, task: Task, query: Action, result: ToolResult) -> None:
        from ..delivery.service import query_csv_sources

        connections = await self._query_connections(task, query)
        paths = None
        for ref in result.artifact_refs:
            try:
                metadata = await self._repos.artifacts.get(task.scope_id, ref)
            except NotFound:
                continue
            if metadata.task_id == task.id and f"action:{query.id}" in metadata.source_refs:
                try:
                    paths = query_csv_sources(metadata)
                except (OSError, ValueError, RuntimeError) as exc:
                    raise _ReadBlocked(ToolStatus.FAILED, ErrorCode.TOOL_ERROR, "could not verify query artifact sources") from exc
                break
        include = None
        if paths:
            include = lambda path, logical: path in paths and (logical is None or Path(logical).resolve() in paths)
        registrations = await self._connection_registrations(task, connections, include=include)
        proven = {path for source in registrations for path in (
            source.path, Path(source.logical_source).resolve() if source.logical_source else source.path,
        )}
        if not registrations or (paths and proven != paths):
            raise _ReadBlocked(ToolStatus.FAILED, ErrorCode.TOOL_ERROR, "recorded query has no proven data connections")

    async def checkpoint_read_allowed(self, task: Task, action: Action) -> bool:
        try:
            _, result = await self._recorded_read(task, action)
            if action.tool == "data.query":
                await self._check_recorded_query_sources(task, action, result)
            return True
        except _ReadBlocked:
            return False

    async def checkpoint_artifact_allowed(self, task: Task, artifact_id: str) -> bool:
        try:
            await self._read_subscription(task)
            await self._artifact_read_access(task, artifact_id, delivered=True, checkpoint=True)
            return True
        except _ReadBlocked:
            return False

    async def _valid_approval(self, action: Action, now: datetime) -> tuple[str | None, str]:
        """("approved", ref) | ("rejected", reason) | (None, "") for these arguments."""
        found = await self._repos.approvals.get(action.id, action.request_hash)  # type: ignore[union-attr]
        if found is None:
            return None, ""
        if found.decision is ApprovalDecision.APPROVE:
            if found.expires_at is not None and found.expires_at <= now:
                return None, ""
            return "approved", f"{action.id}@{action.request_hash[:12]}"
        return "rejected", found.reason or "no reason given"

    async def _reuse(self, task: Task, action: Action, call: ToolCall) -> ToolOutcome:
        """An earlier success of the same call: answer from its stored result."""
        if call.tool in READ_TOOLS:
            try:
                _, result = await self._recorded_read(task, action)
                if call.tool == "data.query":
                    await self._check_recorded_query_sources(task, action, result)
            except _ReadBlocked as exc:
                return exc.outcome.model_copy(update={"action_id": action.id})
            return ToolOutcome(
                action_id=action.id, status=ToolStatus.SUCCEEDED,
                summary=result.summary or "(result of an earlier identical call)",
                artifact_refs=list(result.artifact_refs), receipt_ref=action.receipt_ref,
            )
        summary = "(result of an earlier identical call)"
        refs: list[str] = []
        if action.result_ref:
            try:
                stored = await self._read_json(task.scope_id, action.result_ref)
                summary = stored.get("summary") or summary
                refs = list(stored.get("artifact_refs") or [])
            except (NotFound, HarnessError, ValueError):
                pass
        if task.capability_ref == ANALYSIS_V5 and call.tool in MAIN_MEMORY_TOOLS:
            lookup = self._main_memories
            try:
                if not lookup.tool_allowed(task, call.tool):
                    raise NotFound("memory lookup is not granted")
                if call.tool == "memory.read":
                    await lookup.resolve(task, str(call.args.get("ref", "")))
                else:
                    summary = canonical_json(await lookup.filter_search(task, summary))
            except (NotFound, ValueError):
                return _refused(ToolStatus.FAILED, ErrorCode.NOT_FOUND, "memory not found", action.id)
        return ToolOutcome(
            action_id=action.id,
            status=ToolStatus.SUCCEEDED,
            summary=summary,
            artifact_refs=refs,
            receipt_ref=action.receipt_ref,
        )

    async def _store_json(self, scope_id: str, task_id: str, name: str, value: Any) -> str:
        # Trajectory content: task_id is left empty so it is not listed among
        # the task's work artifacts (same convention as the Runner).
        ref = await self._artifacts.put(
            ArtifactInput(
                scope_id=scope_id,
                task_id=None,
                name=f"{task_id}/{name}",
                media_type="application/json",
                content=canonical_json(value).encode("utf-8"),
            )
        )
        return ref.id

    async def _read_json(self, scope_id: str, ref: str) -> dict[str, Any]:
        content = await self._artifacts.read(ref, Actor(actor_id="harness", scope_id=scope_id))
        return json.loads(content.content.decode("utf-8"))

    async def _replay_block_reason(self, task: Task, action: Action) -> str | None:
        if task.status in (TaskStatus.CANCELLING, TaskStatus.CANCELLED) or task.cancel_requested_at is not None:
            return "task_cancelled"
        tool_policy_ref = self._profiles.get(task.agent_profile_ref)
        if tool_policy_ref is None or not self._policy.check_tool(
            action.tool, scope_id=task.scope_id, role=task.agent_role,
            tool_policy_ref=tool_policy_ref, capability_ref=task.capability_ref,
        ).allowed:
            return "policy_revoked"
        if action.tool in RECIPIENT_ARGS:
            if not action.args_ref:
                return "args_unavailable"
            try:
                args = await self._read_json(task.scope_id, action.args_ref)
                call = ToolCall(tool=action.tool, args=args)
                if call.request_hash() != action.request_hash or _schema_problem(self._connectors[action.tool].spec, args):
                    return "args_unavailable"
                type_arg, id_arg = RECIPIENT_ARGS[action.tool]
                recipient = f"{args[type_arg]}:{args[id_arg]}"
            except (HarnessError, OSError, ValueError, TypeError, KeyError):
                return "args_unavailable"
            if not await self.feishu_route_allowed(task, recipient):
                return "recipient_revoked"
        return None

    async def reconcile(self, task: Task, action: Action, expected_attempt: int) -> ActionStatus | None:
        reference = ActionRef(action_id=action.id, scope_id=task.scope_id, **action.model_dump(include={
            "task_id", "logical_key", "tool", "request_hash", "receipt_ref", "args_ref", "created_at",
        }))
        details = {}
        if action.tool not in self._connectors:
            result = ReconcileResult(status="unsupported")
            details["reason"] = "connector_missing"
        elif action.tool in REPLAY_RECONCILE_TOOLS and (reason := await self._replay_block_reason(task, action)):
            result = ReconcileResult(status="unsupported")
            details["reason"] = reason
        else:
            try:
                result = await self._connectors[action.tool].reconcile(reference)
            except (HarnessError, TimeoutError, OSError) as exc:
                result = ReconcileResult(status="unknown")
                details["error"] = {"type": type(exc).__name__, "message": str(exc)}
        status = action.status if result.status == "unsupported" else ActionStatus(result.status)
        return await self._record_reconciliation(task, action, result, status, None, expected_attempt, details)

    async def resolve(self, task: Task, action: Action, happened: bool, actor: Actor, expected_attempt: int) -> ActionStatus | None:
        receipt = await self._store_json(task.scope_id, task.id, f"resolution/{action.id}", {
            "outcome": "happened" if happened else "not_happened", "actor": actor.actor_id,
        })
        result = ReconcileResult(status="succeeded" if happened else "failed", receipt_ref=receipt)
        return await self._record_reconciliation(
            task, action, result, ActionStatus(result.status), actor.actor_id, expected_attempt, {},
        )

    async def _record_reconciliation(
        self, task: Task, action: Action, result: ReconcileResult, status: ActionStatus, actor: str | None,
        expected_attempt: int, details: dict[str, Any],
    ) -> ActionStatus | None:
        now = self._clock()
        result_ref = None
        if status in (ActionStatus.SUCCEEDED, ActionStatus.FAILED):
            result_ref = await self._store_json(task.scope_id, task.id, f"tool_result/{action.logical_key}", {
                "status": status.value, "summary": result.detail, "receipt_ref": result.receipt_ref,
            })
        event = Event(
            scope_id=task.scope_id, task_id=task.id, attempt_id=action.attempt_id,
            type=EventType.TOOL_RECONCILE, occurred_at=now, received_at=now,
            payload={"action_id": action.id, "status": result.status, "actor": actor, **details},
        )
        decided = await self._repos.actions.decide(
            task.scope_id, task.id, action.id, status, result_ref=result_ref, receipt_ref=result.receipt_ref,
            usage=TOOL_CALL, event=event, now=now, expected_attempt=expected_attempt,
        )
        return decided.status if decided is not None else None


async def reconciliation_history(events: EventRepository, task: Task) -> list[Event]:
    history, cursor = [], 0
    while True:
        page = await events.list(task.scope_id, task_id=task.id, after_seq=cursor, limit=500)
        if not page:
            return history
        history.extend(event for event in page if event.type is EventType.TOOL_RECONCILE)
        cursor = page[-1].seq
