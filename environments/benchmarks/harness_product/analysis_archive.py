"""Private product evidence, never a report, model input or grading submission."""
import json
import os
import re

import httpx

from harness.contracts import HarnessError
from harness.research_evaluation_formal import _ARTIFACT_LIMIT, _document, _read

from .data_delivery import (
    TableExportUnavailable, _artifact_bytes, _checked_csv, _csv_ref, submitted_tables, verified_query_refs,
)
from .product import LIMIT_TOOLS, digest
from .session import SCOPE


_FILE = "analysis-evidence.json"


class _Missing(ValueError):
    pass


def _selected(task):
    # Submitted evidence can include extra queries. The product records actual
    # dependencies separately, including chart/report sources and CSV outputs.
    cited = verified_query_refs(task)
    checks = [c for v in task["verification"] if v["status"] == "passed" and v["result_ref"] == task["result_ref"]
              for c in v["checks"] if c["status"] == "passed"]
    deliveries = [c["evidence_refs"] for c in checks if c["id"] == "delivery_evidence"]
    # Auxiliary CSV checks belong in the archive, not in the ordered export list.
    support = [c["evidence_refs"] for c in checks if c["id"] == "supporting_queries"]
    if len(support) > 1 or (support and len(cited) != 1):
        raise _Missing("invalid_auxiliary_binding")
    cited = set(cited).union(*support)
    if len(deliveries) != 1:
        raise _Missing("missing_delivery_binding")
    selected = deliveries[0]
    if (not selected or len(selected) > LIMIT_TOOLS or len(set(selected)) != len(selected)
            or not cited.issuperset(selected)):
        raise _Missing("unbound_selection")
    return selected


async def _bound(api, system, task, ref, media, remaining):
    meta = await system.repos.artifacts.get(SCOPE, ref)
    if meta.task_id != task["id"] or meta.scope_id != SCOPE or meta.id != ref or meta.media_type != media:
        raise _Missing("out_of_scope")
    if meta.size_bytes > remaining:
        raise _Missing("size_limit")
    try:
        body = await _artifact_bytes(api, ref, media)
    except TableExportUnavailable as error:
        if isinstance(error.__cause__, httpx.HTTPStatusError):
            status = error.__cause__.response.status_code
            if status in (401, 403):
                raise _Missing("access_denied") from error
            raise _Missing("size_limit" if status == 413 else "artifact_unavailable") from error
        raise _Missing("incomplete_or_inconsistent_response") from error
    if meta.content_hash != "sha256:" + digest(body) or meta.size_bytes != len(body):
        raise _Missing("content_mismatch")
    return meta, body


async def archive_queries(api, system, task, out, report_hash, export=None):
    """All or nothing. Do not fall back to a raw store read on API denial."""
    stage = "selection"
    try:
        if export is not None and export.get("status") != "exported":
            raise _Missing("export_unavailable")
        refs = _selected(task)
        records = []
        remaining = _ARTIFACT_LIMIT
        for ref in refs:
            stage = "query"
            meta, raw = await _bound(api, system, task, ref, "application/json", remaining)
            query = _document(raw)
            if query.get("row_count_capped") is not False:
                raise _Missing("capped_or_unknown")
            if not query.get("csv_ref"):
                raise _Missing("missing_csv_ref")
            csv_ref = _csv_ref(query, ref)
            if meta.source_refs != [csv_ref] or csv_ref in refs:
                raise _Missing("unbound_csv")
            versions = query.get("source_versions")
            if not versions or not all(re.fullmatch("[a-f0-9]{64}", sha) for sha in versions.values()):
                raise _Missing("missing_versions")
            if not query.get("sql", "").strip():
                raise _Missing("missing_sql")
            stage = "csv"
            remaining -= len(raw)
            csv_meta, body = await _bound(api, system, task, csv_ref, "text/csv", remaining)
            if f"sql:{query['query_id']}" not in csv_meta.source_refs:
                raise _Missing("unbound_csv")
            try:
                entry = _checked_csv(query, ref, body)
            except TableExportUnavailable as error:
                raise _Missing("csv_shape_mismatch") from error
            record = dict(query_ref=ref, csv_ref=csv_ref, sql=query["sql"], rows=entry["rows"],
                          source_sha256=sorted(versions.values()), csv_sha256=entry["sha256"])
            if "science" in query:
                audit = query["science"]
                if audit.get("output_sha256") != entry["sha256"]:
                    raise _Missing("science_output_mismatch")
                record["science"] = audit
            # Already submitted tables need no second copy in this private file.
            if export is not None:
                match, = [e for e in export.get("tables", [export]) if e["query_ref"] == ref]
                if match["csv_ref"] != csv_ref or match["sha256"] != entry["sha256"]:
                    raise _Missing("export_mismatch")
                record["submitted"] = match.get("file", "output.csv")
            else:
                record["csv"] = body.decode("utf-8")
            records.append(record)
            remaining -= len(body)

        stage = "archive"
        package = dict(version=1, task_id=task["id"], result_ref=task["result_ref"],
                       report_sha256=report_hash, queries=records)
        payload = json.dumps(package, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode()
        if len(payload) > _ARTIFACT_LIMIT:
            raise _Missing("size_limit")
        path = out / _FILE
        stream = open(path, "xb", opener=lambda name, flags: os.open(name, flags, 0o600))
        try:
            with stream:
                stream.write(payload)
        except OSError:
            path.unlink(missing_ok=True)
            raise
        return {"status": "archived", "sha256": digest(payload), "queries": len(records),
                "science_receipts": sum("science" in row for row in records)}
    except _Missing as error:
        reason = str(error)
    except (HarnessError, httpx.HTTPError):
        reason = "artifact_unavailable"
    except OSError:
        reason = "storage_unavailable"
    except (ValueError, TypeError, KeyError, AttributeError, RecursionError):
        reason = "invalid_evidence"
    return {"status": "unavailable", "stage": stage, "reason": reason}


def read_archive(out, result, *, sample_receipt=None, case=None):
    """Check against the trusted product receipt and, if available, its sample anchor."""
    receipt = (result.get("receipt") or {}).get("analysis_evidence")
    if not receipt or receipt.get("status") != "archived":
        raise ValueError("analysis evidence unavailable")
    payload = _read(out / _FILE, _ARTIFACT_LIMIT)
    if digest(payload) != receipt["sha256"] or (
            sample_receipt is not None and sample_receipt.get("analysis_evidence") != receipt):
        raise ValueError("analysis evidence digest mismatch")
    task = result["tasks"][-1]
    package = _document(payload)
    if (result["status"] != "delivered" or package["version"] != 1 or package["task_id"] != task["id"]
            or package["result_ref"] != task["result_ref"] or package["result_ref"] != result["report"]["ref"]
            or package["report_sha256"] != result["report"]["sha256"]
            or digest(_read(out / "report.md", _ARTIFACT_LIMIT)) != package["report_sha256"]
            or [row["query_ref"] for row in package["queries"]] != _selected(task)):
        raise ValueError("analysis evidence does not match the delivered report")
    queries = package["queries"]
    submission_hash = package["report_sha256"]
    if any("submitted" in row for row in queries):
        if case is None:
            raise ValueError("CSV evidence requires the original submission contract")
        body = _read(out / ("tables.json" if case.csv_files else "output.csv"), _ARTIFACT_LIMIT)
        submission_hash = digest(body)
        tables = submitted_tables(case, result, body)
        for row in queries:
            csv = tables.get(row["submitted"])
            if csv is None or digest(csv) != row["csv_sha256"]:
                raise ValueError("submitted CSV differs from archived evidence")
            row["csv"] = csv.decode("utf-8")
    if sample_receipt is not None and sample_receipt.get("submission_sha256") != submission_hash:
        raise ValueError("analysis evidence does not match the sample submission")
    return queries
