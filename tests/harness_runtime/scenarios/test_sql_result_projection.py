import re

import pytest

from harness.contracts import TaskStatus, ToolOutcome, ToolSpec, ToolStatus, canonical_json
from harness.runtime import context_sizes, runner
from harness.runtime.models import ModelConfig, ScriptedModelAdapter, result_step, tool_step
from harness.runtime.models.openai_responses import OpenAIResponsesAdapter

from .test_analysis_output_contracts import analysis_artifact, run_analysis
from .test_data_analysis_end_to_end import query_refs, tool_texts, written_artifact


@pytest.mark.asyncio
async def test_sql_projection_preserves_evidence_and_readback(tmp_path, monkeypatch):
    path = tmp_path / "sensors.csv"
    path.write_text("station_code,reading_count\n" + "".join(
        f"S{i:02},{i * 3}\n" for i in range(24)), encoding="utf-8")
    sql = "SELECT station_code, reading_count FROM sensors ORDER BY station_code"
    requests = []
    sizes = []
    adapter = OpenAIResponsesAdapter(ModelConfig(provider="openai", model="gpt-6.2-sol"), client=object())
    next_step = ScriptedModelAdapter.next_step

    async def capture(self, context, **kwargs):
        request = adapter.build_request(context, **kwargs)
        if requests:
            previous = requests[-1]["input"]
            assert request["input"][:len(previous)] == previous
        requests.append(request)
        sizes.append(context_sizes.measure(context.messages, context.tool_specs).est_tokens)
        return await next_step(self, context, **kwargs)

    monkeypatch.setattr(ScriptedModelAdapter, "next_step", capture)

    def read(ctx):
        _, failure, first, repeated, changed = tool_texts(ctx)
        assert "Binder Error" in failure and "missing_column" in failure
        refs = query_refs(ctx)
        assert len(set(refs)) == len(refs) == 3
        csvs = []
        for ref, text in zip(refs, (first, repeated, changed), strict=True):
            csv_ref = re.search(r"(?m)^csv_ref \(result CSV\): (art_[a-f0-9]{32})$", text)[1]
            csvs.append(csv_ref)
            assert "action: act_" in text and "| station_code | reading_count |" in text
            assert "24 rows; showing 20." in text
            assert text.count(ref) == text.count(csv_ref) == 1
            assert text.count("station_code") == text.count("reading_count") == 1
        assert len(set(csvs)) == 3
        for i in range(20):
            row = f"| S{i:02} | {3 * i} |"
            assert row in first and row in repeated
            assert f"| S{23 - i:02} | {3 * (23 - i)} |" in changed
        return tool_step(("artifacts.read", {"artifact_id": csvs[0]}))

    def write(ctx):
        assert "S23,69" in tool_texts(ctx)[-1]
        return tool_step(analysis_artifact(ctx))

    def submit(ctx):
        return result_step("Attached.", {"analysis": written_artifact(ctx)}, query_refs(ctx)[-1:])

    script = [
        tool_step(("data.connect", {"path": str(path), "name": "sensors"})),
        tool_step(("data.query", {"sql": "SELECT missing_column FROM sensors"})),
        tool_step(("data.query", {"sql": sql})),
        tool_step(("data.query", {"sql": sql}), ("data.query", {"sql": sql + " DESC"})),
        read, write, submit,
    ]
    task, verdict, _ = await run_analysis(tmp_path, path, script, goal="Check readings by station.",
                                          required=["analysis"], model_calls=8)
    assert task.status == TaskStatus.SUCCEEDED and verdict.status == "passed"
    assert task.usage.tool_calls == 7 and len(requests) == task.usage.model_calls == 7
    lengths = [len(canonical_json(request)) for request in requests]
    print("request chars", lengths, sum(lengths), "estimated input tokens", sizes, sum(sizes))


@pytest.mark.parametrize("body", [
    "0 rows; no rows returned. Columns: vendor, total",
    "2 rows; showing 2. Columns: vendor, total\n\n| vendor | to\n[preview truncated; read the csv artifact for the rows]",
    "1 rows; showing 1. Columns: vendor, total\n\n| total | vendor |\n|---|---|\n| 1 | x |",
    "1 rows; showing 1. Columns: a, b\n\n| a, b |\n|---|\n| x |",
])
def test_ambiguous_or_absent_table_keeps_the_column_list(body):
    spec = ToolSpec(name="data.query", description="", read_only=True, side_effects=False)
    summary = "query_ref: art_query\nSQL inputs: readings | vendor,total\nJOIN grain review: check keys\n" + body
    outcome = ToolOutcome(status=ToolStatus.SUCCEEDED, summary=summary, artifact_refs=["art_query", "art_csv"])
    assert summary in runner._tool_text(outcome, spec=spec)


def test_oversize_query_keeps_both_ids_and_receipt():
    spec = ToolSpec(name="data.query", description="", read_only=True, side_effects=False)
    outcome = ToolOutcome(status=ToolStatus.SUCCEEDED, summary="query_ref: art_query\n" + "数" * 9000,
                          artifact_refs=["art_query", "art_csv"], receipt_ref="source", action_id="act_read")
    text = runner._tool_text(outcome, spec=spec)
    assert len(text) <= runner.MAX_TOOL_TEXT
    assert "csv_ref (result CSV): art_csv\nquery_ref: art_query\n" in text
    assert text.endswith("action: act_read\nreceipt: source\n[truncated]")
