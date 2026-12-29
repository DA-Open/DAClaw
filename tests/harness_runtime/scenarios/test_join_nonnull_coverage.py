from hashlib import sha256

import pytest

from harness.runtime.models import ScriptedModelAdapter, tool_step
from harness.storage.memory import InMemoryRepositories
from harness.tools.connectors import data_sql

from .test_data_analysis_end_to_end import query_refs, tool_texts
from .test_dialogue import clients, response_json, send, setup
from .test_w5_da1_analysis import annotated, outlet, query_rows
from .test_w6_s4b_memory import result, write


TABLES = {
    "batches": b"batch,grams\nR,7\nS,15\nT,18\n,4\nU,\n",
    "inspections": b"batch,score,kind\nR,5,lab\nR,9,lab\nS,,lab\nT,2,lab\nT,,lab\nU,3,lab\n,8,lab\n",
}
SELECT = "SELECT '2031-05' AS period, SUM(b.grams) AS load_g, SUM(i.score) AS points "
JOIN = "FROM batches b LEFT JOIN inspections i ON b.batch=i.batch "
FILTER = "WHERE i.kind='lab' AND i.score IS NOT NULL"


@pytest.mark.asyncio
async def test_worker_reports_only_the_measure_repeated_after_null_filter(tmp_path):
    def answer(ctx):
        assert query_refs(ctx), tool_texts(ctx)
        ref, = query_refs(ctx)
        (period, weight, points), = query_rows(ctx, ref)
        assert (weight, points) == ("32", "19")
        return write("检测得分合计 " + annotated(points, outlet("points", ref, "points", 0, period)))

    model = ScriptedModelAdapter()
    system = setup(tmp_path, InMemoryRepositories(), model)
    async with system.lifespan(), clients(system) as (api, _, _):
        project = (await response_json(api.post("/projects", json={"name": "合成质检"})))["id"]
        cid = (await response_json(api.post("/conversations", json={"project_id": project})))["id"]
        sources = []
        for name, content in TABLES.items():
            path = tmp_path / f"{name}.csv"
            path.write_bytes(content)
            version = await response_json(api.put("/datasets/versions", params={"source_path": str(path)},
                                                  headers={"Idempotency-Key": name}, content=content))
            source = await response_json(api.post(f"/projects/{project}/sources", json={"path": str(path)}))
            sources.append(source["id"])
            model._script.append(tool_step(("data.connect", {"path": version["version_path"], "name": name})))
        model._script.extend([tool_step(("data.query", {"sql": SELECT + JOIN + FILTER})),
                              answer, lambda ctx: result(ctx, "recompute")])
        task = await response_json(send(api, cid, "仅汇报已匹配批次的有效实验室检测得分总和。", "sum",
                                        mode="analysis", source_ids=sources))
        finished = await system.worker().run_once()
        assert finished.task_id == task["task_id"] and finished.status == "succeeded", finished.error
        proof, = await system.repos.verifications.list_for_task(finished.task_id)
        assert proof.status == "passed"
        seen = next(ctx for ctx in model.calls if query_refs(ctx))
        text = tool_texts(seen)[-1]
        print(text)
        assert 'batches."grams" repeats from inspections on 1 matched key(s)' in text
        assert "up to 2 matches per key" in text
        assert "2 non-null rows excluded by join, 1 extra non-null terms" in text
        assert 'inspections."score" repeats' not in text
        assert not any(c.id == "join_grain_review" for c in proof.checks)
        artifact = await response_json(api.get("/artifacts/" + query_refs(seen)[0]))
        assert artifact["join_grain"]["findings"][0]["output_columns"] == ["load_g"]
        assert artifact["data_quality"]["columns"] == []


def test_outer_nulls_and_unsupported_shapes(tmp_path):
    sources, digests = [], {}
    for name, content in TABLES.items():
        path = tmp_path / f"{name}.csv"
        path.write_bytes(content)
        sources.append({"path": str(path), "kind": "csv", "primary": name})
        digests[str(path)] = sha256(content).hexdigest()
    base = SELECT + JOIN
    statements = [
        base + FILTER,
        base + "WHERE b.grams IS NOT NULL",
        base + "WHERE i.score IS NOT NULL AND b.batch='T'",
        SELECT + "FROM inspections i RIGHT JOIN batches b ON i.batch=b.batch " + FILTER,
        SELECT + "FROM batches b JOIN inspections i USING(batch) " + FILTER,
        base + "AND b.grams=i.score " + FILTER,
        base + "WHERE i.score IS NULL",
        base + "WHERE coalesce(i.score, 0) IS NOT NULL",
        base + "WHERE i.score IS NOT NULL OR b.grams IS NOT NULL",
        base + "WHERE " + " AND ".join(["i.score IS NOT NULL"] * 7),
        base + "AND b.grams>i.score " + FILTER,
        "WITH valid AS (SELECT * FROM inspections WHERE score IS NOT NULL) " +
        SELECT + JOIN.replace("inspections", "valid"),
        base.replace("SUM(b.grams)", "SUM(DISTINCT b.grams)").replace("SUM(i.score)", "AVG(i.score)") + FILTER,
    ]
    request = dict(sources=sources, digests=digests, statements=statements, rows=10, preview=10)
    rows = data_sql.execute(request | {"quality_review": True})
    assert [r["csv"] for r in rows] == [r["csv"] for r in data_sql.execute(request | {"digests": {}})]
    right_filter, left_filter, clean, mirrored, inner, pair, *unsupported = rows
    metric, points = right_filter["join_coverage"]["sum_inputs"]
    assert (metric["kept_rows"], metric["null_rows"], metric["dropped_nonnull"], metric["extra_terms"]) == (3, 1, 2, 1)
    assert (points["kept_rows"], points["dropped_nonnull"], points["extra_terms"]) == (4, 1, 0)
    assert left_filter["join_coverage"]["sum_inputs"][0]["kept_rows"] == 4
    assert left_filter["join_coverage"]["sides"][0]["null_key_rows"] == 1
    assert clean["rows"] == [("2031-05", 18, 2)]
    assert clean["join_grain"]["status"] == "no_repeat_observed"
    for equivalent in (mirrored, inner):
        assert equivalent["rows"] == right_filter["rows"]
        assert equivalent["join_grain"] == right_filter["join_grain"]
        assert metric in equivalent["join_coverage"]["sum_inputs"]
    # A second equality is now checked at the composite grain. All rows
    # are excluded here (no score equals the batch weight).
    assert pair["join_grain"] == {"status": "no_repeat_observed"}
    assert pair["join_coverage"]["sum_inputs"][0]["kept_rows"] == 0
    assert all(r["join_grain"]["status"] == "unknown" for r in unsupported)
    assert all("join_coverage" not in r for r in unsupported[:-1])
