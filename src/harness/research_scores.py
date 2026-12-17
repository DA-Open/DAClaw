"""Small account-scoped result projections. No prompts, tool traces or paths."""
from datetime import datetime
from hashlib import sha256
import json
import os
from pathlib import Path
import re

from .evaluation_profile import FORMAL_EFFORT, FORMAL_MODEL, validate_solver
from .research_assessment import GRADERS, assessment_kind
from .research_benchmarks import SAMPLES, SELECTED_APPWORLD_CALLS
from .research_evaluation_formal import _MAX_MODEL_CALLS, _SPECS, _document, _read

SUITES = (*_SPECS, *SAMPLES)
TERMINAL = frozenset(("completed", "cancelled", "failed", "interrupted"))
LIVE = frozenset(("running", "cancelling"))


def describe(suite):
    if suite in SAMPLES:
        spec = SAMPLES[suite]
        return spec.label, spec.group, spec.calls
    if suite == "appworld":
        return _SPECS[suite][1], "action", SELECTED_APPWORLD_CALLS
    return _SPECS[suite][1], "data", _MAX_MODEL_CALLS


def verdict(suite, result):
    """Return score scope and a tri-state verdict, never grade absence as failure."""
    assessment = result.get("assessment") or {}
    kind, status = assessment.get("kind"), assessment.get("outcome")
    if kind == "component" and GRADERS.get(suite, ("",))[0] == kind:
        return kind, status == "passed" if status in ("passed", "failed") else None
    if kind in ("pending", "human"):
        return kind, None
    grade = result.get("grading")
    if grade in ("passed", "failed") and assessment_kind(suite, replay=True) == "task":
        return "task", grade == "passed"
    return assessment_kind(suite), None


def legacy_score(row, *, offline=False):
    if row["status"] not in (*TERMINAL, "timed_out"):
        return None
    result = row["result"] or {}
    status = "failed" if row["status"] == "timed_out" else row["status"]
    count = len(row["cases"])
    if offline:
        suite, label, kind, passed, calls = "offline", "离线验证", "offline", None, 0
        submitted = sum(item.get("verified") is True for item in result.get("cases", ()))
    else:
        suite = row["cases"][0]
        if suite not in SUITES or count != 1:
            return None
        label, _, calls = describe(suite)
        if suite == "appworld":
            calls = _MAX_MODEL_CALLS
        submitted = int(bool(result.get("submission_sha256")))
        kind, passed = verdict(suite, result)
        if not submitted or status != "completed":
            passed = None
    revision = (result.get("build") or {}).get("revision")
    return dict(id=row["id"], suite=suite, label=label, split="历史样例", kind=kind, status=status,
                created_at=row["created_at"].isoformat(), updated_at=row["updated_at"].isoformat(),
                total=None, planned=count, finished=count if status == "completed" else 0,
                submitted=submitted, graded=int(passed is not None), passed=int(passed is True),
                errors=int(status == "failed"), calls=0 if offline else result.get("model_calls"),
                max_calls=calls, model=None if offline else FORMAL_MODEL,
                source="offline" if offline else "formal",
                **({"revision": revision} if revision and re.fullmatch("[0-9a-f]{12}", revision) else {}))


def archive_name(actor):
    identity = json.dumps([actor.scope_id, actor.actor_id], separators=(",", ":"))
    return sha256(identity.encode()).hexdigest() + ".json"


def score_fields(item):
    """Validate the public fields of both local receipts and imported reports."""
    suite = item["suite"]
    _, _, cap = describe(suite)
    kind, status = item["kind"], item["status"]
    allowed = {assessment_kind(suite, isolated_datasci=True), assessment_kind(suite, replay=True), "pending"}
    if (status not in TERMINAL or kind not in allowed or not re.fullmatch(r"[a-f0-9]{32}", item["id"])
            or not (re.fullmatch(r"[\w ·-][\w .·-]{0,63}", item["split"])
                    or (suite == "tau2" and item["split"] == "retail/en"))
            or ("effort" not in item and item["model"] != FORMAL_MODEL)):
        raise ValueError
    validate_solver(item["model"], item.get("effort", FORMAL_EFFORT))
    counts = {name: item[name] for name in ("planned", "finished", "submitted", "graded", "passed", "errors")}
    qty, total, calls = counts["planned"], item["total"], item["calls"]
    legacy = suite == "appworld" and item["split"] == "历史样例" and total is None
    if legacy:
        cap = _MAX_MODEL_CALLS
    if (not all(type(v) is int for v in counts.values()) or not 1 <= qty <= 10_000_000
            or type(item.get("max_calls")) is not int or item["max_calls"] != qty * cap
            or not (0 <= counts["passed"] <= counts["graded"] <= counts["submitted"] <= counts["finished"] <= qty)
            or not 0 <= counts["errors"] <= counts["finished"]
            or (status == "completed" and counts["finished"] != qty)
            or (kind in ("pending", "human") and counts["graded"])
            or (total is not None and (type(total) is not int or not qty <= total <= 10_000_000))
            or (calls is not None and (type(calls) is not int or not 0 <= calls <= cap * qty))):
        raise ValueError
    created = datetime.fromisoformat(item["created_at"])
    updated = datetime.fromisoformat(item["updated_at"])
    if not created.tzinfo or not updated.tzinfo or created > updated:
        raise ValueError
    revision = item.get("revision", "")
    if not isinstance(revision, str) or (revision and not re.fullmatch("[a-f0-9]{7,40}", revision)):
        raise ValueError
    extras = {}
    if "effort" in item:
        extras["effort"] = item["effort"]
    if "sql_compile_failed" in item:
        failures = item["sql_compile_failed"]
        if (suite != "spider2" or kind != "task" or type(failures) is not int
                or not 0 < failures <= counts["submitted"] - counts["graded"]):
            raise ValueError("invalid SQL component count")
        extras["sql_compile_failed"] = failures
    if "metrics" in item:
        metrics = item["metrics"]
        if (suite != "memoryagentbench" or not isinstance(metrics, dict) or not metrics
                or not metrics.keys() <= {"exact_match", "substring_exact_match"}):
            raise ValueError("unsupported memory metric")
        for group in metrics.values():
            if (not isinstance(group, dict) or set(group) != {"passed", "graded"}
                    or any(type(n) is not int for n in group.values())
                    or not 0 <= group["passed"] <= group["graded"] or group["graded"] == 0):
                raise ValueError("invalid metric counts")
        if any(sum(g[k] for g in metrics.values()) != counts[k] for k in ("passed", "graded")):
            raise ValueError("unequal metric totals")
        extras["metrics"] = metrics
    return dict(id=item["id"], suite=suite, split=item["split"],
                model=item["model"], kind=kind, status=status,
                created_at=created.isoformat(), updated_at=updated.isoformat(), total=total,
                calls=calls, max_calls=qty * cap, **counts, **extras, **({"revision": revision} if revision else {}))


MAX_REPORT_BYTES = 1_048_576


def report_rows(actor, report):
    if (report.get("owner") != archive_name(actor)[:-5] or report.get("schema") != "dara.scores.v1"
            or not isinstance(report.get("rows"), list) or len(report["rows"]) > 1000):
        raise ValueError("invalid score report")
    rows = [score_fields(item) for item in report["rows"]]
    if len({item["id"] for item in rows}) != len(rows):
        raise ValueError("duplicate score IDs")
    return rows


def published_scores(actor):
    folder = os.environ.get("DARA_EVAL_SCORE_DIRECTORY")
    if not folder or not Path(folder).is_absolute():
        return []
    try:
        report = _document(_read(Path(folder) / archive_name(actor), MAX_REPORT_BYTES))
        return [row | dict(id="published_" + row["id"], label=describe(row["suite"])[0], source="imported")
                for row in report_rows(actor, report)]
    except (TypeError, ValueError, KeyError, OSError, RuntimeError):
        return []
