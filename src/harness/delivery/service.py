"""Freshness, permission checks and pointer-only handoff to Main."""
import json
from pathlib import Path
import re

from ..contracts import (
    Action, ActionStatus, Actor, AgentRole, Artifact, ErrorCode, Event, EventType, HarnessError, InjectedMaterial, MemoryKind, NoticeReservation,
    NotFound, TaskStatus, utcnow,
)
from ..personal.analysis_types import BaselineBody
from ..personal.decision import read_decision, read_recompute
from ..personal.habits import query_fingerprint
from ..personal.memory import MemoryService
from ..personal.observation import WATCH_CAPABILITIES, watch_keywords
from ..personal.transform_types import FAILURE_SOURCE, RERUN_CAPABILITY
from ..personal.watch_delivery import watch_item
from ..personal.data_cards import card_binding, numeric_profile, summarize_profile
from ..tasks.proactive_controller import active, resources_allowed
from ..storage.runtime_controls import pause_keys
from .rules import ATTEMPT_SOURCE, RESULT_SOURCE, ROUTING_SOURCE, auto_delivery_allowed, delivery_item, versions_are_current
from ..tools.connectors.files import ArtifactsReadConnector, _failed

_TASK_ARTIFACT = re.compile(r"^task_[0-9a-f]{32}/")
_TRANSFORM_FAILURE = "transform_failure_"
_READ_PRODUCERS = frozenset({"files.read", "data.profile", "data.query"})


def source_task_id(source_ref: str) -> str:
    task_ref = source_ref.removeprefix("task:")
    parent, _, index = task_ref.rpartition(":proposal:")
    return parent if parent and index.isdecimal() else task_ref


def artifact_tasks(artifact):
    tasks = {source_task_id(source) for source in artifact.source_refs if source.startswith("task:")}
    if artifact.task_id:
        tasks.add(artifact.task_id)
    if artifact.name and _TASK_ARTIFACT.match(artifact.name):
        tasks.add(artifact.name.split("/", 1)[0])
    return tasks


def _file_sources(refs) -> set[Path]:
    return {Path(ref[5:].removeprefix("//")).expanduser().resolve() for ref in refs if ref.startswith("file:")}


def query_csv_sources(artifact: Artifact) -> set[Path] | None:
    """Sources of a connector query CSV. A recompute artifact has no sql: marker."""
    if (artifact.media_type == "text/csv" and (artifact.name or "").startswith("query/")
            and any(ref.startswith("sql:") for ref in artifact.source_refs)):
        return _file_sources(artifact.source_refs)
    return None


class AuthorizedArtifactReadConnector(ArtifactsReadConnector):
    def __init__(self, artifacts, delivery):
        super().__init__(artifacts)
        self.delivery = delivery

    async def execute(self, call):
        artifact_id = str(call.args.get("artifact_id", ""))
        try:
            metadata = await self.delivery.repos.artifacts.get(call.scope_id, artifact_id)
        except NotFound:
            return _failed(ErrorCode.NOT_FOUND, f"no such artifact: {artifact_id}")
        if not await self.delivery.artifact_permitted(metadata):
            return _failed(ErrorCode.NOT_FOUND, f"no such artifact: {artifact_id}")
        return await super().execute(call)


async def verified_result(repos, task, result_ref):
    if task.status != TaskStatus.SUCCEEDED or task.result_ref != result_ref:
        return None
    verified = await repos.verifications.list_for_task(task.id)
    return next((v for v in verified if v.status == "passed" and v.result_ref == result_ref), None)


async def result_sources_allowed(repos, policy, task):
    if task.capability_ref != "analysis_watch@1":
        return True
    records = await repos.subscriptions.decisions(task.scope_id, task.subscription_id)
    record = next((r for r in records if r.task_id == task.id), None)
    if record is None:
        return False
    return paths_allowed(policy, task.scope_id, (v["path"] for v in record.input_snapshot.get("source_versions", {}).values()))


def paths_allowed(policy, scope_id, paths):
    return all(policy.check_path(Path(path).resolve(), scope_id=scope_id, role=role).allowed
               for path in paths for role in (AgentRole.PROACTIVE, AgentRole.MAIN))


class DeliveryService:
    def __init__(self, repos, artifacts, policy, *, memory: MemoryService, suggestions=None, clock=utcnow):
        self.repos, self.artifacts, self.policy, self.clock = repos, artifacts, policy, clock
        self.memory = memory
        self.suggestions = suggestions
        self.versions = None
        self.transform_status = None

    async def prepare(self, task, outcome):
        if not task.subscription_id or outcome.status != TaskStatus.SUCCEEDED:
            return None
        sub = await self.repos.subscriptions.get(task.scope_id, task.subscription_id)
        if (task.capability_ref in {"analysis_watch@1", "data_card@1"} and self.transform_status
                and await self.transform_status(task.scope_id, sub.resources)):
            return None
        records = await self.repos.subscriptions.decisions(task.scope_id, sub.id)
        record = next(r for r in records if r.task_id == task.id)
        if task.capability_ref in WATCH_CAPABILITIES:
            decision = await read_decision(self.artifacts, task, outcome.result_ref)
            recompute = None
            if task.capability_ref == "analysis_watch@1":
                recompute = await read_recompute(self.repos, self.artifacts, task)
            keywords = []
            if decision.decision == "propose_notify":
                keywords = await watch_keywords(self.repos, self.memory, sub, record)
            allowed = resources_allowed(sub, self.policy) and self.policy.check_path(
                Path(sub.subject_ref).resolve(), scope_id=task.scope_id, role=AgentRole.MAIN).allowed
            return watch_item(task.model_copy(update={"result_ref": outcome.result_ref}), sub, record, decision,
                              recompute, self.clock(), keywords=keywords, allowed=allowed)
        card = json.loads((await self.artifacts.read(outcome.result_ref,
            Actor(scope_id=task.scope_id, actor_id=task.actor_id))).content)
        return delivery_item(task.model_copy(update={"result_ref": outcome.result_ref}), sub, record,
                             card, self.clock(), allowed=resources_allowed(sub, self.policy))

    def _subject_permitted(self, sub, subject_ref, now):
        return (active(sub, now) and resources_allowed(sub, self.policy)
                and self.policy.check_path(Path(subject_ref).resolve(), scope_id=sub.scope_id,
                                           role=AgentRole.MAIN).allowed)

    def item_permitted(self, sub, item, now):
        return (self._subject_permitted(sub, item.subject_ref, now)
                and paths_allowed(self.policy, item.scope_id, (v.path for v in item.source_versions.values())))

    async def _registered_paths_permitted(self, scope_id, paths, role):
        if self.versions is None:
            return True
        for value in paths:
            path = Path(value).expanduser().resolve()
            if path.suffix.lower() != ".parquet":
                continue
            if path.is_relative_to(self.versions.root):
                event = await self.versions.subscriptions.version_registration(scope_id, str(path))
                if event is None:
                    return False
            else:
                versions = await self.versions.subscriptions.current_versions(scope_id, [str(path)])
                event = versions.get(str(path))
            if event and not await self.versions.derived_allowed(scope_id, event, role):
                return False
        return True

    async def task_permitted(self, task, *, require_read_sources=False):
        """Recheck grants for a task or artifact, including frozen Watch inputs."""
        dialogue = getattr(self, "dialogue", None)
        try:
            if dialogue is not None:
                await dialogue.check_task(Actor(scope_id=task.scope_id, actor_id=task.actor_id), task)
            if task.subscription_id:
                sub = await self.repos.subscriptions.get(task.scope_id, task.subscription_id)
                if dialogue is not None:
                    await dialogue.subscription_access(sub)
        except NotFound:
            return False
        if task.subscription_id:
            return (self._subject_permitted(sub, task.subject_ref, self.clock())
                    and await result_sources_allowed(self.repos, self.policy, task)
                    and await self._registered_paths_permitted(task.scope_id, sub.resources, task.agent_role))
        paths = {ref.removeprefix("file:").removeprefix("//")
                 for ref in task.input_refs if ref.startswith("file:")}
        actor = Actor(scope_id=task.scope_id, actor_id=task.actor_id)
        for action in await self.repos.actions.list_for_task(task.id):
            if action.tool not in {"data.connect", "data.profile", "files.read"} or action.status is not ActionStatus.SUCCEEDED:
                continue
            if not action.args_ref:
                if require_read_sources:
                    return False
                continue
            try:
                arguments = await self.artifacts.read(action.args_ref, actor)
                path = json.loads(arguments.content)["path"]
                if require_read_sources and (not isinstance(path, str) or not Path(path).is_absolute()):
                    return False
                paths.add(path)
            except NotFound:
                return False
            except (HarnessError, OSError, ValueError, TypeError, KeyError):
                if require_read_sources:
                    return False
                raise
        return (all(self.policy.check_path(Path(path).expanduser().resolve(), scope_id=task.scope_id,
                                          role=task.agent_role).allowed for path in paths)
                and await self._registered_paths_permitted(task.scope_id, paths, task.agent_role))

    async def task_id_permitted(self, scope_id, task_id, *, require_read_sources=False):
        try:
            task = await self.repos.tasks.get(scope_id, task_id)
        except NotFound:
            return False
        return await self.task_permitted(task, require_read_sources=require_read_sources)

    async def _read_producers(self, artifact, source_refs) -> list[Action]:
        if not artifact.task_id:
            return []
        producer_ids = {ref.removeprefix("action:") for ref in source_refs if ref.startswith("action:")}
        profile = artifact.media_type == "application/json" and (artifact.name or "").startswith("data-result-act_")
        legacy_profile_id = artifact.name.removeprefix("data-result-") if profile and not source_refs else None
        if not producer_ids and legacy_profile_id is None:
            return []
        return [
            action for action in await self.repos.actions.list_for_task(artifact.task_id)
            if action.task_id == artifact.task_id and action.read_only
            and (
                (action.id in producer_ids and action.tool in _READ_PRODUCERS)
                or (action.id == legacy_profile_id and action.tool == "data.profile")
            )
        ]

    async def _subscription_query_sources_permitted(self, task, paths, *, complete: bool) -> bool:
        try:
            sub = await self.repos.subscriptions.get(task.scope_id, task.subscription_id)
            if not paths or not complete:
                # Legacy query CSVs did not record the complete catalog.
                # Require all durable connections when its exact set is unknown.
                actor = Actor(scope_id=task.scope_id, actor_id=task.actor_id)
                paths = set(paths)
                for action in await self.repos.actions.list_for_task(task.id):
                    if action.tool != "data.connect" or action.status is not ActionStatus.SUCCEEDED:
                        continue
                    if not action.args_ref:
                        return False
                    stored = await self.artifacts.read(action.args_ref, actor)
                    args = json.loads(stored.content)
                    physical = Path(args["path"])
                    if not physical.is_absolute():
                        return False
                    paths.add(physical.resolve())
                    if logical := args.get("logical_source"):
                        if not Path(logical).is_absolute():
                            return False
                        paths.add(Path(logical).resolve())
                if not all(self.policy.check_path(path, scope_id=task.scope_id, role=task.agent_role).allowed
                           for path in paths):
                    return False
                if not await self._registered_paths_permitted(task.scope_id, paths, task.agent_role):
                    return False
            resources = {Path(ref).expanduser().resolve() for ref in sub.resources}
            for path in paths:
                if path not in resources:
                    logical = await self.repos.subscriptions.version_subject(task.scope_id, str(path))
                    if not logical or Path(logical).resolve() not in resources:
                        return False
            return bool(paths) and active(sub, self.clock())
        except (HarnessError, OSError, ValueError, RuntimeError, TypeError, KeyError):
            return False

    async def artifact_permitted(self, artifact, *, require_read_sources=False):
        tasks = {}
        for task_id in artifact_tasks(artifact):
            try:
                task = await self.repos.tasks.get(artifact.scope_id, task_id)
            except NotFound:
                return False
            if not await self.task_permitted(task, require_read_sources=require_read_sources):
                return False
            tasks[task_id] = task

        source = artifact
        if (artifact.task_id and artifact.media_type == "application/json"
                and (artifact.name or "").startswith("query/") and len(artifact.source_refs) == 1
                and artifact.source_refs[0].startswith("art_")):
            try:
                table = await self.repos.artifacts.get(artifact.scope_id, artifact.source_refs[0])
            except NotFound:
                return False
            if table.task_id != artifact.task_id or table.media_type != "text/csv":
                return False
            source = table
        producers = await self._read_producers(artifact, source.source_refs)
        if any(action.status is not ActionStatus.SUCCEEDED for action in producers):
            return False

        owner = tasks.get(artifact.task_id)
        if owner is None and len(tasks) == 1:
            owner = next(iter(tasks.values()))
        role = owner.agent_role if owner else AgentRole.MAIN
        try:
            paths = _file_sources(source.source_refs)
            query_paths = query_csv_sources(source) if owner and owner.subscription_id else None
        except (OSError, ValueError, RuntimeError):
            return False
        if query_paths is not None:
            complete = any(action.tool == "data.query" for action in producers)
            if not await self._subscription_query_sources_permitted(owner, query_paths, complete=complete):
                return False
        return (all(self.policy.check_path(path, scope_id=artifact.scope_id, role=role).allowed for path in paths)
                and await self._registered_paths_permitted(artifact.scope_id, paths, role))

    async def memory_permitted(self, record, *, actor=None):
        dialogue = getattr(self, "dialogue", None)
        if actor is not None and dialogue is not None:
            try:
                await dialogue.memory_owner(actor, record)
            except NotFound:
                return False
        if dialogue is not None and record.observations:
            from ..personal.dialogue_memory import observations_available
            return actor is not None or await observations_available(dialogue, record)
        if not record.source_ref.startswith("task:"):
            return True
        if record.kind is MemoryKind.EPISODE:
            _, sources = await self.authorized_history(record.scope_id, episodes=(record,))
            return record.source_ref in sources
        return await self.task_id_permitted(record.scope_id, source_task_id(record.source_ref))

    def subscription_permitted(self, sub):
        return self._subject_permitted(sub, sub.subject_ref, self.clock())

    def admission_permitted(self, sub, admission):
        return (self.subscription_permitted(sub)
                and paths_allowed(self.policy, sub.scope_id,
                                  (entry["path"] for entry in admission.input_snapshot.get("source_versions", {}).values())))

    async def authorized_history(self, scope_id, *, subscription_id=None, episodes=()):
        items = await self.repos.delivery.list(scope_id)
        subscriptions = await self.repos.subscriptions.list_for_scope(scope_id)
        by_id = {sub.id: sub for sub in subscriptions if subscription_id is None or sub.id == subscription_id}
        now = self.clock()
        visible = [item for item in items if item.subscription_id in by_id and item.status != "cancelled"
                   and self.item_permitted(by_id[item.subscription_id], item, now)]
        sources = {f"task:{item.task_id}" for item in visible}
        calendar_ids = {sub.id for sub in by_id.values() if sub.capability_ref == "personal_watch@1"
                        and self._subject_permitted(sub, sub.subject_ref, now)}
        if calendar_ids:
            # Legacy calendar episodes can predate the Inbox. They have no physical dataset versions.
            linked = {f"task:{item.task_id}" for item in items}
            sources.update(row.source_ref for row in episodes
                           if row.kind == MemoryKind.EPISODE and row.source_ref.startswith("task:")
                           and row.source_ref not in linked and "watch" in row.tags
                           and calendar_ids.intersection(row.tags))
        return visible, sources

    async def _actor_can_use_result(self, sub, actor_id):
        if sub.owner_id != actor_id:
            return False
        return not (await self.repos.events.pauses()).intersection(pause_keys(sub.scope_id, sub.id, actor_id=actor_id))

    async def accessible(self, scope_id, item, *, explicit=False, now=None, actor_id=None):
        if now is None:
            now = self.clock()
        sub = await self.repos.subscriptions.get(scope_id, item.subscription_id)
        if actor_id is not None and not await self._actor_can_use_result(sub, actor_id):
            return False
        dialogue = getattr(self, "dialogue", None)
        if dialogue is not None:
            try:
                await dialogue.subscription_access(sub)
            except NotFound:
                return False
        if not self.item_permitted(sub, item, now):
            return False
        if not await self._registered_paths_permitted(scope_id, sub.resources, AgentRole.MAIN):
            return False
        task = await self.repos.tasks.get(scope_id, item.task_id)
        verdict = await verified_result(self.repos, task, item.result_ref)
        if verdict is None:
            return False
        if explicit:
            return True
        if card_binding(sub) and sub.delivery_mode == "silent":
            return False
        if (task.capability_ref in {"analysis_watch@1", "data_card@1"} and self.transform_status
                and await self.transform_status(scope_id, sub.resources)):
            return False
        if item.valid_until <= now or task.result_expires_at is None or task.result_expires_at <= now:
            return False
        if item.source_versions:
            current = await self.repos.subscriptions.current_versions(scope_id, list(item.source_versions))
            return versions_are_current(item, current)
        if task.capability_ref == "personal_watch@1":
            evidence = next(c.evidence_refs for c in verdict.checks if c.id == "decision_evidence")
            return await self._calendar_current(item, sub, evidence, now)
        latest = await self.repos.subscriptions.latest_event(scope_id, item.subject_ref)
        if task.capability_ref == "analysis_watch@1":
            return await self._analysis_current(item, latest)
        return latest is not None and latest.payload.get("data_version") == item.data_version

    async def _calendar_current(self, item, sub, evidence, now):
        # The verifier persisted the references it resolved from this particular decision.
        changes = await self.repos.subscriptions.changes(item.scope_id, item.subject_ref, sub.created_at, now,
                                                        source="mock_calendar")
        cited = {ref.removeprefix("event:") for ref in evidence if ref.startswith("event:")}
        referenced = [(e.payload["item_id"], e.payload["version"]) for e in changes if e.id in cited]
        newest = {}
        for event in changes:
            key, version = event.payload["item_id"], event.payload["version"]
            newest[key] = max(version, newest.get(key, 0))
        return len(referenced) == len(cited) and all(newest[key] == version for key, version in referenced)

    async def _analysis_current(self, item, latest):
        if latest is None:
            return False
        if latest.payload.get("kind") == "source_changed":
            return latest.payload["sha256"] == item.data_version
        # Some subjects also have unrelated external events. Read up to the observed high-water mark.
        version, after = None, 0
        while after < latest.seq:
            page = await self.repos.events.list(item.scope_id, after_seq=after)
            for event in page:
                if (event.seq <= latest.seq and event.type == EventType.EXTERNAL and event.subject_ref == item.subject_ref
                        and event.payload.get("kind") == "source_changed"):
                    version = event.payload["sha256"]
            after = page[-1].seq
        return version == item.data_version

    async def _inbox_items(self, scope_id):
        return [item for item in await self.repos.delivery.list(scope_id)
                if item.mode != "silent" and item.status != "cancelled"]

    async def inbox(self, scope_id):
        return [item for item in await self._inbox_items(scope_id) if await self.accessible(scope_id, item)]

    async def _transform_failures(self, scope_id, now):
        if self.transform_status is None:
            return []
        rows = []
        for chain in await self.repos.subscriptions.list_for_scope(scope_id):
            if chain.capability_ref != RERUN_CAPABILITY or not self._subject_permitted(chain, chain.subject_ref, now):
                continue
            if not paths_allowed(self.policy, scope_id, chain.resources):
                continue
            state = await self.transform_status(scope_id, [chain.subject_ref])
            if not state or state["reason"] != "upstream_transform_failed" or state["chain_id"] != chain.id:
                continue
            failure = await self.repos.subscriptions.event(scope_id, state["failure_event_id"])
            if (failure.source != FAILURE_SOURCE or failure.subject_ref != chain.subject_ref
                    or failure.payload["run_key"] != state["run_key"] or failure.task_id != state["task_id"]):
                continue
            task = await self.repos.tasks.get(scope_id, state["task_id"])
            if task.status != TaskStatus.FAILED or task.subscription_id != chain.id:
                continue
            latest = state["output_revision"]
            summary = "当前输入转换失败。"
            summary += f"最近成功的清洗版本为 {latest}。" if latest is not None else "尚无成功的清洗版本。"
            item_id = _TRANSFORM_FAILURE + state["run_key"]
            rows.append({
                "id": item_id, "kind": "transform_failure",
                "task_id": task.id, "subscription_id": chain.id, "subject_ref": chain.subject_ref,
                "topic": "数据转换失败", "summary": summary, "created_at": failure.occurred_at.isoformat(),
                "status": await self.repos.delivery.failure_status(scope_id, item_id), "mode": "digest",
                "upstream_transform": state,
            })
        return rows

    async def inbox_view(self, scope_id, *, delivery_history=False, now=None):
        items = await self._inbox_items(scope_id)
        events = await self.repos.events.latest_notice_events(
            scope_id, {item.id for item in items}, (ATTEMPT_SOURCE, RESULT_SOURCE, ROUTING_SOURCE),
        ) if items else {}
        rows = []
        for item in items:
            event = events.get(item.id)
            if delivery_history and event is None:
                continue
            if not await self.accessible(scope_id, item, explicit=delivery_history, now=now):
                continue
            view = item.model_dump(mode="json")
            if event:
                status = event.payload["status"]
                delivery = {"channel": "feishu", "status": status}
                reason = event.payload.get("reason")
                if reason is None:
                    reason = {"unknown": "receipt_unconfirmed",
                              "manual_confirmation_required": "automatic_replay_stopped"}.get(status)
                if reason is not None:
                    delivery["reason"] = reason
                view["delivery"] = delivery
                if delivery_history:
                    view["delivery_event_at"] = event.occurred_at.isoformat()
            rows.append(view)
        if not delivery_history:
            rows.extend(await self._transform_failures(scope_id, self.clock() if now is None else now))
        return rows

    async def reserve_notice(self, request, *, initial_attempt: Event | None = None):
        items = await self.repos.delivery.list(request.scope_id)
        item = next((i for i in items if i.result_ref == request.result_ref), None)
        if item is None or not await self.accessible(request.scope_id, item):
            return NoticeReservation(outcome="suppressed", dedup_key=request.dedup_key, reason="result unavailable")
        if request.dedup_key != item.dedup_key:
            raise ValueError("notice must use the result's cross-channel dedup key")
        return await self.repos.delivery.reserve_notice(item, request.channel, self.clock(),
                                                        initial_attempt=initial_attempt)

    async def materials(self, task):
        out = []
        pauses = await self.repos.events.pauses()
        if pauses.intersection(pause_keys(task.scope_id, actor_id=task.actor_id)):
            return out
        recent = await self.repos.tasks.recent_conversation(task.scope_id, task.conversation_id) if task.conversation_id else []
        recent = [entry for entry in recent if entry.actor_id == task.actor_id]
        sources = {ref for t in [task, *recent] for ref in [t.subject_ref, *t.input_refs] if ref}
        text = "\n".join(t.goal for t in [task, *recent]).casefold()
        for item in await self.repos.delivery.list(task.scope_id):
            if f"subscription:{item.subscription_id}" in pauses:
                continue
            if item.status != "pending" or item.notice_reserved:
                continue
            sub = await self.repos.subscriptions.get(task.scope_id, item.subscription_id)
            if (sub.owner_id != task.actor_id or not auto_delivery_allowed(item, sub, self.clock())
                    or not await self.accessible(task.scope_id, item)):
                continue
            words = item.keywords
            if sub.capability_ref not in WATCH_CAPABILITIES:
                words = [Path(item.subject_ref).stem, *sub.focus, *item.keywords]
            related = item.subject_ref in sources or any(word and word.casefold() in text for word in words)
            if not related:
                continue
            out.append(InjectedMaterial(source_task_id=item.task_id, count=1, topic=item.topic[:40],
                importance="high" if item.score >= 7 else "medium" if item.score >= 4 else "low", ref_ids=[item.id]))
        if self.suggestions is not None and len(out) < 3 and task.conversation_id:
            pointer = await self._suggestion_pointer(task, recent)
            if pointer is not None:
                out.append(pointer)
        return out[:3]

    async def _suggestion_pointer(self, task, recent):
        """Inject at most one pending suggestion the user just asked about again."""
        # Only this user's suggestions, and only for a question this user asked.
        pending = await self.suggestions.pending(task.scope_id, Actor(
            scope_id=task.scope_id, actor_id=task.actor_id))
        for previous in [task, *recent] if pending else []:
            found = await self.memory.memories.list(
                task.scope_id, now=self.clock(), kinds=[MemoryKind.ANALYSIS],
                source_ref=f"task:{previous.id}", include_ended=True, limit=1)
            if not found:
                continue
            baseline = BaselineBody.model_validate_json(
                (await self.memory.read(task.scope_id, "harness", found[0].id))[1])
            if baseline.actor_id != task.actor_id:
                continue
            fingerprint = query_fingerprint(
                [source.path for source in baseline.sources], [query.sql for query in baseline.queries])
            match = next((row for row in pending if row.fingerprint == fingerprint), None)
            if match is not None:
                return InjectedMaterial(source_task_id=previous.id, count=1,
                    topic=f"订阅建议：{baseline.question[:30]}", importance="low", ref_ids=[match.id])

    async def _transform_failure(self, scope_id, item_id, now):
        rows = await self._transform_failures(scope_id, now)
        failure = next((row for row in rows if row["id"] == item_id), None)
        if failure is None:
            raise NotFound("transform failure is unavailable")
        return failure

    async def acknowledge(self, scope_id, item_id, status, label, *, label_source, **edit):
        now = self.clock()
        if item_id.startswith(_TRANSFORM_FAILURE):
            return await self.repos.delivery.ack_failure(
                scope_id, item_id, status, label, label_source, now,
                lambda at: self._transform_failure(scope_id, item_id, at), **edit,
            )
        return await self.repos.delivery.ack(
            scope_id, item_id, status, label, label_source, now, authorize=self.item_permitted, **edit,
        )

    async def read(self, scope_id, item_id, *, explicit=False, actor_id=None):
        if explicit and item_id.startswith(_TRANSFORM_FAILURE):
            failure = await self._transform_failure(scope_id, item_id, self.clock())
            if actor_id is not None:
                sub = await self.repos.subscriptions.get(scope_id, failure["subscription_id"])
                if not await self._actor_can_use_result(sub, actor_id):
                    raise NotFound("background result is unavailable")
            return {"notice": "requested", "decision": {"rationale": failure["summary"]}, **failure}
        item = await self.repos.delivery.get(scope_id, item_id)
        if not await self.accessible(scope_id, item, explicit=explicit, actor_id=actor_id):
            raise NotFound("background result is unavailable, expired or superseded")
        task = await self.repos.tasks.get(scope_id, item.task_id)
        content = await self.artifacts.read(item.result_ref, Actor(scope_id=scope_id, actor_id=task.actor_id))
        result = {"notice": "requested" if explicit else "read", "valid_until": item.valid_until.isoformat()}
        body = json.loads(content.content)
        if task.capability_ref in WATCH_CAPABILITIES:
            return {**result, "decision": body}
        subscription = await self.repos.subscriptions.get(scope_id, item.subscription_id)
        if binding := card_binding(subscription):
            return {**result, "data_version": item.data_version, "overview": {
                **binding, "tables": summarize_profile(body), "metrics": numeric_profile(body)}}
        return {**result, "data_version": item.data_version, "card": body}

    async def mention(self, scope_id, item_id, *, actor_id=None):
        item = await self.repos.delivery.get(scope_id, item_id)
        if not await self.accessible(scope_id, item, actor_id=actor_id):
            raise NotFound("background result is unavailable, expired or superseded")
        notice = await self.repos.delivery.reserve_notice(item, "main", self.clock())
        return {"notice": notice.outcome, "valid_until": item.valid_until.isoformat()}
