"""Bind versioned data cards to an actor's selected project source."""
from math import isfinite
from pathlib import Path

from ..contracts import AgentRole, NotFound
from ..dialogue_presentation import HIDDEN, redact_text, secret_field
from ..proactive_types import DataEvent
from .analysis_types import VERSION_SOURCE


def card_binding(subscription):
    if subscription.capability_ref != "data_card@1":
        return None
    return (subscription.watch or {}).get("project_source")


def versioned_card_event(event):
    return event.source == VERSION_SOURCE and event.payload.get("kind") == "source_changed"


def card_trigger_data(event):
    if versioned_card_event(event):
        return DataEvent(kind="data_connected" if event.payload.get("initial") else "data_updated",
                         data_version=str(event.seq), fingerprint=event.payload["sha256"])
    return DataEvent.model_validate({key: event.payload.get(key) for key in DataEvent.model_fields})


async def overview_source(dialogue, actor, project_id, source_id):
    rows = await dialogue.store.sources(actor, project_id)
    source = next((row for row in rows if row["id"] == source_id), None)
    if source is None:
        raise NotFound("项目数据源不可用。")
    path = Path(source["path"])
    versions = dialogue.transform.versions
    if versions is None or any(not versions.allowed(actor.scope_id, path, role)
                               for role in (AgentRole.MAIN, AgentRole.PROACTIVE)):
        raise NotFound("项目数据源不可用。")
    return source


async def check_card_binding(dialogue, actor, subscription):
    binding = card_binding(subscription)
    if ((subscription.scope_id, subscription.owner_id) != (actor.scope_id, actor.actor_id)
            or subscription.baseline_ref is not None or not isinstance(binding, dict)
            or set(binding) != {"project_id", "source_id"}):
        raise NotFound("自动数据概览不可用。")
    source = await overview_source(dialogue, actor, binding["project_id"], binding["source_id"])
    if subscription.subject_ref != source["path"] or subscription.resources != [source["path"]]:
        raise NotFound("自动数据概览的数据源已变化。")
    return source


async def check_card_version(dialogue, actor, task, subscription, *, current=False):
    source = await check_card_binding(dialogue, actor, subscription)
    repos = dialogue.repos.subscriptions
    event = await repos.event(actor.scope_id, task.trigger_ref)
    versions = dialogue.transform.versions
    if not versioned_card_event(event) or event.subject_ref != source["path"] or task.subject_ref != source["path"]:
        raise NotFound("这次运行的数据版本不可用。")
    pin = Path(event.payload["version_path"])
    for role in (AgentRole.MAIN, AgentRole.PROACTIVE):
        if not versions.allowed(actor.scope_id, pin, role) or not await versions.derived_allowed(actor.scope_id, event, role):
            raise NotFound("这次运行的数据版本不可用。")
    await dialogue.version_owner(actor, event)
    if current:
        latest = await dialogue.source_version(actor, source["path"])
        if latest.id != event.id or await dialogue.delivery.transform_status(actor.scope_id, [source["path"]]):
            raise NotFound("当前数据版本已经变化或等待上游整理。")
    return event


def summarize_profile(card):
    return [
        {"rows": table["row_count"], "columns": len(table["columns"]),
         "missing_cells": sum(cell["null_count"] for cell in table["column_stats"].values())}
        for table in card["profile"]["tables"]
    ]

def numeric_profile(card):
    stats = []
    for index, table in enumerate(card["profile"]["tables"][:8], 1):
        for name, field in table["column_stats"].items():
            numeric = field.get("numeric")
            if not numeric or secret_field(name) or redact_text(name) == HIDDEN:
                continue
            finite = {key: val for key, val in numeric.items() if key in {"min", "max", "mean"}
                      and type(val) in {int, float} and isfinite(val)}
            if finite:
                stats.append({"table": index, "field": redact_text(name)[:100], **finite})
            if len(stats) == 8:
                return stats
    return stats
