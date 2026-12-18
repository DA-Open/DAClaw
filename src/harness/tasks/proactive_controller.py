"""Rules-only admission. Repositories serialize decisions and task insertion."""
from __future__ import annotations

from datetime import datetime
from pathlib import Path

from croniter import croniter

from ..personal.analysis_types import AnalysisWatch, BaselineBody, SourceChangedEvent, VERSION_SOURCE, watch_candidates
from ..personal.analysis_admission import decide_analysis
from ..personal.transform_admission import decide_rerun
from ..personal.transform_types import (
    RERUN_CAPABILITY, TRANSFORM_CAPABILITY, WatchCommit, chain_identity, lineage_for, version_vector, watch_covered,
)
from ..personal.memory import is_current
from ..contracts import (
    Acceptance, Actor, AdmissionDecision, AgentRole, CheckSpec, Event,
    EventType, Limits, NotFound, RunLane, Subscription, SubscriptionStatus, Task, TaskOrigin,
    TaskRef, TaskRequest, TaskStatus, TriggerType, Usage, utcnow,
)
from ..proactive_types import DataEvent, default_daily_budget
from ..proactive_progress import verified_terminal_task
from ..personal.calendar_admission import decide_personal
from ..personal.calendar_types import PersonalWindowEvent

from ..personal.data_cards import card_binding, card_trigger_data, versioned_card_event

POLICY_VERSION = "proactive-admission@1"
UNFINISHED = {TaskStatus.QUEUED, TaskStatus.RUNNING, TaskStatus.CANCELLING, TaskStatus.WAITING}


def active(sub: Subscription, now: datetime) -> bool:
    return sub.status == SubscriptionStatus.ACTIVE and (sub.expires_at is None or sub.expires_at > now)


def matches(sub: Subscription, event: Event) -> bool:
    if sub.capability_ref == RERUN_CAPABILITY:
        return event.source == VERSION_SOURCE and event.subject_ref in sub.resources
    if card_binding(sub):
        return versioned_card_event(event) and sub.subject_ref == event.subject_ref
    if event.payload.get("kind") == "source_changed" and sub.capability_ref != "analysis_watch@1":
        return False
    if event.source == VERSION_SOURCE and sub.schedule:
        return False
    companion = (event.source == VERSION_SOURCE and sub.capability_ref == "analysis_watch@1"
                 and event.subject_ref in sub.resources)
    if sub.subject_ref != event.subject_ref and not companion:
        return False
    if event.source == "scheduler":
        return event.payload.get("subscription_id") == sub.id
    values = {"source": event.source, "type": event.type, **event.payload}
    return bool(sub.event_filter) and all(values.get(k) == v for k, v in sub.event_filter.items())


def resources_allowed(sub: Subscription, policy) -> bool:
    return bool(sub.resources) and all(policy.check_path(
        Path(p).expanduser().resolve(), scope_id=sub.scope_id, role=AgentRole.PROACTIVE,
    ).allowed for p in sub.resources)


def retain_evaluations(record, prior):
    if prior is None:
        return record
    record.evaluations = list(prior.evaluations)
    if (record.decision, record.reason, record.input_snapshot) != (prior.decision, prior.reason, prior.input_snapshot):
        record.evaluations.append(prior.model_dump(mode="json", exclude={"evaluations"}))
    return record


def _check_timing(sub: Subscription) -> None:
    if sub.expires_at is not None and sub.expires_at.tzinfo is None:
        raise ValueError("expires_at must include a timezone")
    if sub.schedule and (len(sub.schedule.split()) != 5 or not croniter.is_valid(sub.schedule)):
        raise ValueError("schedule must be a five-field UTC cron expression")
    if sub.capability_ref == "personal_watch@1" and not sub.schedule:
        raise ValueError("personal_watch requires schedule")


def _daily_budget_at_creation(sub: Subscription) -> Usage:
    if "daily_budget" not in sub.model_fields_set:
        return default_daily_budget()
    requested = sub.daily_budget.model_dump(exclude_unset=True)
    if not requested:
        return sub.daily_budget
    ceilings = default_daily_budget().model_dump()
    if "input_tokens" in requested or "output_tokens" in requested:
        ceilings["input_tokens"] = 0
    return Usage(**(ceilings | requested))


def daily_budget_reached(used: Usage, budget: Usage) -> bool:
    return (
        used.model_calls >= budget.model_calls
        or used.tool_calls >= budget.tool_calls
        or used.total_tokens >= budget.total_tokens
    )


def decide(sub, event, tasks, records, daily_usage, now, scope_limit, allowed):
    data = card_trigger_data(event)
    own = [t for t in tasks if t.subscription_id == sub.id]
    success = {t.id for t in own if verified_terminal_task(t)}
    prior = [r for r in records if r.task_id in success]
    decision, reason, kind = "admit", "new_version", "diff" if prior else "baseline"
    if not active(sub, now):
        decision, reason = "skip", "subscription_inactive"
    elif not allowed:
        decision, reason = "skip", "resource_permission_revoked"
    elif any(r.input_snapshot.get("data_version") == data.data_version for r in prior):
        decision, reason = "skip", "version_already_succeeded"
    elif prior and max(prior, key=lambda r: r.decided_at).input_snapshot.get("fingerprint") == data.fingerprint:
        decision, reason = "skip", "unchanged_fingerprint"
    elif any(t.status in UNFINISHED for t in own):
        decision, reason = "defer", "subscription_busy"
    elif daily_budget_reached(daily_usage, sub.daily_budget):
        decision, reason = "defer", "daily_budget"
    elif sum(t.agent_role == AgentRole.PROACTIVE and t.status in UNFINISHED for t in tasks) >= scope_limit:
        decision, reason = "defer", "scope_capacity"
    return AdmissionDecision(
        subscription_id=sub.id, event_id=event.id, decision=decision, reason=reason,
        kind=kind if decision == "admit" else None, policy_version=POLICY_VERSION, decided_at=now,
        input_snapshot={**data.model_dump(), "subject_ref": event.subject_ref,
                        "previous_version": max(prior, key=lambda r: r.decided_at).input_snapshot.get("data_version") if prior else None,
                        "subscription_version": sub.version, "daily_usage": daily_usage.model_dump(),
                        "daily_budget": sub.daily_budget.model_dump(),
                        "scope_limit": scope_limit, "resources_allowed": allowed},
    )


class ProactiveController:
    def __init__(self, repos, tasks, policy, *, memories=None, versions=None, scope_limit=2, clock=utcnow):
        self.repos, self.tasks, self.policy = repos, tasks, policy
        self.memories = memories
        self.versions = versions
        self.scope_limit, self.clock = scope_limit, clock

    async def create_subscription(self, sub: Subscription) -> Subscription:
        _check_timing(sub)
        baseline = None
        if sub.grant_ref is not None:
            raise ValueError("grant_ref is reserved; Q1-Q3 use resource whitelists")
        if not sub.subject_ref or not sub.resources or sub.subject_ref not in sub.resources:
            raise ValueError("subject_ref must be one of the explicitly granted resources")
        if not resources_allowed(sub, self.policy):
            raise PermissionError("subscription resources exceed the user's proactive whitelist")
        if sub.capability_ref == "personal_watch@1":
            if not sub.schedule or sub.event_filter or sub.baseline_ref is not None or sub.watch is not None:
                raise ValueError("personal_watch requires schedule and empty event_filter, baseline_ref and watch")
            if sub.resources != [sub.subject_ref] or Path(sub.subject_ref).suffix != ".json":
                raise ValueError("personal_watch resources must be exactly the subject_ref JSON file")
            if not self.policy.check_path(Path(sub.subject_ref).expanduser().resolve(),
                                          scope_id=sub.scope_id, role=AgentRole.MAIN).allowed:
                raise PermissionError("subscription resources exceed the user's main whitelist")
        elif sub.capability_ref == "analysis_watch@1":
            baseline = await self._check_analysis_subscription(sub)
        elif sub.capability_ref == "data_card@1":
            if card_binding(sub):
                from ..personal.data_cards import check_card_binding

                if getattr(self, "dialogue", None) is None or sub.schedule or sub.event_filter != {"kind": "source_changed", "source": VERSION_SOURCE}:
                    raise ValueError("project data overview requires a versioned project source")
                await check_card_binding(self.dialogue, Actor(scope_id=sub.scope_id, actor_id=sub.owner_id), sub)
        else:
            raise ValueError("Q1-Q3 subscriptions support data_card@1")
        self.tasks.prepare(self._request(sub, "validate"), Actor(scope_id=sub.scope_id, actor_id=sub.owner_id),
                           self._origin(sub, "validate"))
        versions = self.versions
        if versions is not None and baseline is not None:
            await versions.seed(sub.scope_id, baseline.sources)
        return await self.repos.subscriptions.create(sub.model_copy(
            update={"daily_budget": _daily_budget_at_creation(sub)}
        ))

    async def update_preferences(self, scope_id: str, subscription_id: str, changes: dict,
                                 *, expected_version: int | None = None) -> Subscription:
        sub = await self.repos.subscriptions.get(scope_id, subscription_id)
        now = self.clock()
        await self.validate_preferences(sub, changes, now, expected_version=expected_version)
        return await self.repos.subscriptions.preferences(scope_id, subscription_id, changes, now,
                                                         expected_version=expected_version)

    async def validate_preferences(self, sub, changes, now, *, expected_version=None):
        candidate = sub.revised(changes, now, expected_version=expected_version)
        _check_timing(candidate)
        if "watch" in changes:
            if sub.capability_ref == "analysis_watch@1":
                await self._check_analysis_subscription(candidate)
            elif candidate.watch is not None:
                raise ValueError("watch is supported only by analysis_watch")

    async def _check_analysis_subscription(self, sub: Subscription) -> BaselineBody:
        if not sub.baseline_ref or not sub.watch:
            raise ValueError("analysis_watch requires baseline_ref and watch")
        if sub.event_filter != {"kind": "source_changed"}:
            raise ValueError('analysis_watch requires event_filter {"kind": "source_changed"}')
        body = await self.analysis_baseline(sub.scope_id, sub.baseline_ref)
        spec = AnalysisWatch.model_validate(sub.watch)
        candidates = watch_candidates(body.queries)
        if spec.query_index >= len(candidates):
            raise ValueError("watch.query_index is not in the baseline")
        if spec.column not in candidates[spec.query_index].numeric_columns:
            raise ValueError(f"watch.column {spec.column!r} must be a numeric column in an exact single-row query")
        if sub.subject_ref != body.sources[0].path:
            raise ValueError("subject_ref must be the baseline's first source")
        if sorted(sub.resources) != sorted(source.path for source in body.sources):
            raise ValueError("resources must be exactly the baseline's sources")
        for path in sub.resources:
            for role in (AgentRole.PROACTIVE, AgentRole.MAIN):
                if not self.policy.check_path(Path(path).expanduser().resolve(), scope_id=sub.scope_id,
                                              role=role).allowed:
                    raise PermissionError("subscription resources exceed both whitelists")
        return body

    async def analysis_baseline(self, scope_id: str, baseline_ref: str) -> BaselineBody:
        if self.memories is None:
            raise ValueError("analysis_watch needs the memory service")
        memory_id, _, version = baseline_ref.removeprefix("memory:").partition("@")
        record, text = await self.memories.read(scope_id, "harness", memory_id)
        if record.kind.value != "analysis" or str(record.version) != version:
            raise ValueError("baseline_ref must name a current ANALYSIS memory")
        if not is_current(record, self.clock()):
            raise ValueError("baseline_ref must name a current ANALYSIS memory")
        body = BaselineBody.model_validate_json(text)
        if not body.sources:
            raise ValueError("baseline has no sources")
        return body

    async def _baseline(self, sub: Subscription) -> BaselineBody:
        body = await self.analysis_baseline(sub.scope_id, sub.baseline_ref or "")
        if sub.subject_ref not in {source.path for source in body.sources}:
            raise ValueError("baseline does not depend on this subject")
        return body

    def _request(self, sub, event_id):
        if sub.capability_ref == RERUN_CAPABILITY:
            return TaskRequest(
                request_key=f"proactive:{sub.id}:{event_id}", goal=sub.goal, input_refs=list(sub.resources),
                subject_ref=sub.subject_ref, capability_ref=sub.capability_ref, limits=sub.limits,
                acceptance=Acceptance(required_artifacts=["transform_manifest"], checks=[CheckSpec(id="transform_lineage")]),
            )
        if sub.capability_ref == "analysis_watch@1":
            return TaskRequest(
                request_key=f"proactive:{sub.id}:{event_id}", goal=sub.goal,
                input_refs=list(sub.resources), subject_ref=sub.subject_ref, capability_ref=sub.capability_ref,
                limits=sub.limits, acceptance=Acceptance(required_artifacts=["decision"], checks=[
                    CheckSpec(id="artifact_readable"), CheckSpec(id="decision_schema"),
                    CheckSpec(id="decision_evidence"), CheckSpec(id="recompute_replay")]),
            )
        if sub.capability_ref == "personal_watch@1":
            return TaskRequest(
                request_key=f"proactive:{sub.id}:{event_id}", goal=sub.goal,
                input_refs=[sub.subject_ref], subject_ref=sub.subject_ref, capability_ref=sub.capability_ref,
                limits=sub.limits, acceptance=Acceptance(required_artifacts=["decision"], checks=[
                    CheckSpec(id="artifact_readable"), CheckSpec(id="decision_schema"), CheckSpec(id="decision_evidence")]),
            )
        return TaskRequest(
            request_key=f"proactive:{sub.id}:{event_id}", goal=sub.goal,
            input_refs=list(sub.resources), subject_ref=sub.subject_ref, capability_ref=sub.capability_ref,
            limits=sub.limits, acceptance=Acceptance(required_artifacts=["data_card"], checks=[
                CheckSpec(id="artifact_readable"), CheckSpec(id="data_card_schema"), CheckSpec(id="stats_replay")]),
        )

    @staticmethod
    def _origin(sub, event_id):
        return TaskOrigin(agent_role=AgentRole.PROACTIVE, agent_profile_ref="proactive@1",
                          run_lane=RunLane.BACKGROUND, trigger_type=TriggerType.EVENT,
                          trigger_ref=event_id, subscription_id=sub.id)

    async def on_event(self, event: Event, *, subscription_id: str | None = None) -> list[TaskRef]:
        if event.type != EventType.EXTERNAL:
            raise ValueError("ProactiveController only accepts external data events")
        if event.payload.get("kind") == "personal_window":
            PersonalWindowEvent.model_validate(event.payload)
        elif event.payload.get("kind") == "source_changed":
            # A scheduled digest targets one subscription, so its payload also
            # carries ``subscription_id`` for ``matches``; validate only our fields.
            SourceChangedEvent.model_validate(event.payload, extra="ignore")
        else:
            DataEvent.model_validate({k: event.payload.get(k) for k in DataEvent.model_fields})
        event = await self.repos.events.append(event)
        out = []
        for sub in await self.repos.subscriptions.list_for_scope(event.scope_id):
            if (subscription_id and sub.id != subscription_id) or not matches(sub, event):
                continue
            now = self.clock()
            if sub.capability_ref == "personal_watch@1":
                window = PersonalWindowEvent.model_validate(event.payload)
                changes = await self.repos.subscriptions.changes(
                    event.scope_id, sub.subject_ref, window.since, window.until, source="mock_calendar")
            baseline = None
            dialogue_allowed = True
            dialogue = getattr(self, "dialogue", None)
            if dialogue is not None and (sub.baseline_ref or card_binding(sub)):
                try:
                    await dialogue.subscription_access(sub)
                except NotFound:
                    dialogue_allowed = False
            if sub.capability_ref == "analysis_watch@1" and dialogue_allowed:
                try:
                    baseline = await self._baseline(sub)
                except (ValueError, NotFound):
                    # The baseline ended: record it for this subscription and keep
                    # going, the other subscriptions still need their decision.
                    baseline = None
            def evaluate(current, tasks, records, usage, versions, paused):
                if current.capability_ref == "analysis_watch@1":
                    baseline_body = baseline.model_dump() if baseline is not None else None
                    allowed = resources_allowed(current, self.policy) and all(
                        self.policy.check_path(Path(v.payload["version_path"]).resolve(),
                                               scope_id=current.scope_id, role=role).allowed
                        for v in versions.values() for role in (AgentRole.MAIN, AgentRole.PROACTIVE)
                    )
                    base_versions = {p: versions[p] for p in current.resources if p in versions}
                    record = decide_analysis(current, event, baseline_body, tasks, records, usage, now,
                                             self.scope_limit, allowed, versions=base_versions)
                    if record.decision == "admit" and not watch_covered(versions):
                        record = record.model_copy(update={"decision": "defer", "reason": "upstream_transform_pending",
                                                          "kind": None})
                elif current.capability_ref == RERUN_CAPABILITY:
                    record = decide_rerun(current, event, tasks, records, usage, versions, paused, now,
                                         self.scope_limit, self.policy)
                elif current.capability_ref == "personal_watch@1":
                    record = decide_personal(current, event, window, changes, tasks, usage, now, self.scope_limit,
                                             resources_allowed(current, self.policy))
                else:
                    record = decide(current, event, tasks, records, usage, now, self.scope_limit,
                                    resources_allowed(current, self.policy))
                    if card_binding(current):
                        latest = versions.get(current.subject_ref)
                        path = event.payload.get("version_path")
                        if record.decision == "admit":
                            if latest is None or latest.id != event.id or not path:
                                record = record.model_copy(update={"decision": "skip", "reason": "source_revision_superseded", "kind": None})
                            elif not all(self.policy.check_path(Path(path).resolve(), scope_id=current.scope_id, role=role).allowed
                                         for role in (AgentRole.MAIN, AgentRole.PROACTIVE)):
                                record = record.model_copy(update={"decision": "skip", "reason": "resource_permission_revoked", "kind": None})
                            elif not watch_covered(versions):
                                record = record.model_copy(update={"decision": "defer", "reason": "upstream_transform_pending", "kind": None})
                        if path:
                            record.input_snapshot["source_versions"] = {event.subject_ref: {
                                "path": path, "sha256": event.payload["sha256"], "revision": event.seq}}
                task = None
                if record.decision == "admit" and not dialogue_allowed:
                    return record.model_copy(update={"decision": "skip", "reason": "resource_permission_revoked", "kind": None}), None
                if record.decision == "admit" and paused:
                    return record.model_copy(update={"decision": "defer", "reason": "paused", "kind": None}), None
                if record.decision == "admit":
                    if current.capability_ref in {"analysis_watch@1", "personal_watch@1"}:
                        record.input_snapshot["subscription"] = current.watch_context()
                    task = self.tasks.prepare(self._request(current, event.id),
                        Actor(scope_id=current.scope_id, actor_id=current.owner_id), self._origin(current, event.id))
                    previous = [t for t in tasks if t.subscription_id == current.id and t.status == TaskStatus.SUCCEEDED]
                    if previous:
                        task.source_task_id = max(previous, key=lambda t: t.updated_at).id
                    if event.source == "scheduler":
                        task.trigger_type = TriggerType.SCHEDULE
                    record.task_id = task.id
                return record, task
            record = await self.repos.subscriptions.admit(event, sub.id, evaluate, now, with_runtime_state=True)
            if record.task_id:
                out.append(TaskRef.of(await self.repos.tasks.get(event.scope_id, record.task_id)))
        if subscription_id is None:
            await self.repos.subscriptions.mark_processed(event.scope_id, event.id, self.clock())
        return out

    async def _transform_registration(self, actor, task_id):
        task = await self.tasks.get(actor.scope_id, task_id)
        if task.actor_id != actor.actor_id or task.capability_ref != TRANSFORM_CAPABILITY:
            raise NotFound("verified transformation not found")
        if task.status is not TaskStatus.SUCCEEDED or not task.result_ref:
            raise ValueError("only a successful transformation can be registered")
        receipt = await self.tasks.transform._verified_receipt(task, task.result_ref, active_attempt=False)
        logical = receipt.subject_ref
        lineage = receipt.payload["lineage"]
        versions = await self.repos.subscriptions.current_versions(actor.scope_id, [logical])
        event = versions.get(logical)
        try:
            existing = await self.repos.subscriptions.get(actor.scope_id, chain_identity(actor.scope_id, logical))
        except NotFound:
            existing = None
        if not event or not await self._transform_source_allowed(actor.scope_id, event):
            state = "unavailable"
        elif existing:
            if (existing.owner_id != actor.actor_id or existing.baseline_ref != task.result_ref
                    or not active(existing, self.clock())):
                state = "unavailable"
            else:
                paused = await self.repos.events.pauses()
                state = "stopped" if f"subscription:{existing.id}" in paused else "active"
        elif event.payload.get("lineage", {}).get("run_key") != lineage["run_key"]:
            state = "unavailable"
        else:
            state = "available"
        return task, receipt, existing, event, state

    async def transform_registration(self, actor, task_id):
        _, receipt, _, event, state = await self._transform_registration(actor, task_id)
        view = {"state": state, "can_register": state == "available", "can_stop": state == "active"}
        if state in {"active", "stopped"}:
            view["output_revision"] = event.seq
            if state == "active":
                progress = await self.transform_status(actor.scope_id, [receipt.subject_ref])
                view["progress"] = progress["reason"] if progress else "current"
        return view

    async def pause_transform(self, actor, task_id, paused):
        _, _, sub, _, state = await self._transform_registration(actor, task_id)
        if state not in {"active", "stopped"}:
            raise ValueError("this transformation has no available registration")
        await self.repos.events.set_pause(f"subscription:{sub.id}", paused, self.clock())
        if not paused:
            await self._catch_up_transform(sub)
        return await self.transform_registration(actor, task_id)

    async def _catch_up_transform(self, sub):
        latest = await self.repos.subscriptions.current_versions(sub.scope_id, sub.resources)
        if latest:
            await self.on_event(max(latest.values(), key=lambda row: row.seq), subscription_id=sub.id)

    async def register_transform(self, actor, task_id):
        task, receipt, existing, event, state = await self._transform_registration(actor, task_id)
        if state in {"active", "stopped"}:
            if state == "active":
                await self._catch_up_transform(existing)
            return existing
        if state == "unavailable":
            if event and not await self._transform_source_allowed(actor.scope_id, event):
                raise PermissionError("the transformation is no longer authorized")
            raise ValueError("register the current published transformation")
        logical, lineage = receipt.subject_ref, receipt.payload["lineage"]
        now = self.clock()
        sub = Subscription(
            id=chain_identity(actor.scope_id, logical), scope_id=actor.scope_id, owner_id=actor.actor_id,
            subject_ref=logical, goal=f"Refresh {Path(logical).name} when a registered input changes",
            capability_ref=RERUN_CAPABILITY, event_filter={"source": VERSION_SOURCE}, delivery_mode="silent",
            resources=sorted(lineage["input_versions"]), limits=self.tasks._config.default_limits,
            daily_budget=default_daily_budget(), baseline_ref=task.result_ref, created_at=now, updated_at=now,
            watch={"pipeline_version": lineage["pipeline_version"], "initial_run_key": lineage["run_key"]},
        )
        stored = await self.repos.subscriptions.register_transform_chain(sub)
        if stored.baseline_ref != sub.baseline_ref or not active(stored, now):
            raise ValueError("a different or inactive transformation already owns this name")
        await self._catch_up_transform(stored)
        return stored

    async def transform_status(self, scope_id, paths, *, foreground_actor=None):
        return await self._transform_status(scope_id, paths, frozenset(), foreground_actor)

    async def _transform_status(self, scope_id, paths, visited, foreground_actor=None):
        if self.versions is None:
            return None
        versions = await self.repos.subscriptions.current_versions(scope_id, list(paths))
        selected = None
        for logical, event in sorted(versions.items()):
            lineage = event.payload.get("lineage")
            if not lineage:
                continue
            state = await self._transform_state(scope_id, logical, event, lineage, visited, foreground_actor)
            if state is None:
                continue
            if state["reason"] == "forbidden":
                return state
            if selected is None or (selected["reason"] == "upstream_transform_pending"
                                    and state["reason"] == "upstream_transform_failed"):
                selected = state
        return selected

    async def _transform_state(self, scope_id, logical, event, lineage, visited, foreground_actor=None):
        if logical in visited:
            return {"reason": "forbidden"}
        try:
            sub = await self.repos.subscriptions.get(scope_id, chain_identity(scope_id, logical))
        except NotFound:
            # A private foreground publication is a fixed snapshot. A registered
            # chain below always keeps the independent background checks.
            dialogue = getattr(self, "dialogue", None)
            if foreground_actor is not None and foreground_actor.scope_id == scope_id:
                try:
                    if dialogue is not None:
                        await dialogue.check_source_version(foreground_actor, event, foreground=True)
                        return None
                    # The isolated parser has the same persisted admission and
                    # version records, but does not instantiate Dialogue.
                    from ..dialogue_attachments import foreground_table

                    if await foreground_table(self.versions, self.repos, foreground_actor, event.subject_ref):
                        if await self._transform_source_allowed(scope_id, event, roles=(AgentRole.MAIN,)):
                            return None
                        return {"reason": "forbidden"}
                except NotFound:
                    return {"reason": "forbidden"}
            return None if await self._transform_source_allowed(scope_id, event) else {"reason": "forbidden"}

        if not await self._transform_source_allowed(scope_id, event):
            return {"reason": "forbidden"}

        inputs = await self.repos.subscriptions.current_versions(scope_id, sub.resources)
        for version in inputs.values():
            if not await self._transform_source_allowed(scope_id, version):
                return {"reason": "forbidden"}
        nested = await self._transform_status(scope_id, sub.resources, visited | {logical})
        if nested and nested["reason"] == "forbidden":
            return nested
        expected = lineage_for(scope_id, logical, sub.watch["pipeline_version"], version_vector(inputs), sub.id)
        if nested is None and lineage["run_key"] == expected["run_key"]:
            return None

        state = {
            "reason": "upstream_transform_pending", "logical_path": logical, "chain_id": sub.id,
            "run_key": expected["run_key"], "output_revision": event.seq,
            "input_revisions": {p: row.seq for p, row in inputs.items()},
        }
        if nested and nested["reason"] == "upstream_transform_failed":
            return state | {
                "reason": "upstream_transform_failed", "task_id": nested["task_id"],
                "failure_event_id": nested["failure_event_id"], "error_code": nested["error_code"],
                "failure_chain_id": nested.get("failure_chain_id", nested["chain_id"]),
                "failure_logical_path": nested.get("failure_logical_path", nested["logical_path"]),
            }

        failure = await self.repos.subscriptions.transform_failure(scope_id, logical, expected["run_key"])
        if failure is not None:
            state.update(reason="upstream_transform_failed", task_id=failure.task_id,
                         failure_event_id=failure.id, error_code=failure.payload["error_code"])
        return state

    async def _transform_source_allowed(self, scope_id, event, *, roles=(AgentRole.MAIN, AgentRole.PROACTIVE)):
        physical = Path(event.payload["version_path"])
        for role in roles:
            if (not self.versions.allowed(scope_id, physical, role)
                    or not await self.versions.derived_allowed(scope_id, event, role)):
                return False
        return True

    async def watch_commit(self, task):
        sub = await self.repos.subscriptions.get(task.scope_id, task.subscription_id)
        current = await self.repos.subscriptions.current_versions(task.scope_id, sub.resources)
        if task.capability_ref == "data_card@1" and not card_binding(sub):
            return None
        if not card_binding(sub) and not any(event.payload.get("lineage") for event in current.values()):
            return None
        rows = await self.repos.subscriptions.decisions(task.scope_id, sub.id)
        row = next((row for row in rows if row.task_id == task.id), None)
        expected = (row.input_snapshot.get("source_versions") if row else None) or {}
        allowed = (active(sub, self.clock()) and resources_allowed(sub, self.policy)
                   and all(p in current and current[p].seq == v["revision"] for p, v in expected.items())
                   and not await self.transform_status(task.scope_id, sub.resources))
        return WatchCommit(tuple(sub.resources), {p: v["revision"] for p, v in expected.items()}, allowed)

    async def revoke(self, scope_id, subscription_id):
        return await self.tasks.revoke_subscription(scope_id, subscription_id)
