import asyncio
from dataclasses import replace
import re

import httpx
import pytest

from environments.benchmarks.harness_product import demo
from environments.benchmarks.harness_product.data_delivery import TableExportUnavailable, export_table
from environments.benchmarks.harness_product.inputs import normalize
from environments.benchmarks.harness_product.product import archive_attachments, digest, run_case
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


def test_archive_only_published_html_linked_to_final_answer(tmp_path, monkeypatch):
    source = tmp_path / "ledger.csv"
    source.write_bytes(b"seats\n2\n7\n")
    case = normalize("dacomp-da", {"task_id": "summary", "question": "Report the total seats with a chart and HTML brief.",
                                  "files": [source.name]}, tmp_path)

    def chart(ctx, title):
        return tool_step(("charts.render", {"query_ref": demo.query_parts(ctx)[0], "title": title}))

    def selected(ctx, name):
        return re.findall(rf"^{name}_ref: (art_[a-f0-9]+)", demo.tool_text(ctx), re.M)[-1]

    def write(ctx):
        ref, period, _ = demo.query_parts(ctx)
        return tool_step(("artifacts.write", {
            "name": "analysis", "content": "## Question\nSeats?\n## Answer\nTotal **{{total}}**.\n## Evidence\n" + ref,
            "number_refs": [{"label": "total", "query_ref": ref, "column": "seats", "row": 0, "period": period}],
        }), ("reports.render", {"title": "Capacity brief", "sections": [
            {"type": "chart", "chart_ref": selected(ctx, "chart")}, {"type": "table", "query_ref": ref}]}))

    def submit(ctx):
        step = demo.submit_analysis(ctx)
        step.candidate.artifact_refs.update(chart=selected(ctx, "chart"), report=selected(ctx, "report"))
        return step

    def script(case, path):
        return [tool_step(("data.connect", {"path": path, "name": "ledger"})),
                tool_step(("data.query", {"sql": "SELECT 'current' AS period, SUM(seats) AS seats FROM ledger"})),
                lambda ctx: chart(ctx, "Superseded"), lambda ctx: chart(ctx, "Final seats"), write, submit]

    monkeypatch.setattr(demo, "analysis_steps", script)
    out = tmp_path / "run"
    result = asyncio.run(run_case(case, out, max_calls=6, retries=0, url=None, model_name="scripted", token_budget=65_000))
    assert result["status"] == "delivered", result
    markdown = (out / "report.md").read_text(encoding="utf-8")
    assert "**9<!-- da-ref:" in markdown and " -->**" in markdown
    assert "{{total}}" not in markdown
    assert (out / "answer.txt").read_text(encoding="utf-8") == "Total **9**."
    attachments = result["receipt"]["attachments"]
    assert sorted(row["kind"] for row in attachments) == ["chart", "report"]
    assert len(list(out.glob("*.html"))) == 2
    for row in attachments:
        query_ref, = row["query_refs"]
        html = (out / row["file"]).read_bytes()
        assert row["status"] == "archived" and row["sha256"] == digest(html)
        assert query_ref in markdown and b"Final seats" in html and b"Superseded" not in html


@pytest.mark.asyncio
@pytest.mark.parametrize("denied", ["listing", "view", "corrupt"])
async def test_archive_never_falls_back_to_raw_attachment(tmp_path, denied):
    chart = "art_" + "a" * 32
    task = {"result_ref": "result", "verification": [{"status": "passed", "result_ref": "result", "checks": [
        {"id": "chart_provenance", "status": "passed", "evidence_refs": [chart]}]}]}

    def handle(request):
        if request.url.path == "/items":
            if denied == "listing":
                return httpx.Response(403)
            return httpx.Response(200, json={"items": [{"id": chart, "kind": "chart", "verified_html_hash": "sha256:bad"}]})
        assert request.url.path == f"/items/{chart}/view"
        return httpx.Response(403 if denied == "view" else 200, content=b"unverified",
                              headers={"content-type": "text/html", "x-content-hash": "sha256:bad"})

    out = tmp_path / "archive"
    out.mkdir()
    async with httpx.AsyncClient(base_url="http://test", transport=httpx.MockTransport(handle)) as api:
        entry, = await archive_attachments(api, None, "/items", task, out)
    assert entry["status"] == "unavailable" and not list(out.iterdir())
