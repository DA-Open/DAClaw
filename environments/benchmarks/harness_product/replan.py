"""Controlled source race, target conflict and lost acknowledgement, then real notice delivery."""
from harness.contracts import Actor
from harness.cross_app import Change, Conflict, Resource, Snapshot, reconcile

from . import events
from .product import ACTOR, SCOPE


async def exercise(root, source):
    actor = Actor(scope_id=SCOPE, actor_id=ACTOR)
    _, times = events.samples(source)
    calendar = Snapshot("1", times[0])
    todo = Snapshot("1", times[0])
    planned, applied, journal, traces = [], [], {}, []
    attempts = reads = 0

    async def read_calendar(owner):
        nonlocal reads
        reads += 1
        return calendar

    async def read_todo(owner):
        nonlocal reads
        reads += 1
        return todo

    async def commit(owner, expected, value, key):
        nonlocal todo, attempts
        attempts += 1
        if owner != actor:
            raise PermissionError
        if key in journal:
            return
        if attempts == 1:
            # A concurrent edit changes the revision after preflight.
            todo = Snapshot("2", todo.value)
        if todo.revision != expected:
            raise Conflict
        todo = Snapshot(str(int(expected) + 1), value)
        journal[key] = todo
        applied.append(value)
        raise TimeoutError  # persisted before the connection dropped

    async def plan(view):
        nonlocal calendar
        stamp = view["calendar"].value
        planned.append(stamp)
        if len(planned) == 1:
            # A superseding update arrives between observation and dispatch.
            calendar = Snapshot("3", times[1])
        return Change("todo", stamp)

    async def sync(index, stamp):
        nonlocal calendar
        if index == 1:
            calendar = Snapshot("2", "15:00")  # transient fixture update
        elif index == 2:
            calendar = Snapshot("4", stamp)
        trace = await reconcile(
            actor, "sync-study-session", {"calendar": Resource(read_calendar), "todo": Resource(read_todo, commit)},
            plan, lambda v: v["todo"].value == v["calendar"].value,
            permitted=lambda owner, name, op: owner == actor and (op == "read" or name == "todo"),
        )
        traces.append(list(trace))
        return todo.value

    state = await events.exercise(root, source, transform=sync)
    state.update(planned=planned, applied=applied, attempts=attempts, traces=traces,
                 tool_actions=reads + attempts + len(state["reads"]))
    return state


def check(state):
    return (events.check(state) and state["pause"] == ["paused", "paused"]
            and state["samples"] == ["14:00", "16:00", "16:00"]
            and state["planned"] == ["15:00", "16:00", "16:00"]
            and state["applied"] == ["16:00"] and state["attempts"] == 2
            and state["traces"] == [["complete"], ["stale", "conflict", "lost_ack", "verified", "complete"],
                                   ["complete"]])
