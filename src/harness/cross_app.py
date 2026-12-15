"""Bounded reconciliation for registered application resources.

Each connector binds one resource. It must enforce the actor and revision at
commit, deduplicate the operation key, and raise Conflict only for known
non-commits. There is no distributed transaction across independent apps.
"""
from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from types import MappingProxyType

from .contracts import Actor, canonical_hash


class Conflict(Exception):
    """The target rejected a stale version before applying any change."""


class Unconfirmed(Exception):
    """A write might have happened. Do not automatically issue it again."""


@dataclass(frozen=True)
class Snapshot:
    revision: str
    value: str | None


@dataclass(frozen=True)
class Change:
    target: str
    value: str


@dataclass(frozen=True)
class Resource:
    read: Callable[[Actor], Awaitable[Snapshot]]
    # A missing commit makes the resource read-only even to a faulty planner.
    commit: Callable[[Actor, str, str, str], Awaitable[None]] | None = None


View = Mapping[str, Snapshot]


async def reconcile(
    actor: Actor,
    intent_id: str,
    resources: Mapping[str, Resource],
    plan: Callable[[View], Awaitable[Change]],
    complete: Callable[[View], bool],
    *,
    permitted: Callable[[Actor, str, str], bool],
    max_steps: int = 6,
    timeout: float = 15,
) -> tuple[str, ...]:
    """Re-read after each step. Only stale plans and explicit conflicts can retry."""
    registry = dict(resources)
    if not registry or not intent_id or not 1 <= max_steps <= 32 or not 0 < timeout <= 120:
        raise ValueError("invalid reconciliation bounds")
    trace: list[str] = []
    issued: set[str] = set()
    owner = actor.account_id

    def require(name: str, operation: str) -> None:
        if actor.account_id != owner or not permitted(actor, name, operation):
            raise PermissionError("resource access unavailable")

    async def observe() -> View:
        values = {}
        for name, resource in registry.items():
            require(name, "read")
            item = await resource.read(actor)
            if not item.revision:
                raise ValueError("resource missing revision")
            values[name] = item
        for name in registry:
            require(name, "read")
        return MappingProxyType(values)

    # The same bounded action loop also drives multi-application simulations.
    # Keep the revision-derived key here: a new planning turn must not replay a write.
    from .action_planner import Action, CompletionCheck, Observation, RequiredGoal, pursue

    # A fresh, authorized read can satisfy the request without a new write
    # (including after a restart). A successful commit alone cannot.
    scope = canonical_hash([owner, intent_id, sorted(registry)])
    completion = CompletionCheck(scope, (
        RequiredGoal("state", "Verify requested state", "read", "verify", {"scope": scope}),
    ))
    view: View = {}
    change: Change | None = None

    async def decide(history):
        nonlocal view, change
        view = await observe()
        if complete(view):
            return Action("verify", {"scope": scope, "revisions": {
                name: item.revision for name, item in view.items()
            }})
        if len(history) == max_steps:
            raise RuntimeError("reconciliation step budget exhausted")
        change = await plan(view)
        if change.target not in registry or registry[change.target].commit is None:
            raise PermissionError("target not writable")
        return Action("update", {"target": change.target, "revision": view[change.target].revision})

    async def dispatch(current_actor, action, operation):
        if action.name == "verify":
            for name in registry:
                require(name, "read")
            return Observation("complete", terminal=True, read_verified=True)
        assert change is not None
        target = change.target
        if await observe() != view:
            trace.append("stale")
            return Observation("stale")
        version = view[target].revision
        key = canonical_hash([owner, intent_id, target, version, change.value])
        if key in issued:
            raise Unconfirmed("repeated operation")
        require(target, "write")
        commit = registry[target].commit
        assert commit is not None
        issued.add(key)
        try:
            await commit(current_actor, version, change.value, key)
        except Conflict:
            issued.remove(key)
            trace.append("conflict")
            return Observation("conflict")
        except (TimeoutError, ConnectionError):
            trace.append("lost_ack")
        require(target, "read")
        actual = await registry[target].read(current_actor)
        require(target, "read")
        if actual.value != change.value or not actual.revision or actual.revision == version:
            raise Unconfirmed("write could not be verified")
        trace.append("verified")
        return Observation("verified", verified_write=True)

    await pursue(actor, intent_id, {"verify": "", "update": ""}, decide, dispatch,
                 lambda current, action: current.account_id == owner,
                 max_steps=max_steps + 1, timeout=timeout, stop_on_repeat=False, completion=completion)
    return (*trace, "complete")
