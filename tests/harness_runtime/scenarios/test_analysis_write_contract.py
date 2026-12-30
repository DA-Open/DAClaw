"""Analysis writes have a literal result name. Other writes retain their original contract."""
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from harness.runtime.models import result_step, tool_step
from harness.runtime.runner import _analysis_receipt_ids
from harness.tools.connectors.files import ARTIFACTS_WRITE
from harness.tools.connectors.reports import AnalysisWriteConnector

from .test_analysis_delivery import draft
from .test_analysis_output_contracts import run_analysis
from .test_data_analysis_end_to_end import query_refs, tool_texts, written_artifact
from .test_w5_da1_analysis import outlet


@pytest.mark.asyncio
async def test_worker_can_fix_the_name_on_the_last_write_turn(tmp_path):
    path = tmp_path / "orders.csv"
    path.write_text("period,ordered,returned\ncurrent,12,3\n", encoding="utf8")

    def write(ctx, repair=False):
        spec = next(s for s in ctx.tool_specs if s.name == "artifacts.write")
        fields = spec.input_schema["properties"]
        assert '"analysis"' in fields["name"]["description"]
        assert "text/markdown" in fields["media_type"]["description"]
        assert "submit_result.artifacts.analysis" in spec.description
        a, b = query_refs(ctx)
        refs = [outlet(col, ref, col, 0, "current")
                for col, ref in (("ordered", a), ("returned", a), ("kept", b))]
        tool, args = draft("1. Ordered {{ordered}}.\n2. Returned {{returned}}.\n3. Kept {{kept}}.",
                           a + "\n" + b, number_refs=refs)
        if repair:
            error = tool_texts(ctx)[-1]
            assert "[analysis_write_name]" in error and 'name="analysis"' in error
            assert "number_refs" in error and "submit_result.artifacts.analysis" in error
            assert "wrote artifact" not in error and "Ordered" not in error
        else:
            args["name"] = "analysis.md"
        return tool_step((tool, args))

    def submit(ctx):
        artifacts, evidence = _analysis_receipt_ids(ctx.messages)
        assert artifacts == {"analysis": written_artifact(ctx)}
        assert evidence == query_refs(ctx)
        return result_step("Ready.", artifacts, evidence)

    steps = [tool_step(("data.connect", {"name": "orders", "path": str(path)})),
             tool_step(("data.query", {"sql": "SELECT * FROM orders"})),
             tool_step(("data.query", {"sql": "SELECT period, ordered-returned AS kept FROM orders"})),
             write, lambda ctx: write(ctx, True), submit]
    goal = "1. How many ordered?\n2. How many returned?\n3. How many kept?"
    task, verdict, _ = await run_analysis(tmp_path, path, steps, goal=goal, required=["analysis"],
                                           model_calls=6, total_tokens=96_000)
    assert task.status == "succeeded" and verdict.status == "passed", task.error
    assert task.usage.model_calls == 6 and task.usage.tool_calls == 5


@pytest.mark.asyncio
async def test_write_errors_report_all_bad_fields_without_saving_or_leaking(monkeypatch):
    task = SimpleNamespace(capability_ref="data_analysis@5")
    repos = SimpleNamespace(tasks=SimpleNamespace(get=AsyncMock(return_value=task)))
    store = SimpleNamespace(put=AsyncMock())
    connector = AnalysisWriteConnector(store, repos, None)
    monkeypatch.setattr("harness.tools.connectors.reports.MAX_WRITE_BYTES", 10)
    args = {"name": "private.md", "media_type": "private/type", "content": "中文草稿",
            "number_refs": [outlet("x", "ref", "units", 0, "current")]}
    call = SimpleNamespace(scope_id="s", task_id="t", args=args)
    result = await connector.execute(call)
    assert result.status == "failed" and not result.artifact_refs
    error = result.error.message
    assert all(f"[analysis_write_{field}]" in error for field in ("name", "media_type", "size"))
    assert "text/markdown" in error and "10 UTF-8 bytes" in error
    assert "private" not in error and "中文" not in error
    task.capability_ref = "data_analysis@2"
    assert "[analysis_write_mode]" in (await connector.execute(call)).error.message
    store.put.assert_not_awaited()


@pytest.mark.asyncio
async def test_only_versioned_filename_drafts_get_a_separate_hint():
    assert "number_refs" not in ARTIFACTS_WRITE.input_schema["properties"]
    assert "description" not in ARTIFACTS_WRITE.input_schema["properties"]["name"]
    task = SimpleNamespace()
    repos = SimpleNamespace(tasks=SimpleNamespace(get=AsyncMock(return_value=task)))
    ref = SimpleNamespace(id="art_" + "f" * 32, size_bytes=4)
    store = SimpleNamespace(put=AsyncMock(return_value=ref))
    connector = AnalysisWriteConnector(store, repos, None)
    for mode, name, hint in [("data_analysis@5", "analysis.md", True), ("data_analysis@4", "draft", False),
                             ("data_analysis@2", "analysis.md", False), ("data_analysis@4", "analysis", False)]:
        task.capability_ref = mode
        call = SimpleNamespace(scope_id="s", task_id="t", action_id="w", args={"name": name, "content": "text"})
        result = await connector.execute(call)
        assert store.put.await_args.args[0].name == name
        old = f"wrote artifact '{name}' as {ref.id} (4 bytes)"
        assert result.summary.splitlines()[0] == old and result.receipt_ref == ref.id
        if hint:
            assert 'name="analysis"' in result.summary.splitlines()[1]
        else:
            assert result.summary == old
        messages = [{"role": "tool", "name": "artifacts.write", "content": "status: succeeded\n" + result.summary}]
        assert _analysis_receipt_ids(messages)[0] == ({"analysis": ref.id} if name == "analysis" else {})
