"""One analysis contract, with historical evidence only for an enabled Main.

The persisted request and its idempotency hash keep their original version.
Neither the resolved pack nor a dialogue key grants access to a data source.
"""
from __future__ import annotations

from ..contracts import Acceptance, AgentRole, FeatureFlags, Task, TaskRequest

ANALYSIS_V4 = "data_analysis@4"
ANALYSIS_V5 = "data_analysis@5"
VERSIONED_ANALYSIS = frozenset({ANALYSIS_V4, ANALYSIS_V5})
MAIN_MEMORY_TOOLS = frozenset({"memory.search", "memory.read"})


def is_dialogue_analysis(task: Task | TaskRequest) -> bool:
    return task.capability_ref == ANALYSIS_V5 and task.request_key.startswith("dialogue:")


def analysis_pack(ref: str, role: str, flags: FeatureFlags) -> str:
    if ref == ANALYSIS_V5 and (role != AgentRole.MAIN or not flags.main_memory_lookup):
        return ANALYSIS_V4
    return ref


def analysis_contract(task: Task | TaskRequest, role: str, flags: FeatureFlags) -> tuple[str, Acceptance]:
    ref = analysis_pack(task.capability_ref, role, flags)
    if task.capability_ref != ANALYSIS_V5:
        return ref, task.acceptance
    evidence_check = "analysis_time_evidence" if ref == ANALYSIS_V5 else "query_evidence"
    checks = {}
    for check in task.acceptance.checks:
        if check.id in {"query_evidence", "analysis_time_evidence"}:
            check = check.model_copy(update={"id": evidence_check})
        checks.setdefault(check.id, check)
    return ref, task.acceptance.model_copy(update={"checks": list(checks.values())})
