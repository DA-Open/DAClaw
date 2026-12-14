"""Materialize the complete CSV behind a verified, single-query product report."""
import csv
import io
import re

from .product import digest


async def export_table(api, report, out):
    refs = set(re.findall(rb'"query_ref"\s*:\s*"(art_[a-zA-Z0-9]+)"', report))
    if len(refs) != 1:
        raise ValueError("one explicitly cited query is required")
    ref = refs.pop().decode()
    query = (await api.get(f"/artifacts/{ref}")).raise_for_status().json()
    file_id = query["csv_ref"]
    if not re.fullmatch(r"art_[a-zA-Z0-9]+", file_id) or query.get("row_count_capped", True):
        raise ValueError("incomplete table evidence")
    data = (await api.get(f"/artifacts/{file_id}")).raise_for_status().content
    rows = csv.reader(io.StringIO(data.decode("utf-8-sig"), newline=""))
    if next(rows, None) != query["columns"] or sum(1 for _ in rows) != query["row_count"]:
        raise ValueError("partial CSV or schema mismatch")
    (out / "output.csv").write_bytes(data)
    return {"query_ref": ref, "rows": query["row_count"], "sha256": digest(data)}
