"""Shared pause state and model-call limits over the existing event and usage tables."""
from datetime import timezone

from ..contracts import Event, EventType, ReservationStatus, Usage

CONTROL_SCOPE = "harness:operations"
PAUSE_SOURCE = "harness:pause"
GLOBAL = "global"


def pause_keys(scope_id, subscription_id=None):
    keys = [GLOBAL, f"scope:{scope_id}"]
    if subscription_id:
        keys.append(f"subscription:{subscription_id}")
    return keys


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
