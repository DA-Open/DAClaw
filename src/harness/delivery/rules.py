"""Deterministic D gate. No model-based scores or external delivery."""
from datetime import timedelta

from ..contracts import FeedbackConflict, FeedbackState, InvalidTransition, NotFound
from ..proactive_types import InboxAcknowledgement, InboxItem
from ..tasks.proactive_controller import active

POLICY_VERSION = "proactive-delivery@1"
ATTEMPT_SOURCE = "delivery.feishu.attempt"
RESULT_SOURCE = "delivery.feishu"
ROUTING_SOURCE = "delivery.feishu.routing"


def quiet(sub, now):
    start, end = sub.quiet_hours
    return (start <= now.hour < end) if start <= end else (now.hour >= start or now.hour < end)


def auto_delivery_allowed(item, sub, now):
    return (item.mode != "silent" and item.suppressed_by != "subscription_silent"
            and sub.delivery_mode != "silent" and not quiet(sub, now))


def versions_are_current(item, current):
    return all(path in current and current[path].seq == version.revision for path, version in item.source_versions.items())


def ack_transition(current, requested, label, label_source):
    """Return whether to advance status and the feedback permitted by this ack."""
    if current == "cancelled":
        raise InvalidTransition("cannot acknowledge a cancelled inbox item")
    allowed = {"pending": {"read", "handled", "ignored"}, "read": {"handled", "ignored"}}
    advance = requested is not None and requested != current
    if advance and requested not in allowed.get(current, ()):
        raise InvalidTransition(f"cannot acknowledge an inbox item from {current} to {requested}")
    return advance, label if advance or label_source == "explicit" else None


def accepts_feedback(record, label_source):
    return label_source != "behavior" or record.label_source != "explicit"


def change_feedback(record, label, label_source, now, *, feedback_reason=None, clear_feedback=False,
                    expected_feedback_version=None):
    if record is None and (label_source == "explicit" or clear_feedback):
        raise NotFound("admission decision not found")
    state = record if record is not None else FeedbackState()
    current = state.feedback()
    if expected_feedback_version is not None and expected_feedback_version != state.feedback_version:
        raise FeedbackConflict(current)
    if record is None:
        return state
    if not accepts_feedback(record, label_source) or (label is None and not clear_feedback):
        return record
    desired = dict(backfill_label=label, label_source=label_source, feedback_reason=feedback_reason)
    if clear_feedback:
        desired = dict.fromkeys(desired)
    if all(current[key] == value for key, value in desired.items()):
        return record
    # Behavior records the status signal. Only explicit feedback advances the edit version.
    version = record.feedback_version + int(clear_feedback or label_source == "explicit")
    return record.model_copy(update={**desired, "backfilled_at": now, "feedback_version": version})


def acknowledged_item(item, record):
    return InboxAcknowledgement.model_validate(item.model_dump() | record.feedback())


def suppress_duplicate(item, previous, now):
    if item.mode != "silent" and previous and previous.valid_until > now and previous.severity >= item.score:
        return item.model_copy(update={"mode": "silent", "suppressed_by": item.suppressed_by or "dedup"})
    return item


def delivery_item(task, sub, record, card, now, *, allowed):
    findings = card["profile"]["findings"]
    relevant = task.subject_ref == sub.subject_ref
    relevance = 2 if relevant else 0
    impact = max((f["impact"] for f in findings), default=0)
    urgency = max((f["urgency"] for f in findings), default=0)
    score = 2 * relevance + impact + urgency
    offset = {"quiet": 2, "normal": 0, "eager": -1}[sub.proactivity]
    mode = "notify" if score >= 7 + offset else "digest" if score >= 4 + offset else "silent"
    if not relevant or not allowed or not active(sub, now) or quiet(sub, now) or sub.delivery_mode == "silent":
        mode = "silent"
    version = record.input_snapshot["data_version"]
    return InboxItem(scope_id=task.scope_id, subscription_id=sub.id, task_id=task.id,
        result_ref=task.result_ref, subject_ref=task.subject_ref, data_version=version,
        topic=(sub.goal if record.input_snapshot.get("source_versions") else
               ("Data card: " + task.subject_ref.rsplit("/", 1)[-1]))[:80], mode=mode, score=score,
        source_versions=record.input_snapshot.get("source_versions", {}),
        keywords=list(dict.fromkeys(word for table in card["profile"]["tables"] for word in [table["table"], *table["columns"]])),
        dedup_key=f"{sub.id}:{task.subject_ref}:{version}", valid_until=now + timedelta(seconds=sub.result_ttl_seconds),
        created_at=now)
