import asyncio
from dataclasses import replace
import re

import httpx
import pytest

from environments.benchmarks.harness_product import demo
from environments.benchmarks.harness_product.data_delivery import TableExportUnavailable, export_table
from environments.benchmarks.harness_product.inputs import normalize
from environments.benchmarks.harness_product.product import digest, run_case
from harness.runtime.models import result_step, tool_step


@pytest.mark.parametrize("ambiguous", [False, True])
def test_export_uses_only_the_final_verified_query(tmp_path, monkeypatch, ambiguous):
    source = tmp_path / "ledger.csv"
    source.write_text("seats\n2\n7\n", encoding="utf-8")
    case = replace(normalize("dacomp-da", {"task_id": "export", "question": "Export the table", "files": [source.name]},
                             tmp_path), export_csv=True)

    def query_refs(context):
        return re.findall(r"^query_ref: (\S+)", demo.tool_text(context), re.M)

    def write(context):
        tail = query_refs(context)[-1]
        return tool_step(("artifacts.write", {"name": "analysis", "media_type": "text/markdown", "content":
                          f"## Question\nExport the source table.\n## Answer\nThe query output is ready.\n## Evidence\n`{tail}`\n"}))

    def submit(context):
        refs = query_refs(context)
        analysis = re.findall(r"wrote artifact.+? as (art_[a-f0-9]+)", demo.tool_text(context))[-1]
        return result_step("Table ready.", {"analysis": analysis}, refs if ambiguous else refs[-1:])

    def script(case, path):
        return [tool_step(("data.connect", {"path": path, "name": "ledger"})),
                tool_step(("data.query", {"sql": "SELECT count(*) AS rows FROM ledger"})),
                tool_step(("data.query", {"sql": "SELECT seats, CAST(NULL AS DOUBLE) AS pending FROM ledger ORDER BY seats"})),
                write, submit]

    monkeypatch.setattr(demo, "analysis_steps", script)
    out = tmp_path / "run"
    result = asyncio.run(run_case(case, out, max_calls=8, retries=0, url=None, model_name="scripted", token_budget=60_000))
    assert result["tasks"][-1]["status"] == "succeeded", result["tasks"][-1]["error"]
    assert (out / "report.md").is_file()
    export = result["receipt"]["export"]
    if ambiguous:
        assert result["status"] == "failed"
        assert export == {"status": "unavailable", "reason": "the verified submission must select exactly one current query in evidence"}
        assert not (out / "output.csv").exists()
    else:
        assert result["status"] == "delivered"
        data = (out / "output.csv").read_bytes()
        assert data.splitlines() == [b"seats,pending", b"2,", b"7,"]
        assert export["sha256"] == digest(data) and export["rows"] == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("issue", ["wrong_verdict", "capped", "tampered", "ragged"])
async def test_unusable_verified_export_never_writes_csv(tmp_path, issue):
    result_ref, query_ref, csv_ref = (f"art_{digit * 32}" for digit in "123")
    checks = [{"id": key, "status": "passed", "evidence_refs": [query_ref]}
              for key in ("query_evidence", "evidence_refs", "report_numbers")]
    task = {"status": "succeeded", "result_ref": result_ref, "verification": [{
        "result_ref": csv_ref if issue == "wrong_verdict" else result_ref, "status": "passed", "checks": checks,
    }]}
    csv = b"seats,pending\n2\n" if issue == "ragged" else b"seats,pending\n2,\n"
    query = {"csv_ref": csv_ref, "row_count_capped": issue == "capped", "row_count": 1, "columns": ["seats", "pending"]}
    paths = []

    def respond(request):
        ref = request.url.path.split("/")[-1]
        paths.append(ref)
        if ref == query_ref:
            response = httpx.Response(200, json=query)
        else:
            assert ref == csv_ref
            response = httpx.Response(200, content=csv, headers={"Content-Type": "text/csv"})
        response.headers.update({"X-Artifact-Id": ref, "X-Artifact-Offset": "0",
                                 "X-Artifact-Size": str(len(response.content)),
                                 "X-Content-Hash": f"sha256:{digest(response.content)}"})
        if ref == csv_ref and issue == "tampered":
            response.headers["X-Content-Hash"] = f"sha256:{'0' * 64}"
        return response

    async with httpx.AsyncClient(base_url="http://product.invalid", transport=httpx.MockTransport(respond)) as api:
        with pytest.raises(TableExportUnavailable):
            await export_table(api, task, tmp_path)
    assert not (tmp_path / "output.csv").exists()
    assert paths == {"wrong_verdict": [], "capped": [query_ref], "tampered": [query_ref, csv_ref],
                     "ragged": [query_ref, csv_ref]}[issue]
