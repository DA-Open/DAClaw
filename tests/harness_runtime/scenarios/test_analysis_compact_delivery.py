"""A verified result can be written even when a second full replay no longer fits."""
import json

import pytest

from harness.contracts import ErrorCode, Limits, RunLane, TaskStatus, Usage
from harness.runtime import context_sizes
from harness.runtime.models import ModelError, ScriptedModelAdapter, result_step, tool_step
from harness.storage.memory import InMemoryRepositories

from ..fakes import ACTOR
from .test_analysis_delivery import draft
from .test_data_analysis_end_to_end import query_refs, written_artifact
from .test_delivery_feedback import api_client
from .test_w5_da1_analysis import make_system, outlet


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", [
    "full", "receipts", "writer", "mixed", "empty", "grain", "exhausted", "single", "small_model",
])
async def test_delivery_with_little_space_after_correction(tmp_path, mode):
    source = tmp_path / "yields.csv"
    source.write_text("site,units\nA,25\nB,10\nA,2\n", encoding="utf-8")
    limits = Limits(max_model_calls=12, max_tool_calls=10, max_total_tokens=80_000 if mode == "full" else 40_000)
    receipts = []
    submitted = []
    # After five turns, 12k permits a normal write but only a compact submission.
    # At 7.1k the call with every tool schema no longer fits the hard limit.
    bills = [(4100, 220), (4800, 250), (5250, 110), (6410, 190), (6520, 150)]
    if mode not in ("full", "receipts"):
        burn = {"exhausted": 1320, "small_model": 300}.get(mode, 980)
        bills = [(n + burn, m) for n, m in bills]

    def respond(ctx):
        turn = len(model.calls) - 1
        current = context_sizes.measure(ctx.messages, ctx.tool_specs).est_tokens
        if turn == 0:
            step = tool_step(("data.connect", {"path": str(source), "name": "yields"}))
        elif turn < 5:
            sql = (
                "SELECT * FROM yields LIMIT 2",
                "SELECT site, units, repeat('batch', 6) AS tag, repeat('sample', 6) AS memo, "
                "range AS seq FROM yields CROSS JOIN range(7) ORDER BY site, seq",
                "SELECT unknown_total FROM yields",
                "SELECT 'whole' AS period, sum(units) AS total, count(*) AS n FROM yields",
            )[turn - 1]
            if turn == 2 and mode not in ("grain", "full", "receipts"):
                sql = sql.replace("range AS seq FROM yields CROSS JOIN range(7)", "unnest(range(7)) AS seq FROM yields")
            if turn == 4 and mode == "empty":
                sql += " HAVING COUNT(*) = 0"
            step = tool_step(("data.query", {"sql": sql}))
        elif turn == 5:
            names = [s.name for s in ctx.tool_specs]
            if mode in ("writer", "mixed", "single"):
                assert names == ["artifacts.write", "submit_result"]
                assert any(m.get("name") == "data.query" and "| whole | 37 | 3 |" in m["content"]
                           for m in ctx.messages)
            else:
                assert "data.query" in names
            ref = query_refs(ctx)[-1]
            receipts.append(ref)
            refs = [outlet(k, ref, k, 0, "whole") for k in ("total", "n")]
            write = draft("{{total}} units across {{n}} observations.", ref, number_refs=refs)
            step = tool_step(write, ("data.query", {"sql": "SELECT 1"})) if mode == "mixed" else tool_step(write)
        else:
            notes = [m["content"] for m in ctx.messages if m.get("kind") == "analysis_submission_receipts"]
            if mode != "full":
                note, = notes
                ids, refs = note.split("Artifact IDs: ")[1].split(". Current query receipt IDs: ")
                artifacts = json.loads(ids)
                assert all(q in json.loads(refs) for q in receipts)
                assert [s.name for s in ctx.tool_specs] == ["submit_result"]
            else:
                assert not notes
                artifacts = {"analysis": written_artifact(ctx)}
            submitted.append(artifacts["analysis"])
            step = result_step("Attached.", artifacts, receipts)
        size = 500 if mode in ("writer", "mixed", "single", "small_model") else 900
        cost, tokens = bills[turn] if turn < 5 else (current, size if turn == 5 else 190)
        cap = model.max_tokens_seen[-1]
        if cap < tokens:
            raise ModelError("truncated", usage=Usage(input_tokens=cost, output_tokens=cap))
        return step.model_copy(update={"usage": Usage(input_tokens=cost, output_tokens=tokens)})

    model = ScriptedModelAdapter([respond], repeat_last=True, max_output_tokens=512 if mode == "small_model" else 4096)
    repos = InMemoryRepositories()
    system = make_system(tmp_path, repos, model)
    async with system.lifespan(), api_client(system) as api:
        accepted = await api.post("/tasks", headers={"Idempotency-Key": "space-after-correction"}, json={
            "goal": "Summarize units." if mode == "single" else "Sum units; count the observations.",
            "capability_ref": "data_analysis@4",
            "prefer_background": True, "input_refs": [f"file:{source}"], "limits": limits.model_dump(mode="json"),
            "acceptance": {"required_artifacts": ["analysis"], "checks": [
                {"id": "query_evidence"}, {"id": "chart_provenance"}, {"id": "report_numbers"},
                {"id": "required_sections", "sections": ["Question", "Answer", "Evidence"]},
            ]},
        })
        task_id = accepted.raise_for_status().json()["task_id"]
        await system.worker(lanes=[RunLane.BACKGROUND]).run_once()
        task = await system.tasks.get(ACTOR.scope_id, task_id)
        if mode in ("mixed", "empty", "grain", "exhausted"):
            assert task.status == TaskStatus.FAILED and not submitted
            assert task.error.code == (ErrorCode.MODEL_ERROR if mode == "mixed" else ErrorCode.BUDGET_EXHAUSTED)
            assert task.usage.tool_calls == 5
            assert task.usage.model_calls == (6 if mode == "mixed" else 5)
            return
        assert task.status == TaskStatus.SUCCEEDED, task.error
        assert task.usage.model_calls == 7 and not task.usage.exceeded(limits)
        verdict, = await repos.verifications.list_for_task(task_id)
        assert verdict.status == "passed"
        text = (await api.get("/artifacts/" + submitted[0])).raise_for_status().text
        assert "37<!-- da-ref:" in text and "3<!-- da-ref:" in text and receipts[0] in text
