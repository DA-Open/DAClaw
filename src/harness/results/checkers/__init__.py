"""Checkers beyond the document ones (registered in results/verifier.py).

Each checker has the same signature as the document checkers: it receives the
check spec and a CheckContext, and returns a CheckResult.
"""

from __future__ import annotations

import hashlib
import json
import re

from ...contracts import ActionStatus, CheckResult, HarnessError, NotFound, ToolResult, ToolStatus, VerificationStatus

_READ_ONLY = re.compile(r"^\s*(?:select|with)\b", re.IGNORECASE)
_COMMENT = re.compile(r"^\s*(?:--[^\n]*\n|/\*.*?\*/\s*)", re.DOTALL)


def _result(spec_id: str, status: VerificationStatus, detail: str = "", evidence: list[str] | None = None) -> CheckResult:
    return CheckResult(id=spec_id, status=status, detail=detail, evidence_refs=evidence or [])


def _strip_comments(sql: str) -> str:
    text = sql
    while True:
        match = _COMMENT.match(text)
        if not match:
            return text
        text = text[match.end():]


async def successful_tool_results(actions, artifacts, actor, task_id, tool):
    results = []
    for action in actions:
        if (action.task_id != task_id or action.tool != tool or not action.read_only
                or action.status != ActionStatus.SUCCEEDED or not action.result_ref):
            continue
        stored = await artifacts.read(action.result_ref, actor)
        result = ToolResult.model_validate_json(stored.content)
        if result.status == ToolStatus.SUCCEEDED:
            results.append((action, result))
    return results


async def query_evidence(spec, ctx) -> CheckResult:
    """Require each citation to be the record returned by a successful query on this task."""
    refs = list(ctx.candidate.evidence_refs)
    if not refs:
        return _result(spec.id, VerificationStatus.FAILED, "the result cites no query evidence")
    problems: list[str] = []
    evidence: list[str] = []
    receipts = {}
    for _, result in await successful_tool_results(ctx.actions, ctx.artifacts, ctx.actor, ctx.task.id, "data.query"):
        data = result.data or {}
        query_ref = data.get("query_ref")
        if isinstance(query_ref, str) and query_ref in result.artifact_refs:
            receipts[query_ref] = result

    for ref in refs:
        reason, message, kind = await _query_problem(ctx, ref, receipts.get(ref))
        if ctx.query_checks is not None:
            ctx.query_checks.append({
                "ref_sha256": hashlib.sha256(ref.encode()).hexdigest(),
                "binding": ("completed" if ctx.complete_report else "derived")
                if ref in (ctx.output_evidence or ()) else "manual",
                "sql_form": kind, "reason": reason,
            })
        if reason:
            identifier = ref if re.fullmatch(r"[\w-]{1,96}", ref) else "(invalid ID)"
            problems.append(f"evidence {identifier} [{reason}] {message}")
        else:
            evidence.append(ref)
    if problems:
        return _result(spec.id, VerificationStatus.FAILED, "; ".join(problems), evidence)
    return _result(spec.id, VerificationStatus.PASSED, f"{len(evidence)} query record(s) cited", evidence)


async def _query_problem(ctx, ref, receipt):
    if receipt is None:
        return "not_returned", "was not returned by a successful data.query on this task", None
    try:
        content = await ctx.artifacts.read(ref, ctx.actor)
    except NotFound:
        return "missing", "does not exist in this scope", None
    except HarnessError:
        return "unreadable", "cannot be read", None
    if not content.ref.media_type.startswith(("application/json", "text/")):
        return "media", "is not a stored query", None
    try:
        payload = json.loads(content.content.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return "invalid_json", "is not JSON", None
    if not isinstance(payload, dict):
        return "invalid_record", "is not a query record", None
    sql = payload.get("sql")
    if not isinstance(sql, str) or not sql.strip():
        return "missing_sql", "carries no SQL", None
    head = _strip_comments(sql.strip()).lstrip()
    form = re.match(r"(?i)(select|with|from|values|describe|show|summarize)\b", head)
    kind = form[1].lower() if form else ("parenthesized" if head.startswith("(") else "other")
    # A receipt comes from the successful, read-only action, never candidate text.
    # Old records without the connector digest retain the legacy restriction.
    returned = receipt.artifact_refs
    receipt = receipt.data
    if "read_sql_sha256" in receipt:
        if receipt["read_sql_sha256"] != hashlib.sha256(sql.encode()).hexdigest():
            return "sql_mismatch", "does not match the executed read", kind
        if (not receipt.get("query_id") or payload.get("query_id") != receipt["query_id"]
                or payload.get("csv_ref") not in returned or payload.get("csv_ref") == ref
                or payload.get("columns") != receipt.get("columns") or "row_count" not in receipt):
            return "receipt_mismatch", "does not match the returned query and CSV", kind
    elif not _READ_ONLY.match(head):
        return "unverified_read", "is not a read verified by this stored receipt", kind
    count = payload.get("row_count")
    if type(count) is not int or count < 0 or receipt.get("row_count", count) != count:
        return "row_count", "has no matching row_count", kind
    return None, None, kind


__all__ = ["query_evidence"]
