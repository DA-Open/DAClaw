"""Wire the harness modules into one runnable system.

``build_system`` is the single place where repositories, artifact store,
policy, gateway, verifier, context builder, runner, task service and worker
are put together, so the worker CLI, the API (item 7) and the tests all get
the same wiring (README "Verification, capability packs, profiles").

Permissions come from a YAML file (``DARAOS_HARNESS_POLICY_FILE``)::

    disabled_tools: []            # deployment policy: off for everyone
    users:                        # the user whitelist, per scope_id
      s1:
        main:
          paths: [/data/s1]       # directories files.read may read
          tools: [files.read, artifacts.read, artifacts.write]   # optional, narrows
          ref: grant:s1:main      # optional, recorded on each action
    tokens:                       # API callers (item 7); see api/auth.py
      - sha256: 9f86d0...         # sha256 of the bearer token, never the token
        scope_id: s1
        actor_id: u1
        personal_feishu: true    # optionally allow this private account to verify and save its own bots

The role whitelist comes from the agent profiles and the capability tool
lists from the packs; the file only says what each user allows. A scope with
no entry gets no tools (spec: access is opt-in per user).
"""

from __future__ import annotations

import logging
import os
import re
from collections.abc import Callable, Iterable, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

import yaml

from .agents import AgentRegistry, PackageInstructions, main_role_whitelist
from .capabilities import CapabilityRegistry
from .config import HarnessConfig
from .context.builder import SimpleContextBuilder, WatchResumingContextBuilder
from .context.resume import CheckpointReadGuard, ResumingContextBuilder
from .contracts import AgentRole, FeatureFlags, RunLane, utcnow
from .interfaces import ModelAdapter
from .local_devices import LocalDevices
from .workspace_evidence import WorkspaceEvidence
from .workspace_waits import WorkspaceWaits
from .results import CapabilityVerifier, FileArtifactStore
from .runtime.runner import AgentRunner
from .storage.memory import InMemoryRepositories
from .storage.repositories import Repositories
from .tasks import TaskService, Worker
from .tools import PolicyToolCatalog, ToolGateway, UserGrant, WhitelistPolicy
from .tools.connectors import DataConnector, FeishuSendConnector, data_connectors, p0_connectors
from .tools.connectors.background_results import BackgroundResultsConnector, BackgroundResultsMentionConnector
from .tools.connectors.analysis_workflow import AnalysisWorkflowConnector
from .tools.connectors.charts import ChartsRenderConnector
from .tools.connectors.data_profile import DataProfileConnector
from .tools.connectors.reports import AnalysisWriteConnector, ReportsRenderConnector
from .tools.gateway import READ_TOOLS
from .results.checks.data_card import DataCardChecks
from .results.checks.feishu import FeishuReceiptCheck
from .results.checkers.analysis_time import AnalysisTimeChecks
from .results.verifier import DEFAULT_CHECKERS
from .delivery.dispatcher import NoticeDispatcher, actor_recipient_bindings
from .delivery.service import AuthorizedArtifactReadConnector, DeliveryService
from .tasks.proactive_controller import ProactiveController
from .tasks.recovery import Recovery
from .tasks.scheduler import Scheduler
from .personal.baseline import BaselineWriter
from .personal.dataset_versions import DatasetVersions
from .personal.transform import TransformService
from .personal.decision import WatchChecks
from .personal.habits import HabitDetector
from .personal.memory import MemoryService
from .personal.memory_lookup import MainMemoryLookup
from .personal.recompute import Recomputer
from .personal.suggestions import SuggestionService
from .personal.watch_delivery import WatchAfterCommit
from .personal.calendar_source import MockCalendarSource
from .tools.connectors import MemoryReadConnector, MemorySearchConnector

if TYPE_CHECKING:
    from .storage.postgres import PgRepositories

log = logging.getLogger(__name__)

_POLICY_KEYS = {"disabled_tools", "users", "tokens", "features", "web_watch_accounts"}
_GRANT_KEYS = {"paths", "tools", "ref", "recipients"}
_TOKEN_KEYS = {"sha256", "scope_id", "actor_id"}


class PolicyFileError(ValueError):
    """The permissions file is malformed."""


def _read_features(value: Any) -> dict[str, FeatureFlags]:
    if not isinstance(value, dict) or any(not isinstance(key, str) or not key for key in value):
        raise PolicyFileError("features must map scope_id to feature flags")
    features = {}
    for scope_id, flags in value.items():
        try:
            features[scope_id] = FeatureFlags.model_validate(flags)
        except ValueError as exc:
            raise PolicyFileError(f"features.{scope_id}: {exc}") from None
    return features


def load_policy_file(path: Path | str | None) -> dict[str, Any]:
    """Read and check the permissions YAML. ``None`` means no users at all."""
    if path is None:
        return {"disabled_tools": [], "users": {}, "tokens": []}
    p = Path(path)
    try:
        data = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
    except FileNotFoundError:
        raise PolicyFileError(f"policy file {p} not found") from None
    except yaml.YAMLError as exc:
        raise PolicyFileError(f"{p.name}: invalid YAML: {exc}") from None
    if not isinstance(data, dict):
        raise PolicyFileError(f"{p.name}: expected a mapping at the top level")
    unknown = set(data) - _POLICY_KEYS
    if unknown:
        raise PolicyFileError(f"{p.name}: unknown keys {sorted(unknown)}")
    disabled = data.get("disabled_tools") or []
    if not isinstance(disabled, list) or not all(isinstance(t, str) for t in disabled):
        raise PolicyFileError(f"{p.name}: disabled_tools must be a list of tool names")
    users = data.get("users") or {}
    if not isinstance(users, dict):
        raise PolicyFileError(f"{p.name}: users must map scope_id to roles")
    for scope, by_role in users.items():
        if not isinstance(by_role, dict):
            raise PolicyFileError(f"{p.name}: users.{scope} must map role to a grant")
        for role, grant in by_role.items():
            try:
                AgentRole(role)
            except ValueError:
                raise PolicyFileError(f"{p.name}: users.{scope}: unknown role {role!r}") from None
            if not isinstance(grant, dict) or set(grant) - _GRANT_KEYS:
                raise PolicyFileError(f"{p.name}: users.{scope}.{role} allows only {sorted(_GRANT_KEYS)}")
            for key in ("paths", "tools", "recipients"):
                value = grant.get(key)
                if value is not None and (not isinstance(value, list) or not all(isinstance(v, str) for v in value)):
                    raise PolicyFileError(f"{p.name}: users.{scope}.{role}.{key} must be a list of strings")
    tokens = data.get("tokens") or []
    if not isinstance(tokens, list):
        raise PolicyFileError(f"{p.name}: tokens must be a list")
    seen: set[str] = set()
    for i, entry in enumerate(tokens):
        if (not isinstance(entry, dict) or not _TOKEN_KEYS.issubset(entry)
                or set(entry) - (_TOKEN_KEYS | {"feishu_recipient", "personal_feishu"})):
            raise PolicyFileError(f"{p.name}: tokens[{i}] requires {sorted(_TOKEN_KEYS)} with optional Feishu settings")
        if "personal_feishu" in entry and not isinstance(entry["personal_feishu"], bool):
            raise PolicyFileError(f"{p.name}: tokens[{i}].personal_feishu must be a boolean")
        if not all(isinstance(entry[k], str) and entry[k] for k in _TOKEN_KEYS):
            raise PolicyFileError(f"{p.name}: tokens[{i}] values must be non-empty strings")
        digest = entry["sha256"].lower()
        if len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest):
            raise PolicyFileError(f"{p.name}: tokens[{i}].sha256 must be 64 hex characters (the token's sha256)")
        if digest in seen:
            raise PolicyFileError(f"{p.name}: tokens[{i}] repeats a token")
        seen.add(digest)
    try:
        actor_recipient_bindings(tokens)
    except ValueError as exc:
        raise PolicyFileError(str(exc)) from exc
    spec = {"disabled_tools": disabled, "users": users, "tokens": tokens}
    if "web_watch_accounts" in data:
        accounts = data["web_watch_accounts"]
        if not isinstance(accounts, list) or any(
            not isinstance(account, str) or not re.fullmatch(r"[0-9a-f]{64}", account)
            for account in accounts
        ):
            raise PolicyFileError(f"{p.name}: web_watch_accounts must list account IDs from personal settings")
        spec["web_watch_accounts"] = accounts
    if "features" in data:
        _read_features(data["features"])
        spec["features"] = data["features"]
    return spec


def user_grants(spec: Mapping[str, Any]) -> dict[str, dict[str, UserGrant]]:
    out: dict[str, dict[str, UserGrant]] = {}
    for scope, by_role in (spec.get("users") or {}).items():
        out[scope] = {}
        for role, grant in by_role.items():
            tools = grant.get("tools")
            recipients = grant.get("recipients")
            out[scope][role] = UserGrant(
                tools=frozenset(tools) if tools is not None else None,
                recipients=frozenset(recipients) if recipients is not None else None,
                paths=tuple(grant.get("paths") or ()),
                ref=grant.get("ref") or f"grant:{scope}:{role}",
            )
    return out


@dataclass
class HarnessSystem:
    config: HarnessConfig
    repos: Repositories
    artifacts: FileArtifactStore
    agents: AgentRegistry
    capabilities: CapabilityRegistry
    policy: WhitelistPolicy
    gateway: ToolGateway
    verifier: CapabilityVerifier
    builder: ResumingContextBuilder
    runner: AgentRunner
    tasks: TaskService
    proactive: ProactiveController
    delivery: DeliveryService
    dispatcher: NoticeDispatcher
    scheduler: Scheduler
    memory: MemoryService
    main_memories: MainMemoryLookup
    suggestions: SuggestionService
    habits: HabitDetector
    _data: DataConnector
    transform: TransformService
    dialogue: object | None = None
    personal_models: object | None = field(default=None, repr=False)
    feishu_bots: object | None = field(default=None, repr=False)
    web_watches: object | None = field(default=None, repr=False)
    scheduled_tasks: object | None = field(default=None, repr=False)
    research_archive: object | None = field(default=None, repr=False)
    research_evaluations: object | None = field(default=None, repr=False)
    local_devices: LocalDevices | None = field(default=None, repr=False)
    _features: dict[str, FeatureFlags] = field(default_factory=dict, repr=False)
    _owned_pg: PgRepositories | None = field(default=None, repr=False)
    clock: Callable[[], datetime] = utcnow

    def features_for(self, scope_id: str) -> FeatureFlags:
        return self._features.get(scope_id, FeatureFlags())

    @asynccontextmanager
    async def lifespan(self):
        """Check and close the PostgreSQL store created by this system.

        Explicitly injected repositories remain the caller's responsibility.
        A configured database failure is reported before serving or claiming
        tasks; it never selects an empty in-memory store instead.
        """
        try:
            if self._owned_pg is not None:
                await self._owned_pg.check_ready()
            pilot = self.config.pilot_clock
            if pilot is not None:
                log.warning("pilot clock active for %s/%s", pilot.scope_id, pilot.actor_id)
            yield self
        finally:
            self._data.close()
            if self._owned_pg is not None:
                await self._owned_pg.close()

    def worker(self, *, lanes=(RunLane.FOREGROUND,), worker_id: str | None = None,
               capabilities: Iterable[str] | None = None) -> Worker:
        worker = Worker(
            self.tasks,
            self.builder,
            self.runner,
            self.agents,
            lanes=lanes,
            capabilities=capabilities,
            heartbeat_interval_sec=self.config.heartbeat_interval_sec,
            release_attempt=self._data.release,
            worker_id=worker_id,
            grant_refs=lambda task: [
                g.ref
                for g in [self.policy.user_grant(task.scope_id, task.agent_role)]
                if g is not None and g.ref
            ],
        )
        worker.transform = self.transform
        return worker


def build_system(
    config: HarnessConfig,
    model: ModelAdapter,
    *,
    repos: Repositories | None = None,
    policy_spec: Mapping[str, Any] | None = None,
    clock: Callable[[], datetime] = utcnow,
    system_clock: Callable[[], datetime] | None = None,
) -> HarnessSystem:
    """Wire modules over an injected store, configured PostgreSQL, or memory.

    Application entry points must enter the returned system's ``lifespan``
    to initialize and close any database pool this function creates.
    """
    runtime_clock = system_clock or clock
    agents = AgentRegistry.builtin()
    capabilities = CapabilityRegistry.builtin()
    spec = policy_spec if policy_spec is not None else load_policy_file(config.policy_file)
    features = _read_features(spec.get("features", {}))
    policy = WhitelistPolicy(
        roles=main_role_whitelist(),
        users=user_grants(spec),
        capabilities=capabilities.tool_map(),
        features=features,
        disabled_tools=spec.get("disabled_tools") or (),
        allowed_recipients={"feishu.send_message": config.feishu_allowed_recipients},
    )
    owned_pg = None
    if repos is None:
        if config.database_dsn:
            from .storage.postgres import PgRepositories

            owned_pg = PgRepositories.from_dsn(config.database_dsn, pool_size=config.db_pool_size,
                                               max_overflow=config.db_max_overflow)
            repos = owned_pg
        else:
            repos = InMemoryRepositories()
    from .results.workspace_artifacts import WorkspaceArtifactStore
    artifacts = WorkspaceArtifactStore(config.artifact_root, repos.artifacts)
    memory = MemoryService(repos.memories, artifacts, clock)
    controller: list = []
    suggestions = SuggestionService(repos, memory, controller=lambda: controller[0], clock=clock,
                                    pilot_clock=config.pilot_clock)
    delivery = DeliveryService(repos, artifacts, policy, memory=memory, suggestions=suggestions, clock=clock)
    suggestions.delivery = delivery
    main_memories = MainMemoryLookup(memory, delivery, features)
    feishu = FeishuSendConnector(config, artifacts, runtime_clock)
    versions = DatasetVersions(config.data_version_root, repos.subscriptions, policy, clock=clock) if config.data_version_root else None
    transform = TransformService(repos, artifacts, versions, clock=clock, runtime_clock=runtime_clock)
    connect, *other_data = data_connectors(artifacts, tasks=repos.tasks, versions=versions, dialogue=repos.dialogue)
    profile = DataProfileConnector(artifacts)
    from .tools.connectors.dialogue_evidence import dialogue_connectors
    connectors = [
        *(connector for connector in p0_connectors(artifacts) if connector.spec.name not in {"artifacts.read", "artifacts.write"}),
        AnalysisWriteConnector(artifacts, repos, main_memories),
        AuthorizedArtifactReadConnector(artifacts, delivery),
        feishu,
        connect,
        *other_data,
        AnalysisWorkflowConnector(repos.tasks),
        profile,
        transform,
        ChartsRenderConnector(artifacts, repos),
        ReportsRenderConnector(artifacts, repos, main_memories),
        BackgroundResultsConnector(delivery, suggestions, repos.tasks),
        BackgroundResultsMentionConnector(delivery, suggestions, repos.tasks),
        MemorySearchConnector(memory, delivery, main_memories),
        MemoryReadConnector(memory, delivery, main_memories),
        *dialogue_connectors(lambda: getattr(gateway, "dialogue", None)),
    ]
    if any(flags.local_devices and flags.workspace_pages for flags in features.values()):
        from .tools.connectors.workspace_pages import WorkspacePageConnector
        connectors.append(WorkspacePageConnector(lambda: gateway.dialogue.workspace_pages))
    bindings = actor_recipient_bindings(spec["tokens"]) if "tokens" in spec else None
    gateway = ToolGateway(
        repos,
        artifacts,
        policy,
        connectors,
        profiles=agents.tool_policies(),
        actor_bindings=bindings,
        clock=runtime_clock,
        business_clock=clock,
        delivery=delivery,
        data_sessions=connect,
        suggestions=suggestions,
        main_memories=main_memories,
    )
    gateway.versions = versions
    gateway.transform = transform
    data_checks = DataCardChecks(repos, policy, clock, profile)
    watch_checks = WatchChecks(repos, artifacts, repos.memories, clock=runtime_clock, policy=policy)
    analysis_time = AnalysisTimeChecks(main_memories)
    verifier = CapabilityVerifier(repos, artifacts, capabilities, clock=runtime_clock, features=features, checkers={
        **DEFAULT_CHECKERS,
        "analysis_time_evidence": analysis_time.evidence,
        "transform_lineage": transform.check,
        "report_numbers": analysis_time.numbers,
        "data_card_schema": data_checks.schema,
        "stats_replay": data_checks.replay,
        "feishu_receipt": FeishuReceiptCheck(repos),
        "decision_schema": watch_checks.decision_schema,
        "decision_evidence": watch_checks.decision_evidence,
        "recompute_replay": watch_checks.recompute_replay,
    })
    transform.gateway, transform.verifier = gateway, verifier
    recomputer = Recomputer(repos, memory, artifacts, policy, clock=clock, system_clock=runtime_clock)
    builder = SimpleContextBuilder(
        repos,
        instructions=PackageInstructions(),
        tools=PolicyToolCatalog(policy, gateway.specs, main_specs=(MemorySearchConnector.main_spec, MemoryReadConnector.main_spec)),
        capabilities=capabilities,
        clock=clock,
        delivery=delivery,
        recomputer=recomputer,
        memory=memory,
        features=features,
    )
    builder = WatchResumingContextBuilder(
        builder, artifacts, delivery, main_memories,
        read_guard=CheckpointReadGuard(
            repos.actions, READ_TOOLS, gateway.checkpoint_read_allowed, gateway.checkpoint_artifact_allowed,
        ),
    )
    runner = AgentRunner(repos, model, gateway, verifier, artifacts, reminders=config.budget_reminder,
                         model_limits=config.model_limits, clock=runtime_clock, features=features,
                         measure_model_calls=config.model_call_measurement)
    baseline_writer = BaselineWriter(repos, memory, artifacts, clock=clock, pilot_clock=config.pilot_clock)
    tasks = TaskService(
        repos.tasks, config, artifacts=artifacts, capabilities=capabilities, agents=agents, clock=clock,
        system_clock=runtime_clock, delivery=delivery, features=features, main_memories=main_memories,
        after_commit=[baseline_writer, WatchAfterCommit(memory, artifacts)],
    )
    tasks.transform = transform
    from .dialogue import Dialogue, DialogueContext
    dialogue = Dialogue(repos, tasks, delivery, transform, clock,
                        max_table_inputs=getattr(model, "max_table_inputs", 12),
                        history_prefetch=config.dialogue_history_prefetch) if repos.dialogue else None
    local_devices = (LocalDevices(dialogue.store, policy, runtime_clock)
                     if dialogue is not None and any(flags.local_devices for flags in features.values()) else None)
    if local_devices is not None and any(flags.local_devices and flags.workspace_evidence for flags in features.values()):
        dialogue.workspace_evidence = WorkspaceEvidence(local_devices)
    if local_devices is not None and any(flags.local_devices and flags.table_sync for flags in features.values()):
        from .device_table_sync import DeviceTableSync
        dialogue.table_syncs = DeviceTableSync(dialogue, local_devices)
        if any(flags.local_devices and flags.table_sync and flags.device_fixed_jobs for flags in features.values()):
            from .fixed_jobs import FixedJobs
            dialogue.fixed_jobs = FixedJobs(dialogue)
    if local_devices is not None and any(flags.local_devices and flags.device_export for flags in features.values()):
        from .device_exports import DeviceExports
        dialogue.device_exports = DeviceExports(dialogue, local_devices, runtime_clock)
    if dialogue is not None:
        dialogue.workspace_waits = WorkspaceWaits(dialogue, dialogue.workspace_evidence, runtime_clock)
        from .workspace_pages import WorkspacePages
        dialogue.workspace_pages = artifacts.pages = WorkspacePages(dialogue, local_devices, runtime_clock)
    if dialogue is not None and config.actor_model_key:
        from .runtime.models.personal import PersonalModels
        runner.personal_models = PersonalModels(dialogue.store, config.actor_model_key, config.actor_model_test_endpoint)
    if dialogue is not None:
        from .dialogue_attachments import vision_model
        dialogue.vision_enabled = vision_model(model)
        if not dialogue.vision_enabled and os.getenv("DARAOS_HARNESS_VISION_ENABLED") == "1":
            dialogue.personal_vision = runner.personal_models
        builder = DialogueContext(builder, dialogue)
        gateway.dialogue = tasks.dialogue = runner.dialogue = delivery.dialogue = dialogue
    proactive = ProactiveController(repos, tasks, policy, memories=memory, versions=versions,
                                    scope_limit=config.background_scope_limit, clock=clock)
    if dialogue is not None:
        proactive.dialogue = dialogue
        from .data_workflows import DataWorkflows
        dialogue.workflows = DataWorkflows(dialogue)
    if versions:
        versions.transform_status = proactive.transform_status
    delivery.transform_status = proactive.transform_status
    delivery.versions = versions
    tasks.watch_commit = proactive.watch_commit
    recomputer.watch_commit = proactive.watch_commit
    controller.append(proactive)
    habits = HabitDetector(repos, memory, suggestions, config,
                           scopes=lambda: sorted(policy.users), clock=clock)
    dispatcher = NoticeDispatcher(delivery, feishu, actor_bindings=bindings,
                                  system_clock=runtime_clock, max_attempts=config.max_attempts,
                                  reconcile_grace_sec=config.reconcile_grace_sec)
    from .personal.feishu_bots import FeishuBots
    feishu_bots = FeishuBots(runner.personal_models, actor_bindings=bindings or {},
                             store=dialogue.store if dialogue else None,
                             app_id=os.getenv(config.feishu_app_id_env), app_secret=os.getenv(config.feishu_app_secret_env),
                             managed_accounts={(entry["scope_id"], entry["actor_id"]) for entry in spec.get("tokens", ())
                                               if entry.get("personal_feishu") is True})
    dispatcher.feishu_bots = feishu_bots
    gateway.feishu_bots = feishu_bots
    feishu_inbound = None
    if dialogue is not None and config.feishu_private_inbound:
        from .feishu_socket import FeishuSocket
        from .personal.feishu_inbound import FeishuInbound
        feishu_inbound = FeishuInbound(dialogue, feishu_bots, feishu, runtime_clock, FeishuSocket())
        dialogue.feishu_inbound = feishu_inbound

    web_watches = web_watch_runner = scheduled_tasks = scheduled_runner = research_archive = research_evaluations = None
    if dialogue is not None:
        from .personal.web_page import read_public_page
        from .storage.web_watches import WebWatches
        from .tasks.web_watch import WebWatchRunner
        web_watches = WebWatches(dialogue.store)
        dialogue.web_watches = web_watches
        actors = {(token["scope_id"], token["actor_id"]) for token in spec.get("tokens", ())}
        web_watch_runner = WebWatchRunner(web_watches, read_public_page, repos.events, dispatcher,
                                         runtime_clock, auto_dispatch=config.feishu_auto_dispatch,
                                         actors=actors if "tokens" in spec or "web_watch_accounts" in spec else None,
                                         web_watch_accounts=spec.get("web_watch_accounts", ()))
        from .research_archive import ResearchArchive
        research_archive = ResearchArchive(dialogue)
        from .research_evaluations import ResearchEvaluations
        research_evaluations = ResearchEvaluations(dialogue.store, runtime_clock, features=features, config=config)
        from .personal.public_search import search_public
        from .personal.scheduled_preferences import scheduled_preferences
        from .personal.recommendations import context_preferences, weather_preferences
        from .storage.scheduled_tasks import ScheduledTasks
        from .tasks.scheduled_tasks import ScheduledTaskRunner
        scheduled_tasks = ScheduledTasks(
            dialogue.store, clock=runtime_clock,
            workspace_waits=dialogue.workspace_waits if config.planned_workspace_tasks else None,
        )
        dialogue.scheduled_tasks = scheduled_tasks
        scheduled_runner = ScheduledTaskRunner(
            scheduled_tasks, read_public_page, search_public, runner.personal_models, repos.events,
            dispatcher, runtime_clock, auto_dispatch=config.feishu_auto_dispatch,
            personal_feishu_accounts=feishu_bots.accounts if config.feishu_personal_schedules else (),
            account_gate=web_watch_runner.unavailable_reason, web_origin=config.public_web_origin,
            preferences=lambda actor: scheduled_preferences(dialogue, actor),
            weather_preferences=lambda actor: weather_preferences(dialogue, actor, now=runtime_clock()),
            context_preferences=lambda actor, topic: context_preferences(dialogue, actor, topic, now=runtime_clock()),
        )
        scheduled_tasks.local_account_gate = scheduled_runner.local_unavailable_reason

    async def authorized_feishu_action(scope_id, task_id, args):
        task = await repos.tasks.get(scope_id, task_id)
        recipient = f"{args['receive_id_type']}:{args['receive_id']}"
        return await gateway.feishu_route_allowed(task, recipient)

    feishu.authorized_action = authorized_feishu_action
    recovery = Recovery(repos.tasks, config, runtime_clock, gateway=gateway, actions=repos.actions,
                        events=repos.events, repair_baselines=lambda: baseline_writer.recover(policy.users),
                        recover_deletions=dialogue.store.recover_deletions if dialogue else None,
                         clear_workspace_evidence=dialogue.store.clear_expired_workspace_evidence if dialogue else None,
                        recover_notices=dispatcher.recover if config.feishu_auto_dispatch else None)
    def feishu_dispatch_configuration():
        app_id = os.getenv(config.feishu_app_id_env, "")
        return {
            "auto_dispatch": config.feishu_auto_dispatch,
            "personal_schedules": config.feishu_personal_schedules,
            "credentials_available": bool(app_id and os.getenv(config.feishu_app_secret_env)),
            "bot_app_id": app_id if re.fullmatch(r"cli_[a-zA-Z0-9]+", app_id) else None,
        }

    return HarnessSystem(
        config=config,
        repos=repos,
        artifacts=artifacts,
        agents=agents,
        capabilities=capabilities,
        policy=policy,
        gateway=gateway,
        verifier=verifier,
        builder=builder,
        runner=runner,
        tasks=tasks,
        proactive=proactive,
        delivery=delivery,
        dispatcher=dispatcher,
        scheduler=Scheduler(repos, proactive, recovery, MockCalendarSource(), habits=habits, clock=clock,
                            data_workflows=dialogue.workflows if dialogue is not None else None,
                            web_watches=web_watch_runner, scheduled_tasks=scheduled_runner, research_archive=research_archive,
                            feishu_inbound=feishu_inbound, research_evaluations=research_evaluations,
                            heartbeat_root=config.artifact_root, system_clock=runtime_clock,
                            dispatch_pending=dispatcher.dispatch_pending if config.feishu_auto_dispatch else None,
                            dispatch_configuration=feishu_dispatch_configuration),
        memory=memory,
        main_memories=main_memories,
        suggestions=suggestions,
        habits=habits,
        _data=connect,
        transform=transform,
        dialogue=dialogue,
        personal_models=runner.personal_models,
        feishu_bots=feishu_bots,
        web_watches=web_watches,
        scheduled_tasks=scheduled_tasks,
        research_archive=research_archive,
        research_evaluations=research_evaluations,
        local_devices=local_devices,
        _features=features,
        _owned_pg=owned_pg,
        clock=clock,
    )
