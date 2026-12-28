"""A candidate key needs a stated unit and a query that checks all contributions."""

import pytest

from harness.runtime.models import ScriptedModelAdapter, tool_step
from harness.storage.memory import InMemoryRepositories

from .test_data_analysis_end_to_end import query_refs, tool_texts
from .test_dialogue import clients, response_json, send, setup
from .test_w5_da1_analysis import annotated, outlet, query_rows
from .test_w6_s4b_memory import result, write


@pytest.mark.asyncio
async def test_worker_keeps_legitimate_equal_amounts_and_reports_the_rechecked_total(tmp_path):
    model = ScriptedModelAdapter()
    system = setup(tmp_path, InMemoryRepositories(), model)
    async with system.lifespan(), clients(system) as (api, _, _):
        pid = (await response_json(api.post("/projects", json={"name": "合成理赔"})))["id"]
        cid = (await response_json(api.post("/conversations", json={"project_id": pid})))["id"]
        content = b"claim_id,cost\nQ1,17\nQ1,17\nQ2,17\nQ3,20\n"
        path = tmp_path / "claims.csv"
        path.write_bytes(content)
        version = await response_json(api.put("/datasets/versions", params={"source_path": str(path)},
                                              headers={"Idempotency-Key": "claims"}, content=content))
        source = await response_json(api.post(f"/projects/{pid}/sources", json={"path": str(path)}))
        raw = "SELECT 'all' AS period, SUM(cost) AS raw, SUM(DISTINCT cost) AS prices FROM claims"

        def recheck(ctx):
            ref, = query_refs(ctx)
            assert query_rows(ctx, ref) == [["all", "71", "37"]]
            seen = "\n".join(tool_texts(ctx))
            assert "candidate key repeats" in seen and "duplicate contributing rows=1" in seen
            assert "values shared across keys=1" in seen and "GROUP BY" in seen
            return tool_step(("data.query", {"sql": """
                WITH checked AS (
                    SELECT claim_id, CASE WHEN claim_id IS NOT NULL AND trim(claim_id)<>''
                        AND count(cost)=count(*) AND min(cost)=max(cost) THEN min(cost) END AS cost
                    FROM claims GROUP BY claim_id
                )
                SELECT 'all' AS period, sum(cost) AS total FROM checked HAVING count(*)=count(cost)
            """}))

        def answer(ctx):
            ref = query_refs(ctx)[-1]
            assert query_rows(ctx, ref) == [["all", "54"]]
            return write("按理赔编号核对，赔付合计 " + annotated("54", outlet("total", ref, "total", 0, "all")))

        model._script.extend([
            tool_step(("data.connect", {"name": "claims", "path": version["version_path"]})),
            tool_step(("data.query", {"sql": raw})), recheck, answer, lambda ctx: result(ctx, "recompute"),
        ])
        turn = await response_json(send(api, cid, "按 claim_id 每笔理赔只计一次。若同编号金额冲突，暂停汇总。",
                                        "claims", mode="analysis", source_ids=[source["id"]]))
        finished = await system.worker().run_once()
        assert finished.task_id == turn["task_id"] and finished.status == "succeeded", finished.error
        proof, = await system.repos.verifications.list_for_task(finished.task_id)
        assert proof.status == "passed"
        initial, corrected = query_refs(model.calls[-1])
        artifacts = [await response_json(api.get(f"/artifacts/{ref}")) for ref in (initial, corrected)]
        assert artifacts[0]["source_versions"] == artifacts[1]["source_versions"]
        reviews = artifacts[0]["data_quality"]["identity"]
        assert {m["output_columns"][0] for m in reviews if m["status"] == "ambiguous"} == {"raw", "prices"}
        assert "identity" not in artifacts[1]["data_quality"]
        messages = await response_json(api.get(f"/conversations/{cid}/messages"))
        reply = next(item for item in messages["items"] if item["id"] == turn["reply_id"])
        assert "赔付合计 54" in reply["text"]
