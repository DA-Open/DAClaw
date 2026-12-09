"""Shared pause state and model-call limits over the existing event and usage tables."""
from datetime import timezone
from json import loads

from ..contracts import Event, EventType, ReservationStatus, Usage, canonical_json

CONTROL_SCOPE = "harness:operations"
PAUSE_SOURCE = "harness:pause"
GLOBAL = "global"
PREFERENCE_CONFIRMATION_SOURCE = "harness:dialogue-preference"


def preference_confirmation(updated, action_id, now):
    return Event(scope_id=updated.scope_id, type=EventType.RUNTIME_CONTROL_CHANGED,
                 source=PREFERENCE_CONFIRMATION_SOURCE, source_event_id=action_id, subject_ref=updated.id,
                 payload={"subscription": updated.model_dump(mode="json")}, occurred_at=now, received_at=now)


def actor_pause_key(scope_id, actor_id):
    return "actor:" + canonical_json([scope_id, actor_id])


def paused_actors(pauses):
    return [tuple(loads(key[6:])) for key in pauses if key.startswith("actor:")]


def pause_keys(scope_id, subscription_id=None, *, actor_id=None):
    keys = [GLOBAL, f"scope:{scope_id}"]
    if subscription_id:
        keys.append(f"subscription:{subscription_id}")
    if actor_id is not None:
        keys.append(actor_pause_key(scope_id, actor_id))
    return keys


def execution_pause_keys(task):
    # Scope pause controls proactive work. Interactive managed turns still run.
    if task.request_key.startswith("dialogue:"):
        return {GLOBAL}
    return pause_keys(task.scope_id, task.subscription_id,
                      actor_id=task.actor_id if task.agent_role == "proactive" else None)


def pause_event(key, paused, now):
    return Event(scope_id=CONTROL_SCOPE, type=EventType.RUNTIME_CONTROL_CHANGED,
                 source=PAUSE_SOURCE, subject_ref=key, payload={"paused": paused}, occurred_at=now, received_at=now)


def day_start(now):
    return now.astimezone(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)


def model_exceeded(rows, scope_id, amount, limits):
    concurrent = 0
    global_total, scope_total = amount.total_tokens, amount.total_tokens
    for scope, status, reserved, settled in rows:
        if status == ReservationStatus.RESERVED:
            concurrent += 1
        charged = Usage.model_validate(settled if settled is not None else reserved).total_tokens
        global_total += charged
        if scope == scope_id:
            scope_total += charged
    exceeded = []
    if limits.max_concurrent_calls and concurrent >= limits.max_concurrent_calls:
        exceeded.append("global_model_concurrency")
    if limits.scope_daily_tokens and scope_total > limits.scope_daily_tokens:
        exceeded.append("scope_daily_tokens")
    if limits.global_daily_tokens and global_total > limits.global_daily_tokens:
        exceeded.append("global_daily_tokens")
    return exceeded
