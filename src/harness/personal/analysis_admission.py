"""Rules-only admission for analysis watch: no SQL, no file reads.

The controller sees a source_changed event and a subscription that points at a
baseline. Everything needed to decide is already stored: the baseline's source
digest, the previous decision, the task list and the budget counters.
"""
from __future__ import annotations

from datetime import datetime

from ..contracts import (
    AdmissionDecision,
    Subscription,
    TaskStatus,
)
from .analysis_types import SourceChangedEvent, VERSION_SOURCE

POLICY_VERSION = "analysis-admission@1"
UNFINISHED = {TaskStatus.QUEUED, TaskStatus.RUNNING, TaskStatus.CANCELLING, TaskStatus.WAITING}


def active(sub: Subscription, now: datetime) -> bool:
    from ..contracts import SubscriptionStatus

    return sub.status is SubscriptionStatus.ACTIVE and (sub.expires_at is None or sub.expires_at > now)


def decide_analysis(
    sub: Subscription,
    event,
    baseline: dict | None,
    tasks,
    records,
    daily_usage,
    now: datetime,
    scope_limit: int,
    allowed: bool,
    *,
    versions=None,
) -> AdmissionDecision:
    """Admit, skip or defer; the reason string is what tests and traces read.

    Order follows the task card: a dead subscription or baseline outranks a
    revoked permission, which outranks "nothing changed" and every defer.
    """
    # A scheduled digest adds ``subscription_id`` for routing; admit on its fields.
    data = SourceChangedEvent.model_validate(event.payload, extra="ignore")
    own = [t for t in tasks if t.subscription_id == sub.id]
    versions = versions or {}
    uploaded = event.source == VERSION_SOURCE
    scheduled_revision = event.payload.get("source_revision") if event.source == "scheduler" else None
    managed = uploaded or scheduled_revision is not None
    revision = event.seq if uploaded else scheduled_revision
    version = versions.get(data.path)
    sources = (baseline or {}).get("sources", [])
    source = next((s for s in sources if s["path"] == data.path), None)
    last_admit = next(
        (r for r in reversed(records)
         if r.decision == "admit" and r.input_snapshot.get("path") == data.path),
        None,
    )
    old_sha = last_admit.input_snapshot.get("new_sha256") if last_admit else None

    decision, reason = "admit", "source_changed"
    if not active(sub, now):
        decision, reason = "skip", "subscription_inactive"
    elif baseline is None:
        decision, reason = "skip", "baseline_ended"
    elif not allowed:
        decision, reason = "skip", "resource_permission_revoked"
    elif source is None:
        decision, reason = "skip", "source_not_in_baseline"
    elif versions and (not managed or version is None or version.seq != revision
                       or (scheduled_revision is not None
                           and any(v.received_at > event.occurred_at for v in versions.values()))):
        decision, reason = "skip", "source_revision_superseded"
    elif managed and data.initial:
        decision, reason = "skip", "initial_source_version"
    elif managed and any(src["path"] not in versions for src in sources):
        decision, reason = "defer", "source_version_missing"
    elif not managed and (data.sha256 == source["sha256"] or data.sha256 == old_sha):
        decision, reason = "skip", "unchanged_source"
    elif any(t.status in UNFINISHED for t in own):
        decision, reason = "defer", "subscription_busy"
    elif (daily_usage.model_calls >= sub.daily_budget.model_calls
          or daily_usage.tool_calls >= sub.daily_budget.tool_calls
          or daily_usage.total_tokens >= sub.daily_budget.total_tokens):
        decision, reason = "defer", "daily_budget"
    elif sum(t.agent_role.value == "proactive" and t.status in UNFINISHED for t in tasks) >= scope_limit:
        decision, reason = "defer", "scope_capacity"

    snapshot = {
        "kind": "source_changed", "baseline_ref": sub.baseline_ref, "path": data.path,
        "old_sha256": source["sha256"] if source else None, "new_sha256": data.sha256,
        "watch": sub.watch, "subscription_version": sub.version, "daily_usage": daily_usage.model_dump(),
        "daily_budget": sub.daily_budget.model_dump(), "scope_limit": scope_limit, "resources_allowed": allowed,
    }
    if managed and decision == "admit":
        snapshot["source_versions"] = {
            path: {"path": version.payload["version_path"], "sha256": version.payload["sha256"], "revision": version.seq}
            for path, version in versions.items()
        }
        snapshot["source_revision"] = revision
    return AdmissionDecision(
        subscription_id=sub.id,
        event_id=event.id,
        decision=decision,
        reason=reason,
        policy_version=POLICY_VERSION,
        decided_at=now,
        input_snapshot=snapshot,
    )


__all__ = ["decide_analysis"]
