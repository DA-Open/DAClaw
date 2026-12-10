"""Actor-owned preferences and watches used by the dialogue product."""
from ..contracts import MemoryKind, MemoryStatus, NotFound
from ..storage.memory_store import is_current
from ..storage.runtime_controls import pause_keys


def personal_preference(record, actor, now):
    return (record.scope_id == actor.scope_id and record.source_ref == f"user:{actor.actor_id}"
            and record.kind == MemoryKind.PREFERENCE and record.status == MemoryStatus.CONFIRMED
            and record.subject_ref is None and is_current(record, now))


async def authorized_preference(dialogue, record, actor):
    from ..delivery.service import source_task_id

    if not personal_preference(record, actor, dialogue.clock()):
        return False
    try:
        artifact = await dialogue.repos.artifacts.get(actor.scope_id, record.content_ref)
        if artifact.source_refs == [f"user:{actor.actor_id}"]:
            return True
        if len(artifact.source_refs) != 1 or not artifact.source_refs[0].startswith("task:"):
            return False
        task = await dialogue.tasks.get(actor.scope_id, source_task_id(artifact.source_refs[0]))
        if task.actor_id != actor.actor_id or not task.request_key.startswith("dialogue:"):
            return False
        entry = await dialogue.store.run_entry(task.id)
        if entry is None:
            return False
        conversation = await dialogue.store.get("conversations", entry["conversation_id"], actor)
    except NotFound:
        return False
    body = entry["body"]
    return (entry["task_id"] == task.id and entry["position"] > conversation["cleared"]
            and conversation["kind"] in {"ordinary", "dara"} and body["mode"] == "text"
            and not any(body.get(key) for key in ("sources", "notices", "attachments", "personal_refs")))


async def prompt_preferences(dialogue, actor):
    profile = await dialogue.store.profile(actor)
    if not profile["use_memory"]:
        return {}
    service = dialogue.delivery.memory
    records = await service.memories.list(actor.scope_id, now=dialogue.clock(), kinds=[MemoryKind.PREFERENCE],
                                         statuses=[MemoryStatus.CONFIRMED], source_ref=f"user:{actor.actor_id}", limit=12)
    result = {}
    for record in records:
        if await authorized_preference(dialogue, record, actor):
            try:
                current, text = await service.read(actor.scope_id, actor.actor_id, record.id)
            except NotFound:
                continue
            if not personal_preference(current, actor, dialogue.clock()):
                continue
            result[record.id] = text[:350]
            if len(result) == 4:
                break
    return result


async def watches(system, actor, metric="", *, project_id=None):
    needle = metric.strip().casefold()
    pauses = await system.repos.events.pauses()
    output = []
    for sub in await system.repos.subscriptions.list_for_scope(actor.scope_id):
        if sub.owner_id != actor.actor_id or sub.capability_ref != "analysis_watch@1" or sub.status != "active":
            continue
        if sub.expires_at is not None and sub.expires_at <= system.clock():
            continue
        watch = sub.watch or {}
        label = watch.get("column", "")
        if needle and all(needle != part.strip().casefold() for part in (label, sub.goal, *sub.focus)):
            continue
        try:
            await system.dialogue.subscription_access(sub, actor)
            origin = await system.dialogue.subscription_conversation(actor, sub)
            project = (await system.dialogue.store.get("projects", origin["project_id"], actor)
                       if origin and origin["project_id"] else None)
        except NotFound:
            continue
        if project_id and (project is None or project["id"] != project_id):
            continue
        output.append({"id": sub.id, "metric": label, "goal": sub.goal, "query_index": watch.get("query_index"),
                       "project_id": project["id"] if project else None, "project_name": project["name"] if project else None,
                       "version": sub.version, "paused": bool(pauses.intersection(
                           pause_keys(actor.scope_id, sub.id, actor_id=actor.actor_id)))})
    return sorted(output, key=lambda row: (row["metric"], row["project_name"] or "", row["id"]))
