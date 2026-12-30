"""Exercise CSV receipt selection with an isolated Worker and synthetic query results."""
import csv
import json
import re

import pytest

from harness.contracts import Limits, Usage
from harness.runtime.models import ScriptedModelAdapter, result_step, tool_step
from environments.benchmarks.harness_product.data_delivery import verified_query_ref
from environments.benchmarks.harness_product.demo import tool_text
from environments.benchmarks.harness_product.native_data import QUERY_REF, _project
from environments.benchmarks.harness_product.product import RecordingModel


def _compact_receipts(ctx):
    note, = [m["content"] for m in ctx.messages if m.get("kind") == "analysis_submission_receipts"]
    return note, json.loads(note.split("Complete queries: ", 1)[1])


@pytest.mark.asyncio
@pytest.mark.parametrize("compact, correction", [
    (True, "select"), (True, "multiple"), (True, "opposite_order"),
    (True, "repeat"), (False, "diagnostic"), (False, "preview"),
    (True, "wrong_columns"), (True, "wrong_columns_twice"),
])
async def test_csv_receipt_repair_is_submit_only(tmp_path, compact, correction):
    limits = Limits(max_model_calls=20, max_tool_calls=24, max_total_tokens=240_000, timeout_sec=600)
    bound, refs, analysis = [], [], []
    goal = ('Export both records in ascending item order with full_csv=true.\n'
            'CSV output schema: {"columns":["item","score"],"nonempty":["score"]}')
    correct_selection = correction in ("select", "multiple", "opposite_order", "wrong_columns")

    def query(i):
        # Surround the complete result with successful diagnostics. The last query is not the answer.
        if i == 3:
            args = {"sql": "SELECT item, score FROM records ORDER BY item ASC", "full_csv": True}
        elif i == 5:
            args = {"sql": "SELECT item, score FROM records LIMIT 1"}  # Matching preview only.
        elif i == 7 and correction == "multiple":
            # Also complete for its SQL and schema, but excludes one of the requested records.
            args = {"sql": "SELECT item, score FROM records WHERE score > 8", "full_csv": True}
        elif i == 7 and correction == "opposite_order":
            args = {"sql": "SELECT item, score FROM records ORDER BY item DESC", "full_csv": True}
        else:
            args = {"sql": f"SELECT count(*) AS count_{i} FROM records WHERE score > {i}"}
        return tool_step(("data.query", args), text="earlier work " * 500 if compact else "")

    def write(ctx):
        refs.extend(QUERY_REF.findall(tool_text(ctx)))
        assert len(set(refs)) == len(refs) == 9
        text = f"## Question\nSorted records?\n## Answer\nThe rows are in the CSV.\n## Evidence\n{refs[3]}"
        step = tool_step(("artifacts.write", {"name": "analysis", "content": text}))
        if compact:
            # Replay the observed balance before the agriculture submission without using its data.
            usage = Usage(model_calls=1, input_tokens=ctx.remaining_budget.total_tokens - 11_466 - 20,
                          output_tokens=20)
            step = step.model_copy(update={"usage": usage})
        return step

    def submit(ctx):
        content = "\n".join(m.get("content", "") for m in ctx.messages)
        ref, = set(re.findall(r"""['"]analysis['"](?: as |:\s*")(art_[a-f0-9]{32})""", content))
        analysis.append(ref)
        selected = refs
        if correction.startswith("wrong_columns"):
            assert refs[-1] in QUERY_REF.findall(tool_text(ctx))
            selected = [refs[-1]]
        step = result_step("Table ready.", {"analysis": ref}, selected)
        if compact:
            usage = Usage(model_calls=1, input_tokens=3345, output_tokens=835)
            step = step.model_copy(update={"usage": usage})
        return step

    def repair(ctx):
        if correct_selection:
            # Select from what survived compression, without using the scripted query's position.
            _, candidates = _compact_receipts(ctx)
            chosen = [ref for ref, info in candidates.items() if info["full_csv"] and info["rows"] == 2]
            if len(chosen) > 1:
                chosen = [ref for ref in chosen if "ORDER BY ITEM ASC" in candidates[ref]["sql_excerpt"].upper()]
        else:
            chosen = {"repeat": refs, "diagnostic": [refs[-1]], "preview": [refs[5]],
                      "wrong_columns_twice": [refs[-1]]}[correction]
        return result_step("Table ready.", {"analysis": analysis[0]}, chosen)

    script = [lambda _: tool_step(("data.connect", {"path": bound[0]["path"], "name": "records"})),
              *(query(i) for i in range(9)), write, submit, repair]
    adapter = ScriptedModelAdapter(script, max_output_tokens=8192)
    model = RecordingModel(adapter, limits.max_model_calls, ("PRIVATE_LABEL",))
    model.reserve_long_drafts()
    root = tmp_path / "runtime"
    root.mkdir()
    result = await _project(root.resolve(), model, goal, [("records.csv", b"item,score\nB,9\nA,8\n")],
                            bound, limits=limits, query_columns=("item", "score"))
    task = result["task"]
    assert task["usage"]["model_calls"] == len(script), task["verification"]
    assert task["usage"]["total_tokens"] <= limits.max_total_tokens
    assert model.calls[-1]["tools"] == ["submit_result"]
    assert [s["tool"] for s in result["tool_results"]] == ["data.connect", *(["data.query"] * 9), "artifacts.write"]
    assert all(s["status"] == "succeeded" for s in result["tool_results"])
    if compact:
        assert adapter.calls[-2].remaining_budget.total_tokens == 11_466
        assert adapter.calls[-1].remaining_budget.total_tokens == 7_286
        for ctx in adapter.calls[-2:]:
            assert refs[3] not in QUERY_REF.findall(tool_text(ctx))
            note, candidates = _compact_receipts(ctx)
            assert all(term in note for term in ("exactly one", "item", "score", analysis[0]))
            if correction in ("multiple", "opposite_order"):
                assert set(candidates) == {refs[3], refs[7]}
                assert candidates[refs[7]]["full_csv"] is True
                assert candidates[refs[7]]["rows"] == (1 if correction == "multiple" else 2)
                if correction == "opposite_order":
                    assert "ORDER BY ITEM ASC" in candidates[refs[3]]["sql_excerpt"].upper()
                    assert "ORDER BY ITEM DESC" in candidates[refs[7]]["sql_excerpt"].upper()
            else:
                assert set(candidates) == {refs[3]}
            assert candidates[refs[3]]["full_csv"] is True and candidates[refs[3]]["rows"] == 2
    if correct_selection:
        assert result["verified"] and verified_query_ref(task) == refs[3]
        selected = result["query_component"]
        assert selected["cited_in_verified_reply"]
        assert list(csv.reader(selected["csv"].splitlines())) == [["item", "score"], ["A", "8"], ["B", "9"]]
    else:
        assert not result["verified"] and not result["answer"]
        assert task["error"]["code"] == "verification_failed"
        failure, = [c for c in task["verification"][-1]["checks"] if c["status"] == "failed"]
        assert failure["reason"] == {"repeat": "csv_query_count", "diagnostic": "csv_columns",
                                     "wrong_columns_twice": "csv_columns",
                                     "preview": "csv_full_required"}[correction]
