"""Read a durable weekly batch of verified Watch outcomes."""
from datetime import timedelta, timezone

from ..contracts import FeedbackState, NotFound
from ..tasks.proactive_controller import active
from .decision import read_decision
from .observation import WATCH_CAPABILITIES

SUPPRESSED = {"quiet_hours", "subscription_silent", "dedup", "superseded"}


async def _watch_decision(delivery, item):
    task = await delivery.repos.tasks.get(item.scope_id, item.task_id)
    if task.capability_ref in WATCH_CAPABILITIES:
        return await read_decision(delivery.artifacts, task, item.result_ref)
    return None


def _model_silent(item, decision):
    return item.suppressed_by is None and decision is not None and decision.decision == "silent"


async def check_feedback_target(delivery, scope_id, subscription_id, task_id, reason):
    items = await delivery.repos.delivery.list(scope_id, subscription_id=subscription_id)
    item = next((item for item in items if item.task_id == task_id), None)
    if item is None or item.status == "cancelled" or not await delivery.accessible(scope_id, item, explicit=True):
        raise NotFound("background result is unavailable")
    if reason == "missed_alert" and not _model_silent(item, await _watch_decision(delivery, item)):
        raise ValueError("missed_alert requires a verified model-silent result without delivery suppression")


async def silent_digest(system, scope_id, subscription_id):
    enabled = system.features_for(scope_id).silent_digest
    result = {"enabled": enabled, "model_silent": [], "suppressed": []}
    if not enabled:
        return result
    now = system.delivery.clock().astimezone(timezone.utc)
    monday = now.replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=now.weekday())
    period = monday.isocalendar()
    week = result["week"] = f"{period.year}-W{period.week:02d}"
    repos = system.repos
    sub = await repos.subscriptions.get(scope_id, subscription_id)
    if not active(sub, now):
        return result

    items = await repos.delivery.list(scope_id, subscription_id=subscription_id)
    candidates = sorted((i for i in items if monday <= i.created_at <= now
                         and (i.mode == "silent" or i.suppressed_by in SUPPRESSED)),
                        key=lambda i: (i.created_at, i.id), reverse=True)
    batch = await repos.delivery.reserve_silent_digest(
        scope_id, f"silent_digest:{subscription_id}:{week}", [item.id for item in candidates],
    )
    feedback = {record.task_id: record for record in await repos.subscriptions.decisions(scope_id, subscription_id)}
    unrated = FeedbackState()
    for item_id in batch:
        item = await repos.delivery.get(scope_id, item_id)
        if item.status == "cancelled" or not await system.delivery.accessible(scope_id, item, explicit=True):
            continue
        decision = await _watch_decision(system.delivery, item)
        if decision is None:
            continue
        pointer = {"task_id": item.task_id, "created_at": item.created_at}
        if _model_silent(item, decision):
            state = feedback.get(item.task_id, unrated)
            result["model_silent"].append({**pointer, **state.feedback(), "summary": decision.observation_digest,
                "rationale": decision.rationale, "can_mark_missed_alert": item.task_id in feedback})
        elif item.suppressed_by in SUPPRESSED:
            result["suppressed"].append({**pointer, "suppressed_by": item.suppressed_by, "can_mark_missed_alert": False})
    return result
