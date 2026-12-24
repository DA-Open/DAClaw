"""A database JOIN can mix proved risk, unverified calculations and safe columns."""
import pytest

from harness.runtime.models import ScriptedModelAdapter, tool_step

from ..unit.test_repositories import repos
from ..unit.test_snapshot_grain import _request
from .test_data_analysis_end_to_end import query_refs, tool_texts
from .test_dialogue import clients, response_json, send, setup
from .test_dialogue_attachments import pilot_paths
from .test_w5_da1_analysis import annotated, outlet, query_rows
from .test_w6_s4b_memory import result, write


@pytest.mark.asyncio
@pytest.mark.parametrize("column,value", [("expanded", "70"), ("net", "73"), ("direct", "4")])
async def test_snapshot_warning_follows_the_cited_column(repos, tmp_path, column, value):
    _request(tmp_path)
    model = ScriptedModelAdapter()
    system = setup(tmp_path, repos, model, paths=pilot_paths(tmp_path))
    async with system.lifespan(), clients(system) as (api, _, _):
        pid = (await response_json(api.post("/projects", json={"name": "库存"})))["id"]
        cid = (await response_json(api.post("/conversations", json={"project_id": pid})))["id"]
        for filename in ("stock.pgdump", "audit.sqlite"):
            await response_json(api.post(f"/foreground/projects/{pid}/uploads", params={"filename": filename},
                                         headers={"Idempotency-Key": filename}, content=(tmp_path / filename).read_bytes()))
        sources = (await response_json(api.get(f"/projects/{pid}/sources")))["items"]
        paths = {item["name"]: item["path"] for item in sources}
        sql = ("SELECT 'all' AS period, SUM(s.units) AS expanded, SUM(s.units+1) AS net, SUM(v.k) AS direct "
               "FROM inventory s JOIN l_sample v ON s.sku=v.k")

        def cite(ctx):
            refs = query_refs(ctx)
            assert refs, list(tool_texts(ctx))
            ref = refs[-1]
            review = next(t for t in tool_texts(ctx) if f"query_ref: {ref}" in t)
            assert 'Unchecked SUM outputs: ["net"]' in review
            assert query_rows(ctx, ref) == [["all", "70", "73", "4"]]
            return write("合计 " + annotated(value, outlet(column, ref, column, 0, "all")))

        model._script.extend([
            tool_step(("data.connect", {"name": "inventory", "path": paths["stock.pgdump"]}),
                      ("data.connect", {"name": "l_sample", "path": paths["audit.sqlite"]})),
            tool_step(("data.query", {"sql": sql})), cite, lambda ctx: result(ctx, "recompute"),
        ])
        turn = await response_json(send(api, cid, "核对合计", column, mode="analysis",
                                        source_ids=[row["id"] for row in sources]))
        task = await system.worker().run_once()
        assert task.task_id == turn["task_id"] and task.status == "succeeded", task.error
        messages = await response_json(api.get(f"/conversations/{cid}/messages"))
        reply = next(t for t in messages["items"] if t["id"] == turn["reply_id"])
        assert f"合计 {value}" in reply["text"]
        assert ("口径待核" in reply["text"]) == (column == "expanded")
        assert ("汇总口径未核实" in reply["text"]) == (column == "net")
        assert (await api.get(reply["full_text_url"])).text == reply["text"]
