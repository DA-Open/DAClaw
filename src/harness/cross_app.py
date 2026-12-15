"""Bounded reconciliation for registered application resources.

Each connector binds one resource. It must enforce the actor and revision at
commit, deduplicate the operation key, and raise Conflict only for known
non-commits. There is no distributed transaction across independent apps.
"""
from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import TYPE_CHECKING

from .contracts import Actor, canonical_hash

if TYPE_CHECKING:
    from .action_planner import CollectionRef, Page, RequiredGoal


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


@dataclass(frozen=True)
class CollectionLookup:
    """An authorized full source and the direct lookup's candidate matching rule."""

    source: str
    arguments: dict
    contains: bool = False

    def __post_init__(self):
        if not self.source or not isinstance(self.arguments, dict) or type(self.contains) is not bool:
            raise ValueError("invalid collection lookup")

    def matches(self, source, arguments):
        return source == self.source and canonical_hash(arguments) == canonical_hash(self.arguments)


@dataclass(frozen=True)
class ComparisonRequest:
    version: str
    source: str
    arguments: dict
    where: dict
    identifier: str
    metric: str
    maximize: bool = False
    ask_on_tie: bool = False

    def scan_goal(self, name: str, *, after: tuple[str, ...] = (), match_rows: dict | None = None) -> RequiredGoal:
        """Bind collection arguments, page filters and the fields each candidate must prove."""
        from .action_planner import RequiredGoal

        if (not self.version or not self.source or not self.identifier or not self.metric
                or self.identifier == self.metric or not isinstance(self.where, dict)):
            raise ValueError("invalid comparison bounds")
        constraints = dict(self.where)
        for field, value in (match_rows or {}).items():
            if field in constraints and canonical_hash(constraints[field]) != canonical_hash(value):
                raise ValueError("conflicting comparison constraints")
            constraints[field] = value
        fields = (self.identifier, self.metric)
        return RequiredGoal(
            name, "Verify the eligible collection", "scan", "read_result",
            {"where": dict(self.where), "fields": list(dict.fromkeys([*fields, *constraints]))}, after,
            minimum=fields, maximize=self.maximize, allow_ambiguity=self.ask_on_tie,
            collection_from=(self.source, dict(self.arguments)), require_collection=True,
            candidate_constraints=constraints,
        )


@dataclass(frozen=True)
class CandidatePage:
    collection: CollectionRef
    page: Page
    items: list[dict]
    total: int


@dataclass(frozen=True)
class ComparisonOutcome:
    state: str
    winners: tuple[str, ...] = ()
    receipts: tuple[str, ...] = ()


async def reconcile_comparison(
    actor: Actor, request: ComparisonRequest, target_name: str, target: Resource, *,
    open_collection: Callable[[Actor, ComparisonRequest], Awaitable[CollectionRef]],
    read_page: Callable[[Actor, CollectionRef, int, int, dict], Awaitable[CandidatePage]],
    source_current: Callable[[Actor, CollectionRef], Awaitable[bool]],
    permitted: Callable[[Actor, str, str], bool],
    page_limit: int = 20, max_pages: int = 20, timeout: float = 15,
) -> ComparisonOutcome:
    """Select from a fenced collection and apply only a unique verified winner."""
    from .action_planner import Action, CompletionCheck, Observation, Step

    if not 1 <= page_limit <= 30 or not 1 <= max_pages <= 50 or not 0 < timeout <= 120:
        raise ValueError("invalid comparison bounds")
    scope = canonical_hash([request.version, request.source, request.arguments, request.where,
                            request.identifier, request.metric, request.maximize, request.ask_on_tie])
    scan = request.scan_goal("choose")
    projection = scan.arguments["fields"]
    check = CompletionCheck(scope, (scan,))

    def require_source():
        if not permitted(actor, request.source, "read"):
            raise PermissionError("comparison source unavailable")

    async with asyncio.timeout(timeout):
        require_source()
        ref = await open_collection(actor, request)
        if (not ref.id or not ref.snapshot or ref.source != request.source
                or canonical_hash(ref.arguments) != canonical_hash(request.arguments)):
            return ComparisonOutcome("incomplete")
        history = [Step(Action(request.source, request.arguments), Observation("", collection=ref))]
        index = 0
        for _ in range(max_pages):
            require_source()
            data = await read_page(actor, ref, index, page_limit, request.where)
            require_source()
            first = data.page.first_index if data.page.first_index is not None else data.page.index
            if data.collection != ref or first != index or data.page.size != page_limit:
                return ComparisonOutcome("incomplete")
            call = {"result_id": ref.id, "where": request.where, "fields": projection}
            history.append(Step(Action("read_result", call), Observation("", page=data.page, read_verified=True,
                data={"items": data.items, "total": data.total}, collection=ref)))
            if data.page.next_index is None:
                break
            index = data.page.next_index
        if not await source_current(actor, ref):
            return ComparisonOutcome("incomplete")
        require_source()
        result, = check.snapshot(tuple(history))
        if result["state"] != "verified":
            return ComparisonOutcome({"ambiguity": "clarification", "empty": "no_match"}.get(result["state"], "incomplete"),
                                     result["winners"])
        winner, = result["winners"]

        async def require_current(current_actor):
            require_source()
            if not await source_current(current_actor, ref):
                raise Unconfirmed("comparison source changed before verification")
            require_source()

        async def read(current_actor):
            await require_current(current_actor)
            return await target.read(current_actor)

        async def commit(current_actor, version, value, key):
            await require_current(current_actor)
            if target.commit is None:
                raise PermissionError("target not writable")
            await target.commit(current_actor, version, value, key)

        async def plan(_view):
            return Change(target_name, winner)

        receipts = await reconcile(actor, scope, {target_name: Resource(read, commit)}, plan,
                                   lambda view: view[target_name].value == winner, permitted=permitted, timeout=timeout)
        return ComparisonOutcome("complete", (winner,), receipts)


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
