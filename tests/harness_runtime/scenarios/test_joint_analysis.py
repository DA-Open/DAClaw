"""Exercise preparation, planning, fitting, and verified delivery on one attachment."""

import pytest

from harness.contracts import TaskStatus
from harness.runtime.models import ScriptedModelAdapter, tool_step
from ..unit.test_repositories import repos
from .test_analysis_delivery import draft
from .test_analysis_planning import _plan
from .test_data_analysis_end_to_end import query_refs, tool_texts
from .test_dialogue import clients, response_json, send, setup
from .test_dialogue_attachments import pilot_paths
from .test_w5_da1_analysis import outlet, query_rows
from .test_w6_s4b_memory import result


@pytest.mark.asyncio
async def test_joint_prediction_from_chat_attachment(repos, tmp_path):
    pytest.importorskip("sklearn")
    model = ScriptedModelAdapter()
    system = setup(tmp_path, repos, model, paths=pilot_paths(tmp_path))
    async with system.lifespan(), clients(system) as (api, _, _peer):
        cid = (await response_json(api.get("/conversations/dara")))["id"]
        source = await response_json(api.post(f"/conversations/{cid}/attachments",
            params={"filename": "points.csv"}, headers={"Idempotency-Key": "points"},
            content=b"id,x,y,part\nP,5,,predict\nA,1,3,train\nB,3,7,train\nQ,2,,predict\n"))
        path = (await system.dialogue.store.lookup("attachments", source["id"]))["logical"]
        turn = await response_json(send(api, cid,
            "1. Fit y from x using the training rows.\n2. Report the estimates for P and Q.", "forecast",
            attachment_ids=[source["id"]]))

        def predict(ctx):
            assert "DE check" in tool_texts(ctx)[-1]
            assert "prepared fields" in _plan(ctx)
            return tool_step(("data.query", {
                "sql": "SELECT *, 'April' AS period FROM points ORDER BY id DESC",
                "science": {"method": "linear_regression", "key": "id", "features": ["x"], "target": "y",
                            "split": "part", "keep": ["id", "period"], "output": "estimate"},
            }), text="[goals 1,2]")

        def write(ctx):
            ref, = query_refs(ctx)
            assert "Query-linked [1, 2]" in _plan(ctx)
            assert "Fit on 2 rows" in tool_texts(ctx)[-1]
            rows = query_rows(ctx, ref)
            assert [r[0] for r in rows] == ["Q", "P"]
            assert [float(r[2]) for r in rows] == pytest.approx([5, 11])
            return tool_step(draft("P {{pred_p}}, Q {{pred_q}}.", ref, number_refs=[
                outlet("pred_p", ref, "estimate", 1, "April"), outlet("pred_q", ref, "estimate", 0, "April"),
            ]))

        model._script.extend([tool_step(("data.connect", {"path": path, "name": "points"})),
                              predict, write, lambda ctx: result(ctx, "recompute")])
        done = await system.worker().run_once()
        assert done.task_id == turn["task_id"] and done.status is TaskStatus.SUCCEEDED, done.error
        verdict, = await repos.verifications.list_for_task(done.task_id)
        checks = {c.id: c for c in verdict.checks}
        assert checks["report_numbers"].evidence_refs
        assert checks["report_numbers"].status == "passed"
