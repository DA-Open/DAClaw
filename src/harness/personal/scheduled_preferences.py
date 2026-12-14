"""Explicitly enabled manual preferences for the actor's scheduled paper task."""

from ..contracts import MemoryKind, MemoryStatus, NotFound
from .dialogue_profile import personal_preference


async def scheduled_preferences(dialogue, actor):
    if not (await dialogue.store.profile(actor))["use_memory"]:
        return []
    service = dialogue.delivery.memory
    records = await service.memories.list(actor.scope_id, now=dialogue.clock(), kinds=[MemoryKind.PREFERENCE],
                                         statuses=[MemoryStatus.CONFIRMED], source_ref=f"user:{actor.actor_id}", limit=12)
    approved = []
    for record in records:
        if {"advice.books", "advice.weather", "weather.city", "advice.context"}.intersection(record.tags):
            continue
        try:
            current, content = await service.read(actor.scope_id, actor.actor_id, record.id)
            if current.version != record.version or current.observations or not personal_preference(current, actor, dialogue.clock()):
                continue
            artifact = await dialogue.repos.artifacts.get(actor.scope_id, current.content_ref)
            if artifact.source_refs != [f"user:{actor.actor_id}"]:
                continue
        except NotFound:
            continue
        approved.append(content[:300])
        if len(approved) == 4:
            break
    return approved
