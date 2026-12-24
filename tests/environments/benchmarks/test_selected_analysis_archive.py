"""Synthetic evidence only. Never use a question bank or a network model."""
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from harness.contracts import NotFound

from environments.benchmarks.harness_product import product, sample_run
from environments.benchmarks.harness_product.analysis_archive import archive_queries, read_archive
from environments.benchmarks.harness_product.data_delivery import export_table, submitted_tables
from environments.benchmarks.harness_product.inputs import Case


@pytest.mark.asyncio
async def test_verified_report_keeps_only_selected_query(tmp_path, monkeypatch):
    case = Case("dacomp-da", "local-sum", "For 2030-04, how many confirmed seats are there?",
                data=(("counts.csv", b"seats\n3\n8\n"),))
    original = product.demo.analysis_steps

    def steps(case, path):
        script = original(case, path)
        script.insert(1, product.demo.tool_step(("data.query", {"sql": "SELECT 'unused' AS note FROM ledger"})))
        return script

    async def generate(suite, bank, folder, spec):
        folder.mkdir()
        run = await product.run_case(case, folder / "product", max_calls=spec.calls, retries=0, url=None,
                                     model_name="offline", token_budget=96000)
        product.write_json(folder / "run.json", run)
        return run["adapter_calls"], run["status"] == "delivered", "product/report.md"

    monkeypatch.setattr(product.demo, "analysis_steps", steps)
    monkeypatch.setattr(sample_run, "generate", generate)
    monkeypatch.setattr(sample_run, "formal_config", lambda: SimpleNamespace(api_key=lambda: None))
    monkeypatch.setattr(sample_run, "run_metadata", lambda *_: {"reasoning_effort": "scripted"})
    monkeypatch.setattr(sample_run, "selected_sample", lambda *_: SimpleNamespace(calls=6, task=case.id, blocked=False))
    target = tmp_path / "offline"
    await sample_run.run(case.suite, None, target)
    sample = sample_run.read(target / "sample.json")
    result = sample_run.read(target / "sample/run.json")
    out = target / "sample/product"
    assert sample["evidence"] == "product/report.md"
    assert sample["submission_sha256"] == product.digest((out / "report.md").read_bytes())
    assert result["status"] == "delivered"
    archive = result["receipt"]["analysis_evidence"]
    assert archive["status"] == "archived"
    data = (out / "analysis-evidence.json").read_bytes()
    assert archive["sha256"] == product.digest(data)
    record, = json.loads(data)["queries"]
    assert "SUM(seats)" in record["sql"] and "11" in record["csv"]
    assert b"unused" not in data and b"counts.csv" not in data and "science" not in record
    assert record["source_sha256"] == [product.digest(case.data[0][1])]
    for filename in ("report.md", "answer.txt"):
        body = (out / filename).read_bytes()
        assert b"SUM(seats)" not in body and b"unused" not in body
    assert archive["science_receipts"] == 0
    assert read_archive(out, result, sample_receipt=sample) == [record]
    with pytest.raises(ValueError, match="sample submission"):
        read_archive(out, result, sample_receipt={**sample, "submission_sha256": "0"*64})
    with pytest.raises(ValueError, match="digest"):
        read_archive(out, result, sample_receipt={"analysis_evidence": {}})
    with pytest.raises(ValueError, match="unavailable"):
        read_archive(out, {**result, "receipt": {}})
    with pytest.raises(ValueError, match="delivered report"):
        read_archive(out, {**result, "tasks": [{**result["tasks"][-1], "id": "another-task"}]})
    (out / "analysis-evidence.json").write_bytes(data.replace(b"SUM", b"MAX"))
    with pytest.raises(ValueError, match="digest"):
        read_archive(out, result)


@pytest.mark.asyncio
@pytest.mark.parametrize("change,reason", [
    ("capped", "capped_or_unknown"), ("wrong_task", "out_of_scope"), ("wrong_scope", "out_of_scope"),
    ("truncated", "incomplete_or_inconsistent_response"), ("forbidden", "access_denied"),
    ("unavailable", "artifact_unavailable"),
    ("missing_meta", "artifact_unavailable"), ("invalid_csv", "invalid_evidence"),
    ("over_limit", "size_limit"), ("changed", "content_mismatch"), ("no_versions", "missing_versions"),
    ("unknown_query", "unbound_selection"), ("missing_csv", "missing_csv_ref"),
    ("wrong_count", "csv_shape_mismatch"), ("wrong_binding", "unbound_csv"), ("exported", None),
])
async def test_isolated_artifact_boundaries(tmp_path, change, reason):
    ref, csv_ref, extra = ["art_" + c*32 for c in "abc"]
    report = b"synthetic report"
    query = dict(query_id="q_x", sql="SELECT sum(x) AS total FROM t", columns=["total"],
                 row_count=2 if change == "wrong_count" else 1, row_count_capped=change == "capped",
                 source_versions={} if change == "no_versions" else {"/private/data": "2"*64},
                 csv_ref=None if change == "missing_csv" else "invalid" if change == "invalid_csv" else csv_ref)
    bodies = {ref: json.dumps(query).encode(), csv_ref: b"total\n18\n"}
    checks = [dict(id=name, status="passed", evidence_refs=[ref] if change == "exported" else [extra, ref])
              for name in ("analysis_time_evidence", "evidence_refs", "report_numbers")]
    checks.append(dict(id="delivery_evidence", status="passed",
                       evidence_refs=["art_" + "f"*32] if change == "unknown_query" else [ref]))
    task = dict(id="local", status="succeeded", result_ref="report",
                verification=[dict(result_ref="report", status="passed", checks=checks)])

    def metadata(scope, key):
        assert scope == product.SCOPE and key in bodies  # never fetch the extra citation
        if change == "missing_meta":
            raise NotFound("private missing metadata")
        return SimpleNamespace(
            id=key, task_id="another" if change == "wrong_task" and key == csv_ref else task["id"],
            scope_id="elsewhere" if change == "wrong_scope" else scope,
            size_bytes=10**9 if change == "over_limit" else len(bodies[key]),
            source_refs=([extra if change == "wrong_binding" else csv_ref] if key == ref else ["sql:q_x"]),
            media_type="application/json" if key == ref else "text/csv",
            content_hash="sha256:" + product.digest(b"changed" if change == "changed" else bodies[key]))

    def serve(request):
        key = request.url.path.split("/")[-1]
        meta = metadata(product.SCOPE, key)
        assert meta.task_id == task["id"] and meta.scope_id == product.SCOPE and change != "over_limit"
        if change == "forbidden" and key == csv_ref:
            return httpx.Response(403, text="private denial")
        if change == "unavailable":
            return httpx.Response(404)
        body = bodies[key]
        headers = {"x-artifact-id": key, "x-artifact-offset": "0", "x-artifact-size": str(len(body)),
                   "content-type": meta.media_type, "x-content-hash": "sha256:" + product.digest(body)}
        return httpx.Response(200, headers=headers, content=body[:-1] if change == "truncated" else body)

    system = SimpleNamespace(repos=SimpleNamespace(artifacts=SimpleNamespace(get=AsyncMock(side_effect=metadata))))
    async with httpx.AsyncClient(transport=httpx.MockTransport(serve), base_url="http://product.invalid") as api:
        export = await export_table(api, task, tmp_path) if change == "exported" else None
        archive = await archive_queries(api, system, task, tmp_path, product.digest(report), export)
    path = tmp_path / "analysis-evidence.json"
    if reason:
        assert archive["status"] == "unavailable" and archive["reason"] == reason
        assert not path.exists() and "private" not in str(archive)
        return
    case = Case("dacomp-da", "synthetic", "sum", export_csv=True)
    result = dict(status="delivered", tasks=[task], case=case.id, input_sha256=case.fingerprint()[0],
                  suite="agenticdatabench", report={"ref": "report", "sha256": product.digest(report)},
                  receipt={"export": export, "analysis_evidence": archive})
    (tmp_path / "report.md").write_bytes(report)
    assert "csv" not in json.loads(path.read_bytes())["queries"][0]
    assert submitted_tables(case, result, bodies[csv_ref]) == {"output.csv": bodies[csv_ref]}
    assert read_archive(tmp_path, result, case=case)[0]["csv"].encode() == bodies[csv_ref]
    (tmp_path / "output.csv").write_bytes(b"total\n17\n")
    with pytest.raises(ValueError):
        read_archive(tmp_path, result, case=case)
