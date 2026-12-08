"""Registered transformations use the existing scope admission transaction."""

from ..contracts import AdmissionDecision
from .transform_types import lineage_for, version_vector, watch_covered


def decide_rerun(sub, event, tasks, records, usage, versions, paused, now, scope_limit, policy):
    from ..tasks.proactive_controller import UNFINISHED, active, daily_budget_reached, resources_allowed
    from ..contracts import AgentRole
    from pathlib import Path

    sources = {p: versions[p] for p in sub.resources if p in versions}
    lineage = lineage_for(sub.scope_id, sub.subject_ref, sub.watch["pipeline_version"], version_vector(sources), sub.id)
    run_key = lineage["run_key"]
    prior_keys = {record.input_snapshot.get("lineage", {}).get("run_key") for record in records
                  if record.decision == "admit"}
    own = [t for t in tasks if t.subscription_id == sub.id]
    allowed = resources_allowed(sub, policy) and all(
        policy.check_path(Path(p), scope_id=sub.scope_id, role=role).allowed
        for event in versions.values() for p in (event.subject_ref, event.payload["version_path"])
        for role in (AgentRole.MAIN, AgentRole.PROACTIVE)
    )
    reason, decision = "source_changed", "admit"
    if not active(sub, now):
        reason, decision = "subscription_inactive", "skip"
    elif not allowed:
        reason, decision = "resource_permission_revoked", "skip"
    elif event.subject_ref not in sources or sources[event.subject_ref].seq != event.seq:
        reason, decision = "source_revision_superseded", "skip"
    elif run_key in prior_keys or run_key == sub.watch["initial_run_key"]:
        reason, decision = "source_revision_already_admitted", "skip"
    elif len(sources) != len(sub.resources) or not watch_covered(versions):
        reason, decision = "upstream_transform_pending", "defer"
    elif paused:
        reason, decision = "paused", "defer"
    elif any(task.status in UNFINISHED for task in own):
        reason, decision = "subscription_busy", "defer"
    elif daily_budget_reached(usage, sub.daily_budget):
        reason, decision = "daily_budget", "defer"
    elif sum(t.agent_role == AgentRole.PROACTIVE and t.status in UNFINISHED for t in tasks) >= scope_limit:
        reason, decision = "scope_capacity", "defer"
    return AdmissionDecision(
        subscription_id=sub.id, event_id=event.id, decision=decision, reason=reason,
        kind="diff" if decision == "admit" else None, policy_version="transform-admission@1", decided_at=now,
        input_snapshot={"kind": "source_changed", "lineage": lineage, "input_versions": lineage["input_versions"]},
    )
