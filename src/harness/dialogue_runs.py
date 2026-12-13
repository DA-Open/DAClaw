"""Read the durable task links for a single authorized dialogue operation."""

from dataclasses import dataclass

from .contracts import Actor, InvalidTransition, NotFound, Task


MAX_LINKED_RUNS = 64


@dataclass(frozen=True)
class TurnRuns:
    entry_id: str
    revision: int
    current_id: str | None
    tasks: tuple[Task, ...]
    initial_id: str | None
    complete: bool


@dataclass(frozen=True)
class WorkflowRuns:
    id: str
    transform: TurnRuns
    analysis: TurnRuns | None
    previous_message_id: str | None
    phase: str


async def turn_runs(tx, actor: Actor, entry) -> TurnRuns:
    current = entry["task_id"]
    if current is None:
        return TurnRuns(entry["id"], entry["revision"], None, (), None, True)
    links = await tx.rows("runs", {"entry_id": entry["id"]}, order="task_id", limit=MAX_LINKED_RUNS + 1)
    selected = {link["task_id"] for link in links[:MAX_LINKED_RUNS]}
    current_link = await tx.get("runs", current)
    if current_link is None or current_link["entry_id"] != entry["id"]:
        raise NotFound("current operation is unavailable")
    selected.add(current)
    tasks = []
    for key in sorted(selected):
        try:
            task = await tx.task(actor.scope_id, key)
        except NotFound:
            continue
        if task.actor_id == actor.actor_id and task.conversation_id == entry["conversation_id"]:
            tasks.append(task)
    ids = {task.id for task in tasks}
    if current not in ids:
        raise NotFound("current operation is unavailable")
    retried = set(entry["body"].get("retry_keys", {}).values())
    originals = ids - retried
    complete = len(links) <= MAX_LINKED_RUNS and ids == selected and retried <= ids and len(originals) == 1
    initial = next(iter(originals)) if complete else None
    tasks.sort(key=lambda task: (task.id != initial, task.id == current, task.created_at, task.id))
    return TurnRuns(entry["id"], entry["revision"], current, tuple(tasks), initial, complete)


async def workflow_runs(dialogue, actor, cid, flow_id) -> WorkflowRuns:
    # This is the same public visibility gate as status, including the current
    # task, its upstream sources and the current actor's conversation.
    status = await dialogue.workflows.status(actor, cid, flow_id)
    async with dialogue.store.transaction() as tx:
        conversation = await tx.owned("conversations", cid, actor)
        workflow = await tx.owned("workflows", flow_id, actor)
        if workflow["conversation_id"] != cid:
            raise NotFound("workflow not found")
        parent = await _linked_entry(tx, conversation, workflow["transform_task_id"])
        if not parent["body"].get("workflow"):
            raise NotFound("workflow not found")
        transform = await turn_runs(tx, actor, parent)
        analysis = None
        if child_id := workflow["analysis_task_id"]:
            child = await _linked_entry(tx, conversation, child_id)
            if child["body"].get("workflow_parent") != flow_id:
                raise NotFound("workflow analysis is unavailable")
            analysis = await turn_runs(tx, actor, child)
    if (status["transform_task_id"] != transform.current_id
            or status["analysis_task_id"] != (analysis.current_id if analysis else None)):
        raise InvalidTransition("workflow changed while being read; retry the query")
    return WorkflowRuns(flow_id, transform, analysis, parent["body"].get("reused_from_message_id"), status["phase"])


async def _linked_entry(tx, conversation, task_id):
    link = await tx.get("runs", task_id)
    row = await tx.get("entries", link["entry_id"]) if link else None
    if (not row or row["conversation_id"] != conversation["id"] or row["kind"] != "turn"
            or row["task_id"] != task_id or row["position"] <= conversation["cleared"]):
        raise NotFound("workflow operation is unavailable")
    return row
