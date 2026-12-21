"""Export only the CSVs selected by the verified analysis."""
import csv
import io
import json
import re

import httpx

from harness.research_evaluation_formal import _ARTIFACT_LIMIT, _document

from .product import digest


_ARTIFACT_ID = re.compile(r"art_[a-f0-9]{32}")


class TableExportUnavailable(ValueError):
    """The analysis was published but its table cannot be exported."""


def verified_query_refs(task, *, ordered=False):
    result_ref = task.get("result_ref")
    verdicts = [v for v in task["verification"] if v["status"] == "passed" and v["result_ref"] == result_ref]
    if task["status"] != "succeeded" or not result_ref or len(verdicts) != 1:
        raise TableExportUnavailable("missing unique final product verification for this result")
    checks = {c["id"]: c for c in verdicts[0]["checks"] if c["status"] == "passed"}
    query = checks.get("query_evidence") or checks.get("analysis_time_evidence")
    if query is None or "evidence_refs" not in checks or "report_numbers" not in checks:
        raise TableExportUnavailable("missing passed query, citation, or report checks")
    refs = set(query["evidence_refs"])
    if refs != set(checks["evidence_refs"]["evidence_refs"]):
        raise TableExportUnavailable("current queries differ from the verified evidence")
    if any(not isinstance(ref, str) or not _ARTIFACT_ID.fullmatch(ref) for ref in refs):
        raise TableExportUnavailable("invalid verified query artifact ID")
    if ordered:
        selected = query["evidence_refs"]
        if len(refs) != len(selected) or selected != checks["evidence_refs"]["evidence_refs"]:
            raise TableExportUnavailable("ambiguous CSV evidence order")
        return selected
    return refs


def verified_query_ref(task):
    refs = verified_query_refs(task)
    if len(refs) != 1:
        raise TableExportUnavailable("the verified submission must select exactly one current query in evidence")
    return refs.pop()


async def _artifact_bytes(api, ref, media_type):
    try:
        response = (await api.get(f"/artifacts/{ref}")).raise_for_status()
    except httpx.HTTPStatusError as error:
        raise TableExportUnavailable(f"{media_type} artifact unavailable (HTTP {error.response.status_code})") from error
    body = response.content
    headers = response.headers
    if (response.status_code != 200 or headers.get("content-type", "").partition(";")[0] != media_type
            or headers.get("x-artifact-id") != ref or headers.get("x-artifact-offset") != "0"
            or headers.get("x-artifact-size") != str(len(body)) or headers.get("x-content-hash") != f"sha256:{digest(body)}"):
        raise TableExportUnavailable(f"incomplete or inconsistent {media_type} artifact response")
    return body


async def export_table(api, task, out):
    entry, data = await _table(api, verified_query_ref(task))
    (out / "output.csv").write_bytes(data)
    return entry


async def _table(api, ref, *, complete=False):
    try:
        query = json.loads(await _artifact_bytes(api, ref, "application/json"))
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise TableExportUnavailable("invalid stored query record") from error
    file_id = _csv_ref(query, ref, complete=complete)
    data = await _artifact_bytes(api, file_id, "text/csv")
    return _checked_csv(query, ref, data), data


def _csv_ref(query, ref, *, complete=False):
    if not isinstance(query, dict):
        raise TableExportUnavailable("invalid stored query record")
    file_id = query.get("csv_ref")
    if not isinstance(file_id, str) or not _ARTIFACT_ID.fullmatch(file_id) or file_id == ref:
        raise TableExportUnavailable("query record has no valid CSV artifact ID")
    if complete and query.get("full_csv") is not True:
        raise TableExportUnavailable("every submitted table must use full_csv=true")
    if query.get("row_count_capped") is not False:
        raise TableExportUnavailable("query CSV is capped or completeness was not recorded")
    columns, row_count = query.get("columns"), query.get("row_count")
    if (not isinstance(columns, list) or not columns or not all(isinstance(name, str) for name in columns)
            or type(row_count) is not int or row_count < 0):
        raise TableExportUnavailable("query CSV schema or row count is missing")
    return file_id


def _checked_csv(query, ref, data):
    file_id, columns, row_count = query["csv_ref"], query["columns"], query["row_count"]
    try:
        rows = csv.reader(io.StringIO(data.decode("utf-8-sig"), newline=""), strict=True)
        if next(rows, None) != columns:
            raise TableExportUnavailable("CSV header differs from the verified query")
        count = 0
        blank_counts = [0] * len(columns)
        for row in rows:
            if len(row) != len(columns):
                raise TableExportUnavailable("CSV row width differs from the verified query")
            count += 1
            for index, cell in enumerate(row):
                if not cell.strip():
                    blank_counts[index] += 1
        if count != row_count:
            raise TableExportUnavailable("CSV row count differs from the verified query")
    except (UnicodeDecodeError, csv.Error) as error:
        raise TableExportUnavailable("malformed query CSV artifact") from error
    return {"status": "exported", "query_ref": ref, "csv_ref": file_id, "rows": row_count,
            "columns": columns, "blank_counts": blank_counts, "sha256": digest(data)}


async def export_tables(api, task, out, case):
    """Seal only the current queries explicitly cited in public file order."""
    refs = verified_query_refs(task, ordered=True)
    if len(refs) != len(case.csv_files):
        raise TableExportUnavailable("one final query is required per CSV")
    entries = []
    for name, ref in zip(case.csv_files, refs, strict=True):
        record, data = await _table(api, ref, complete=True)
        entries.append({"file": name, **record, "csv": data.decode("utf-8")})
    if len({entry["csv_ref"] for entry in entries}) != len(entries):
        raise TableExportUnavailable("duplicate CSV artifact")
    package = dict(version=1, case=case.id, input_sha256=case.fingerprint()[0],
                   result_ref=task["result_ref"], tables=entries)
    payload = json.dumps(package, ensure_ascii=False, separators=(",", ":")).encode()
    if len(payload) > _ARTIFACT_LIMIT:
        raise TableExportUnavailable("CSV package exceeds the submission limit")
    (out / "tables.json").write_bytes(payload)
    return {"status": "exported", "sha256": digest(payload),
            "tables": [{k: v for k, v in row.items() if k != "csv"} for row in entries]}


def submitted_tables(case, result, payload):
    """Recheck the sealed submission against the final product receipt before grading."""
    if len(payload) > _ARTIFACT_LIMIT:
        raise ValueError("CSV submission exceeds the submission limit")
    try:
        return _verified_tables(case, result, payload)
    except (AttributeError, KeyError, IndexError, TypeError) as exc:
        raise ValueError("malformed CSV submission or receipt") from exc


def _verified_tables(case, result, payload):
    export = (result.get("receipt") or {}).get("export") or {}
    if (result.get("case") != case.id or result.get("suite") != "agenticdatabench"
            or result.get("status") != "delivered" or not result.get("tasks")
            or result.get("input_sha256") != case.fingerprint()[0]
            or export.get("status") != "exported" or export.get("sha256") != digest(payload)):
        raise ValueError("unbound CSV delivery")
    task = result["tasks"][-1]
    if not case.csv_files:
        if export.get("query_ref") != verified_query_ref(task):
            raise ValueError("wrong final CSV query")
        return {"output.csv": payload}
    package = _document(payload)
    records = package.pop("tables")
    refs = verified_query_refs(task, ordered=True)
    if (package != dict(version=1, case=case.id, input_sha256=result["input_sha256"], result_ref=task["result_ref"])
            or not isinstance(records, list) or len(refs) != len(case.csv_files)):
        raise ValueError("wrong CSV package identity or table count")
    bodies = {}
    for entry, name, ref in zip(records, case.csv_files, refs, strict=True):
        body = entry.pop("csv").encode("utf-8")
        if (entry["file"] != name or entry["query_ref"] != ref or entry["status"] != "exported"
                or not _ARTIFACT_ID.fullmatch(entry["csv_ref"]) or entry["csv_ref"] in refs
                or entry["sha256"] != digest(body)):
            raise ValueError("CSV slot differs from the verified submission")
        bodies[name] = body
    if records != export.get("tables") or len({entry["csv_ref"] for entry in records}) != len(records):
        raise ValueError("CSV package does not match the exported artifacts")
    return bodies
