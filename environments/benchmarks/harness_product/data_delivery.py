"""Identify verified current queries and export a single selected CSV."""
import csv
import io
import json
import re

import httpx

from .product import digest


_ARTIFACT_ID = re.compile(r"art_[a-f0-9]{32}")


class TableExportUnavailable(ValueError):
    """The analysis was published but its table cannot be exported."""


def verified_query_refs(task):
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
    ref = verified_query_ref(task)
    try:
        query = json.loads(await _artifact_bytes(api, ref, "application/json"))
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise TableExportUnavailable("invalid stored query record") from error
    if not isinstance(query, dict):
        raise TableExportUnavailable("invalid stored query record")
    file_id = query.get("csv_ref")
    if not isinstance(file_id, str) or not _ARTIFACT_ID.fullmatch(file_id) or file_id == ref:
        raise TableExportUnavailable("query record has no valid CSV artifact ID")
    if query.get("row_count_capped") is not False:
        raise TableExportUnavailable("query CSV is capped or completeness was not recorded")
    columns, row_count = query.get("columns"), query.get("row_count")
    if (not isinstance(columns, list) or not columns or not all(isinstance(name, str) for name in columns)
            or type(row_count) is not int or row_count < 0):
        raise TableExportUnavailable("query CSV schema or row count is missing")
    data = await _artifact_bytes(api, file_id, "text/csv")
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
    (out / "output.csv").write_bytes(data)
    return {"status": "exported", "query_ref": ref, "csv_ref": file_id, "rows": row_count,
            "columns": columns, "blank_counts": blank_counts, "sha256": digest(data)}
