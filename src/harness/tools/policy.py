"""Who may call which tool on what (spec 6.2 step 2, spec 7).

P0 has no grants table. Two whitelists from config stand in for it, as
decided in the review of #12:

* **Role whitelist** -- which tools each agent profile may call
  (``AgentProfile.tool_policy_ref``). This is the floor: the proactive
  profile, for example, gets read-only tools only.
* **User whitelist** -- per ``scope_id`` and role, which tools and which
  resources (file paths) that user's agent may touch. It covers several users
  sharing one deployment, e.g. one Feishu bot serving many people.

A call is allowed only by the intersection of both, plus what the capability
pack needs. A user entry can only narrow its role list, never widen it. When
the grants table arrives (P1) it replaces the user whitelist; this module's
interface stays the same.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from ..contracts import AgentProfile, AgentRole, ExecutionContext, FeatureFlags, Task, ToolSpec
from ..capabilities.analysis import ANALYSIS_V5, MAIN_MEMORY_TOOLS, VERSIONED_ANALYSIS, analysis_pack


@dataclass(frozen=True)
class UserGrant:
    """What one user allows one role to do.

    ``tools`` narrows the role whitelist; ``None`` means "everything the role
    allows". ``paths`` are directories (or files) the file tools may read;
    each is matched as a path prefix after resolving.
    """

    tools: frozenset[str] | None = None
    paths: tuple[str, ...] = ()
    ref: str | None = None
    recipients: frozenset[str] | None = None


@dataclass(frozen=True)
class Decision:
    allowed: bool
    reason: str = ""
    grant_ref: str | None = None


ALLOW = Decision(True)


def _deny(reason: str) -> Decision:
    return Decision(False, reason)


@dataclass
class WhitelistPolicy:
    """Role whitelist ∩ user whitelist ∩ capability needs.

    ``roles`` maps ``AgentProfile.tool_policy_ref`` to tool names.
    ``users`` maps ``scope_id`` -> role -> ``UserGrant``. A scope with no
    entry gets nothing: access is opt-in per user.
    ``capabilities`` maps ``Task.capability_ref`` to the tools that pack needs
    (spec 7: "能力包里的 tools 是需要使用哪些工具，不是授权"); a capability with
    no entry does not narrow anything.
    ``disabled_tools`` is the deployment policy (spec 7: the fourth layer of
    the intersection): tools an operator turned off for the whole deployment,
    whatever any role, user or pack says.
    """

    roles: Mapping[str, Iterable[str]]
    users: Mapping[str, Mapping[AgentRole | str, UserGrant]] = field(default_factory=dict)
    capabilities: Mapping[str, Iterable[str]] = field(default_factory=dict)
    disabled_tools: Iterable[str] = field(default_factory=frozenset)
    allowed_recipients: Mapping[str, Iterable[str]] = field(default_factory=dict)
    features: Mapping[str, FeatureFlags] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.roles = {k: frozenset(v) for k, v in self.roles.items()}
        self.capabilities = {k: frozenset(v) for k, v in self.capabilities.items()}
        self.disabled_tools = frozenset(self.disabled_tools)
        self.allowed_recipients = {tool: frozenset(ids) for tool, ids in self.allowed_recipients.items()}
        self.users = {
            scope: {str(role): grant for role, grant in by_role.items()}
            for scope, by_role in self.users.items()
        }

    # -- tool level ---------------------------------------------------------

    def role_tools(self, profile_policy_ref: str) -> frozenset[str]:
        return frozenset(self.roles.get(profile_policy_ref, ()))

    def user_grant(self, scope_id: str, role: AgentRole | str) -> UserGrant | None:
        return self.users.get(scope_id, {}).get(str(role))

    def effective_capability(self, scope_id: str, role: str, ref: str | None) -> str | None:
        return analysis_pack(ref, role, self.features.get(scope_id, FeatureFlags())) if ref else ref

    def _capability_role_tools(self, tool_policy_ref: str, role: str, capability_ref: str | None) -> frozenset[str]:
        tools = self.role_tools(tool_policy_ref)
        if (tool_policy_ref == "main_tools@1" and role == AgentRole.MAIN
                and capability_ref in VERSIONED_ANALYSIS and "data.query" in tools):
            tools |= {"data.workflow_plan"}
        if tool_policy_ref == "main_tools@1" and role == AgentRole.MAIN and capability_ref == ANALYSIS_V5:
            tools |= MAIN_MEMORY_TOOLS
        if tool_policy_ref == "main_tools@1" and role == AgentRole.MAIN and capability_ref == "dialogue_text@1":
            tools |= frozenset({"workspace.read_page"})
        if tool_policy_ref == "main_tools@1" and role == AgentRole.MAIN and capability_ref == "dialogue_text@2":
            tools |= frozenset({"dialogue.search_history", "dialogue.read_history", "dialogue.search_facts",
                                "dialogue.read_fact", "dialogue.read_preference", "public.search_papers",
                                "public.search_web", "public.read_page"})
        return tools

    def allowed_tools(
        self, *, scope_id: str, role: AgentRole | str, tool_policy_ref: str, capability_ref: str | None
    ) -> frozenset[str]:
        capability_ref = self.effective_capability(scope_id, role, capability_ref)
        tools = self._capability_role_tools(tool_policy_ref, role, capability_ref)
        grant = self.user_grant(scope_id, role)
        if grant is None:
            return frozenset()
        if grant.tools is not None:
            tools &= grant.tools
        if capability_ref in self.capabilities:
            tools &= self.capabilities[capability_ref]
        return tools - self.disabled_tools

    def check_tool(
        self,
        tool: str,
        *,
        scope_id: str,
        role: AgentRole | str,
        tool_policy_ref: str,
        capability_ref: str | None,
    ) -> Decision:
        if tool in self.disabled_tools:
            return _deny(f"tool {tool!r} is disabled in this deployment")
        capability_ref = self.effective_capability(scope_id, role, capability_ref)
        if tool not in self._capability_role_tools(tool_policy_ref, role, capability_ref):
            return _deny(f"tool {tool!r} is not allowed for this agent role")
        grant = self.user_grant(scope_id, role)
        if grant is None:
            return _deny("this user has not granted the agent any tools")
        if grant.tools is not None and tool not in grant.tools:
            return _deny(f"tool {tool!r} is not granted by this user")
        if capability_ref in self.capabilities:
            if tool not in self.capabilities[capability_ref]:
                return _deny(f"tool {tool!r} is not part of capability {capability_ref}")
        return Decision(True, grant_ref=grant.ref)

    # -- resource level -----------------------------------------------------

    def check_recipient(self, tool: str, recipient: str, *, scope_id: str, role: AgentRole | str) -> Decision:
        if recipient not in self.allowed_recipients.get(tool, ()):
            return _deny("recipient is outside the deployment whitelist")
        grant = self.user_grant(scope_id, role)
        if grant is None or (grant.recipients is not None and recipient not in grant.recipients):
            return _deny("recipient is outside the user grant")
        return Decision(True, grant_ref=grant.ref)

    def check_path(self, path: Path, *, scope_id: str, role: AgentRole | str) -> Decision:
        """``path`` must already be resolved. Only the user's whitelisted
        directories count; files named in a task's ``input_refs`` get no
        exemption, since whoever creates a task chooses its input_refs."""
        grant = self.user_grant(scope_id, role)
        roots = [Path(p).resolve() for p in (grant.paths if grant else ())]
        for root in roots:
            if path == root or root in path.parents:
                return Decision(True, grant_ref=grant.ref if grant else None)
        return _deny("path is outside the directories this user allows")


@dataclass(frozen=True)
class ToolPolicyContext:
    """The inputs a policy check needs, taken from the execution and task."""

    scope_id: str
    role: AgentRole
    tool_policy_ref: str
    capability_ref: str | None

    @classmethod
    def of(cls, execution: ExecutionContext, task: Task, profile_policy_ref: str) -> ToolPolicyContext:
        return cls(
            scope_id=execution.actor.scope_id,
            role=execution.agent_role,
            tool_policy_ref=profile_policy_ref,
            capability_ref=task.capability_ref,
        )


class PolicyToolCatalog:
    """``context.builder.ToolCatalog`` backed by a policy: the model is shown
    exactly the tools it may call (spec 7: 实际可用工具取交集)."""

    def __init__(self, policy: WhitelistPolicy, specs: Sequence[ToolSpec], *,
                 main_specs: Sequence[ToolSpec] = ()) -> None:
        self._policy = policy
        self._specs = list(specs)
        self._main_specs = {spec.name: spec for spec in main_specs}

    async def tools_for(self, task: Task, profile: AgentProfile) -> list[ToolSpec]:
        allowed = self._policy.allowed_tools(
            scope_id=task.scope_id,
            role=task.agent_role,
            tool_policy_ref=profile.tool_policy_ref,
            capability_ref=task.capability_ref,
        )
        main = self._policy.effective_capability(task.scope_id, task.agent_role, task.capability_ref) == ANALYSIS_V5
        if main:
            specs = [self._main_specs.get(spec.name, spec) for spec in self._specs if spec.name in allowed]
        else:
            specs = [spec for spec in self._specs if spec.name in allowed]
        for index, spec in enumerate(specs):
            if spec.name == "charts.render":
                from .connectors.charts import chart_spec_for_goal
                specs[index] = chart_spec_for_goal(spec, task.goal)
        if main:
            return specs
        if task.capability_ref not in VERSIONED_ANALYSIS:
            from .connectors.files import ARTIFACTS_WRITE

            for index, spec in enumerate(specs):
                if spec.name == "artifacts.write":
                    specs[index] = ARTIFACTS_WRITE
                elif spec.name == "data.query" and "science" in spec.input_schema.get("properties", {}):
                    schema = spec.input_schema.copy()
                    schema["properties"] = dict(schema["properties"])
                    del schema["properties"]["science"]
                    specs[index] = spec.model_copy(update={"input_schema": schema})
        return specs
