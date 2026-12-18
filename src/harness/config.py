"""Harness configuration.

Values come from environment variables prefixed ``DARAOS_HARNESS_``. Secrets
(the database DSN) are read from the environment only and are never printed:
``HarnessConfig.__repr__`` and ``safe_dict()`` mask them.
"""

from __future__ import annotations

import math
import os
from collections.abc import Mapping
from dataclasses import dataclass, field, fields
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

from .contracts import Limits, LimitsExceeded

ENV_PREFIX = "DARAOS_HARNESS_"
MAX_FEISHU_TIMEOUT_SEC = 60.0


@dataclass(frozen=True)
class DeploymentCaps:
    """Upper bounds the server enforces on any task's limits (spec 5.1)."""

    timeout_sec: int = 4 * 3600
    max_model_calls: int = 200
    max_tool_calls: int = 500
    max_total_tokens: int = 2_000_000

    def check(self, limits: Limits) -> None:
        over = [
            f.name
            for f in fields(self)
            if getattr(limits, f.name) > getattr(self, f.name)
        ]
        if over:
            raise LimitsExceeded(
                f"limits above the deployment caps: {', '.join(over)}",
                fields=over,
            )


@dataclass(frozen=True)
class BudgetReminderConfig:
    """Reminders the Runner adds before a model call (spec comment 6).

    ``thresholds`` are remaining-budget fractions, from loosest to tightest.
    ``final_turn`` adds one more reminder when only the wrap-up call is left.
    ``reserve_model_calls`` model calls are kept for the wrap-up turn.
    """

    enabled: bool = True
    thresholds: tuple[float, ...] = (0.5, 0.2)
    final_turn: bool = True
    reserve_model_calls: int = 1

    def __post_init__(self) -> None:
        if any(not 0.0 < t < 1.0 for t in self.thresholds):
            raise ValueError("budget reminder thresholds must be between 0 and 1")
        if list(self.thresholds) != sorted(self.thresholds, reverse=True):
            raise ValueError("budget reminder thresholds must go from loosest to tightest")
        if len(set(self.thresholds)) != len(self.thresholds):
            raise ValueError("budget reminder thresholds must be distinct")
        if self.reserve_model_calls < 0:
            raise ValueError("reserve_model_calls must be >= 0")


@dataclass(frozen=True)
class ModelCallLimits:
    max_concurrent_calls: int = 0
    scope_daily_tokens: int = 0
    global_daily_tokens: int = 0

    def __post_init__(self):
        if min(self.max_concurrent_calls, self.scope_daily_tokens, self.global_daily_tokens) < 0:
            raise ValueError("shared model limits must be non-negative (0 disables a limit)")


@dataclass(frozen=True)
class PilotClock:
    """Operator-controlled business time for one isolated test identity."""

    scope_id: str
    actor_id: str
    path: Path

    def __post_init__(self):
        if not self.scope_id or not self.actor_id or not self.path.is_absolute():
            raise ValueError("pilot clock needs a scope, an actor, and an absolute clock file path")

    def matches(self, scope_id: str, actor_id: str) -> bool:
        return (scope_id, actor_id) == (self.scope_id, self.actor_id)

    def read(self) -> datetime:
        instant = datetime.fromisoformat(self.path.read_text(encoding="utf-8").strip())
        if instant.tzinfo is None:
            raise ValueError("pilot clock file must contain an ISO 8601 timestamp with an offset")
        return instant.astimezone(timezone.utc)


@dataclass(frozen=True)
class HarnessConfig:
    database_dsn: str | None = field(default=None, repr=False)
    db_pool_size: int = 2
    db_max_overflow: int = 1
    artifact_root: Path = Path("./harness_artifacts")
    data_version_root: Path | None = None
    # Permissions YAML (user whitelist, deployment deny list); see app.py.
    policy_file: Path | None = None
    lease_ttl_sec: int = 60
    heartbeat_interval_sec: int = 15
    max_attempts: int = 3
    sse_max_connections: int = 64
    sse_max_connections_per_scope: int = 4
    background_scope_limit: int = 2
    default_limits: Limits = field(default_factory=Limits)
    caps: DeploymentCaps = field(default_factory=DeploymentCaps)
    budget_reminder: BudgetReminderConfig = field(default_factory=BudgetReminderConfig)
    model_limits: ModelCallLimits = field(default_factory=ModelCallLimits)
    reconcile_grace_sec: int = 60
    approval_ttl_sec: int = 86400
    habit_suggestions: bool = True
    dialogue_history_prefetch: bool = True
    pilot_clock: PilotClock | None = None
    feishu_base_url: str = "https://open.feishu.cn"
    feishu_app_id_env: str = "DARAOS_HARNESS_FEISHU_APP_ID"
    feishu_app_secret_env: str = "DARAOS_HARNESS_FEISHU_APP_SECRET"
    feishu_allowed_recipients: tuple[str, ...] = ()
    feishu_timeout_sec: float = 10.0
    feishu_auto_dispatch: bool = False
    feishu_personal_schedules: bool = False
    feishu_private_inbound: bool = False
    actor_model_key: str | None = field(default=None, repr=False)
    actor_model_test_endpoint: str | None = field(default=None, repr=False)
    public_web_origin: str | None = None
    model_call_measurement: bool = False
    remote_local_folders: bool = False
    planned_workspace_tasks: bool = False
    project_methods: bool = False
    project_report_updates: bool = False

    def __post_init__(self) -> None:
        if self.db_pool_size <= 0 or self.db_max_overflow < 0:
            raise ValueError("db_pool_size must be positive and db_max_overflow must be non-negative")
        if self.data_version_root is not None and not self.data_version_root.is_absolute():
            raise ValueError("data_version_root must be an absolute path")
        if self.background_scope_limit <= 0:
            raise ValueError("background_scope_limit must be positive")
        if self.lease_ttl_sec <= 0 or self.heartbeat_interval_sec <= 0:
            raise ValueError("lease_ttl_sec and heartbeat_interval_sec must be positive")
        if self.max_attempts < 1:
            raise ValueError("max_attempts must be >= 1")
        if self.heartbeat_interval_sec >= self.lease_ttl_sec:
            raise ValueError("heartbeat_interval_sec must be shorter than lease_ttl_sec")
        if self.sse_max_connections <= 0 or self.sse_max_connections_per_scope <= 0:
            raise ValueError("SSE connection limits must be positive")
        if self.reconcile_grace_sec <= 0:
            raise ValueError("reconcile_grace_sec must be positive")
        if self.approval_ttl_sec <= 0:
            raise ValueError("approval_ttl_sec must be positive")
        if not math.isfinite(self.feishu_timeout_sec) or not 0 < self.feishu_timeout_sec <= MAX_FEISHU_TIMEOUT_SEC:
            raise ValueError(f"feishu_timeout_sec must be finite, positive and <= {MAX_FEISHU_TIMEOUT_SEC:g}")
        url = urlsplit(self.feishu_base_url)
        if url.scheme not in {"http", "https"} or not url.hostname or url.username is not None or url.query or url.fragment:
            raise ValueError("feishu_base_url must be an HTTP(S) endpoint without credentials, query or fragment")
        if self.public_web_origin:
            web = urlsplit(self.public_web_origin)
            local = web.hostname in {"localhost", "127.0.0.1", "::1"}
            if (not web.hostname or (web.scheme != "https" and not (local and web.scheme == "http"))
                    or web.username is not None or web.path not in {"", "/"} or web.query or web.fragment):
                raise ValueError("public_web_origin must be a browser origin with no path, query or credentials")
        for recipient in self.feishu_allowed_recipients:
            kind, _, identifier = recipient.partition(":")
            if not kind or not identifier:
                raise ValueError("feishu_allowed_recipients entries must have the form <type>:<id>")
        self.caps.check(self.default_limits)

    def __repr__(self) -> str:
        return f"HarnessConfig({self.safe_dict()!r})"

    def safe_dict(self) -> dict[str, object]:
        """Config for logs: the DSN is reduced to whether it is set."""
        return {
            "database_dsn": "<set>" if self.database_dsn else None,
            "db_pool_size": self.db_pool_size,
            "db_max_overflow": self.db_max_overflow,
            "artifact_root": str(self.artifact_root),
            "data_version_root": str(self.data_version_root) if self.data_version_root else None,
            "policy_file": str(self.policy_file) if self.policy_file else None,
            "lease_ttl_sec": self.lease_ttl_sec,
            "heartbeat_interval_sec": self.heartbeat_interval_sec,
            "max_attempts": self.max_attempts,
            "sse_max_connections": self.sse_max_connections,
            "sse_max_connections_per_scope": self.sse_max_connections_per_scope,
            "background_scope_limit": self.background_scope_limit,
            "model_limits": {f.name: getattr(self.model_limits, f.name) for f in fields(self.model_limits)},
            "model_call_measurement": self.model_call_measurement,
            "default_limits": self.default_limits.model_dump(),
            "caps": {f.name: getattr(self.caps, f.name) for f in fields(self.caps)},
            "budget_reminder": {
                "enabled": self.budget_reminder.enabled,
                "thresholds": list(self.budget_reminder.thresholds),
                "final_turn": self.budget_reminder.final_turn,
                "reserve_model_calls": self.budget_reminder.reserve_model_calls,
            },
            "reconcile_grace_sec": self.reconcile_grace_sec,
            "approval_ttl_sec": self.approval_ttl_sec,
            "habit_suggestions": self.habit_suggestions,
            "dialogue_history_prefetch": self.dialogue_history_prefetch,
            "pilot_clock_enabled": self.pilot_clock is not None,
            "feishu_base_url": self.feishu_base_url,
            "feishu_credential_env_names": (self.feishu_app_id_env, self.feishu_app_secret_env),
            "feishu_allowed_recipient_count": len(self.feishu_allowed_recipients),
            "feishu_timeout_sec": self.feishu_timeout_sec,
            "feishu_auto_dispatch": self.feishu_auto_dispatch,
        }

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> HarnessConfig:
        env = os.environ if env is None else env

        def get(name: str) -> str | None:
            value = env.get(ENV_PREFIX + name)
            return value.strip() if value and value.strip() else None

        def get_int(name: str, default: int) -> int:
            raw = get(name)
            if raw is None:
                return default
            try:
                return int(raw)
            except ValueError:
                raise ValueError(f"{ENV_PREFIX}{name} must be an integer") from None

        def get_bool(name: str, default: bool) -> bool:
            raw = get(name)
            if raw is None:
                return default
            lowered = raw.lower()
            if lowered in {"1", "true", "yes", "on"}:
                return True
            if lowered in {"0", "false", "no", "off"}:
                return False
            raise ValueError(f"{ENV_PREFIX}{name} must be true or false")

        base_limits = Limits()
        base_caps = DeploymentCaps()
        base_reminder = BudgetReminderConfig()

        thresholds_raw = get("BUDGET_REMINDER_THRESHOLDS")
        if thresholds_raw is None:
            thresholds = base_reminder.thresholds
        else:
            try:
                thresholds = tuple(float(p) for p in thresholds_raw.split(",") if p.strip())
            except ValueError:
                raise ValueError(
                    f"{ENV_PREFIX}BUDGET_REMINDER_THRESHOLDS must be comma-separated numbers"
                ) from None

        pilot_scope, pilot_actor, pilot_file = (get(f"PILOT_CLOCK_{part}") for part in ("SCOPE_ID", "ACTOR_ID", "FILE"))
        pilot_clock = None
        if pilot_scope or pilot_actor or pilot_file:
            if not (pilot_scope and pilot_actor and pilot_file):
                raise ValueError("set PILOT_CLOCK_SCOPE_ID, PILOT_CLOCK_ACTOR_ID, and PILOT_CLOCK_FILE together")
            pilot_clock = PilotClock(pilot_scope, pilot_actor, Path(pilot_file))

        return cls(
            database_dsn=get("DATABASE_DSN"),
            actor_model_key=get("ACTOR_MODEL_KEY"),
            actor_model_test_endpoint=get("ACTOR_MODEL_TEST_ENDPOINT"),
            public_web_origin=get("PUBLIC_WEB_ORIGIN"),
            db_pool_size=get_int("DB_POOL_SIZE", cls.db_pool_size),
            db_max_overflow=get_int("DB_MAX_OVERFLOW", cls.db_max_overflow),
            artifact_root=Path(get("ARTIFACT_ROOT") or "./harness_artifacts"),
            data_version_root=Path(get("DATA_VERSION_ROOT")) if get("DATA_VERSION_ROOT") else None,
            policy_file=Path(get("POLICY_FILE")) if get("POLICY_FILE") else None,
            lease_ttl_sec=get_int("LEASE_TTL_SEC", 60),
            background_scope_limit=get_int("BACKGROUND_SCOPE_LIMIT", 2),
            model_limits=ModelCallLimits(
                max_concurrent_calls=get_int("MODEL_MAX_CONCURRENT_CALLS", 0),
                scope_daily_tokens=get_int("SCOPE_DAILY_MODEL_TOKENS", 0),
                global_daily_tokens=get_int("GLOBAL_DAILY_MODEL_TOKENS", 0),
            ),
            heartbeat_interval_sec=get_int("HEARTBEAT_INTERVAL_SEC", 15),
            max_attempts=get_int("MAX_ATTEMPTS", 3),
            sse_max_connections=get_int("SSE_MAX_CONNECTIONS", 64),
            sse_max_connections_per_scope=get_int("SSE_MAX_CONNECTIONS_PER_SCOPE", 4),
            default_limits=Limits(
                timeout_sec=get_int("DEFAULT_TIMEOUT_SEC", base_limits.timeout_sec),
                max_model_calls=get_int("DEFAULT_MAX_MODEL_CALLS", base_limits.max_model_calls),
                max_tool_calls=get_int("DEFAULT_MAX_TOOL_CALLS", base_limits.max_tool_calls),
                max_total_tokens=get_int("DEFAULT_MAX_TOTAL_TOKENS", base_limits.max_total_tokens),
            ),
            caps=DeploymentCaps(
                timeout_sec=get_int("CAP_TIMEOUT_SEC", base_caps.timeout_sec),
                max_model_calls=get_int("CAP_MAX_MODEL_CALLS", base_caps.max_model_calls),
                max_tool_calls=get_int("CAP_MAX_TOOL_CALLS", base_caps.max_tool_calls),
                max_total_tokens=get_int("CAP_MAX_TOTAL_TOKENS", base_caps.max_total_tokens),
            ),
            budget_reminder=BudgetReminderConfig(
                enabled=get_bool("BUDGET_REMINDER_ENABLED", base_reminder.enabled),
                thresholds=thresholds,
                final_turn=get_bool("BUDGET_REMINDER_FINAL_TURN", base_reminder.final_turn),
                reserve_model_calls=get_int(
                    "BUDGET_REMINDER_RESERVE_MODEL_CALLS", base_reminder.reserve_model_calls
                ),
            ),
            reconcile_grace_sec=get_int("RECONCILE_GRACE_SEC", 60),
            approval_ttl_sec=get_int("APPROVAL_TTL_SEC", 86400),
            habit_suggestions=get_bool("HABIT_SUGGESTIONS", True),
            dialogue_history_prefetch=get_bool("DIALOGUE_HISTORY_PREFETCH", True),
            model_call_measurement=get_bool("MODEL_CALL_MEASUREMENT", False),
            remote_local_folders=get_bool("REMOTE_LOCAL_FOLDERS", False),
            planned_workspace_tasks=get_bool("PLANNED_WORKSPACE_TASKS", False),
            project_methods=get_bool("PROJECT_METHODS", False),
            project_report_updates=get_bool("PROJECT_REPORT_UPDATES", False),
            pilot_clock=pilot_clock,
            feishu_base_url=get("FEISHU_BASE_URL") or cls.feishu_base_url,
            feishu_app_id_env=get("FEISHU_APP_ID_ENV") or cls.feishu_app_id_env,
            feishu_app_secret_env=get("FEISHU_APP_SECRET_ENV") or cls.feishu_app_secret_env,
            feishu_allowed_recipients=tuple(
                entry.strip() for entry in (get("FEISHU_ALLOWED_RECIPIENTS") or "").split(",") if entry.strip()
            ),
            feishu_timeout_sec=float(get("FEISHU_TIMEOUT_SEC") or cls.feishu_timeout_sec),
            feishu_auto_dispatch=get_bool("FEISHU_AUTO_DISPATCH", False),
            feishu_personal_schedules=get_bool("FEISHU_PERSONAL_SCHEDULES", False),
            feishu_private_inbound=get_bool("FEISHU_PRIVATE_INBOUND", False),
        )
