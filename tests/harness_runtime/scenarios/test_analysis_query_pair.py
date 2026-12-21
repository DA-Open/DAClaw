"""The historical planner and parallel reads must work through the normal Worker."""
import pytest

from harness.runtime.models import ScriptedModelAdapter, tool_step
from harness.tools.connectors import data

from ..unit.test_repositories import repos
from ..unit.test_snapshot_grain import _request
from .test_data_analysis_end_to_end import query_refs, tool_texts
from .test_dialogue import clients, response_json, send, setup
from .test_dialogue_attachments import pilot_paths
from .test_w5_da1_analysis import annotated, outlet, query_rows
from .test_w6_s4b_memory import result, write


@pytest.mark.asyncio
async def test_analysis_pair_with_independent_receipts(repos, tmp_path, monkeypatch):
    _request(tmp_path)
    model = ScriptedModelAdapter()
    system = setup(tmp_path, repos, model, paths=pilot_paths(tmp_path))
    batches = []
    original = data._sql_process

    async def record(request, authority=None):
        if request.get("parallel"):
            batches.append(request["statements"])
        return await original(request, authority)

    monkeypatch.setattr(data, "_sql_process", record)
    async with system.lifespan(), clients(system) as (api, _, _):
        pid = (await response_json(api.post("/projects", json={"name": "审核"})))["id"]
        cid = (await response_json(api.post("/conversations", json={"project_id": pid})))["id"]
        await response_json(api.post("/foreground/projects/" + pid + "/uploads", params={"filename": "audit.sqlite"},
                                     headers={"Idempotency-Key": "audit"}, content=(tmp_path / "audit.sqlite").read_bytes()))
        source, = (await response_json(api.get(f"/projects/{pid}/sources")))["items"]
        first = "SELECT 'all' AS period, COUNT(*) AS visits FROM audit"
        second = "SELECT 'all' AS period, SUM(k) AS total FROM audit WHERE dara_label_key(result)='ok'"

        def plan(ctx):
            assert "data.workflow_plan" in {spec.name for spec in ctx.tool_specs}
            return tool_step(("data.workflow_plan", {"goal": "审核分布和报告", "tables": ["audit"]}))

        def queries(ctx):
            assert any("planned_layers" in t and "profile" in t for t in tool_texts(ctx)), tool_texts(ctx)
            return tool_step(("data.query", {"sql": first}), ("data.query", {"sql": second}))

        def cite(ctx):
            assert len(batches) == 1 and set(batches[0]) == {first, second}
            left, right = query_refs(ctx)
            assert left != right
            assert query_rows(ctx, left) == [["all", "4"]]
            assert query_rows(ctx, right) == [["all", "3"]]
            return write("合计 " + annotated("3", outlet("total", right, "total", 0, "all")))

        model._script.extend([
            tool_step(("data.connect", {"name": "audit", "path": source["path"]})),
            plan, queries, cite, lambda ctx: result(ctx, "recompute"),
        ])
        turn = await response_json(send(api, cid, "核对合计", "pair", mode="analysis", source_ids=[source["id"]]))
        task = await system.worker().run_once()
        assert task.task_id == turn["task_id"] and task.status == "succeeded", task.error
        messages = await response_json(api.get(f"/conversations/{cid}/messages"))
        reply = next(t for t in messages["items"] if t["id"] == turn["reply_id"])
        assert "合计 3" in reply["text"]
