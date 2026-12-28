"""Real worker, synthetic inputs. Never send a model request."""
import json
import re
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from harness.contracts import Limits, Usage
from harness.runtime import context_sizes, messages as msg
from harness.runtime.models import ScriptedModelAdapter, result_step, tool_step
from harness.runtime.models.base import ModelError
from harness.runtime.runner import AgentRunner
from environments.benchmarks.harness_product.demo import tool_text
from environments.benchmarks.harness_product.native_data import QUERY_REF, _dataagent_request, _project
from environments.benchmarks.harness_product.product import RecordingModel, model_for


def test_dataagent_sample_uses_exact_public_text():
    prompt = "  Which groups qualified? Preserve exact group names.\n\nGroup definitions.\r\n"
    assert _dataagent_request(prompt)["question"] == prompt


@pytest.mark.asyncio
@pytest.mark.parametrize("exhausted,managed", [(True, False), (False, False), (True, True)])
async def test_limit_retry_is_charged_and_contains_no_partial_message(tmp_path, exhausted, managed):
    bound = []
    state = {}
    limits = Limits(max_model_calls=5, max_tool_calls=3, max_total_tokens=99_000)
    rejected = Usage(model_calls=1, input_tokens=5500, output_tokens=8192 if exhausted else 17)
    failure = ModelError("PRIVATE-RESPONSE-MUST-NOT-ENTER-CONTEXT", retryable=True, usage=rejected)

    def write(ctx):
        ref, = QUERY_REF.findall(tool_text(ctx))
        state["ref"] = ref
        marker = json.dumps(dict(query_ref=ref, row=0, column="answer", period="all", label="units"))
        return tool_step(("artifacts.write", dict(name="analysis", media_type="text/markdown",
            content=f"## Question\nTotal units?\n## Answer\n8<!-- da-ref: {marker} -->\n## Evidence\n{ref}")))

    def submit(ctx):
        artifact, = re.findall(r"wrote artifact.+? as (art_[a-zA-Z0-9]+)", tool_text(ctx))
        return result_step("Report ready.", {"analysis": artifact}, [state["ref"]])

    script = [lambda _: tool_step(("data.connect", {"path": bound[0]["path"], "name": "sales"})),
              tool_step(("data.query", {"sql": "SELECT 'all' AS period, sum(units) AS answer FROM sales"})),
              failure, write, submit]
    adapter = ScriptedModelAdapter(script, max_output_tokens=8192)
    if managed:
        adapter.config = SimpleNamespace(provider="deepseek")
    model = RecordingModel(adapter, 5, ("PRIVATE-RESPONSE",))
    root = tmp_path / "runtime"
    root.mkdir()
    result = await _project(root.resolve(), model, "Total units?", [("sales.csv", b"units\n3\n5\n")], bound, limits=limits)
    assert result["verified"] and result["answer"] == "8"
    assert result["task"]["usage"]["model_calls"] == 5
    assert result["task"]["usage"]["output_tokens"] == rejected.output_tokens + 4 * 20
    assert result["task"]["usage"]["tool_calls"] == 3
    retry = adapter.calls[3]
    assert ("last response reached its token limit" in retry.model_dump_json()) == exhausted
    assert adapter.calls[2].tool_specs == retry.tool_specs
    assert adapter.calls[2].messages == retry.messages[:len(adapter.calls[2].messages)]
    assert adapter.max_tokens_seen[2:4] == [8192, 8192]


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["connect", "read", "status", "empty"])
async def test_managed_failure_stops_before_a_second_request(monkeypatch, tmp_path, failure):
    attempts = []

    async def simulate(transport, request):
        attempts.append(request.method)
        if failure in ("connect", "read"):
            error = httpx.ConnectError if failure == "connect" else httpx.ReadTimeout
            raise error("PRIVATE-TRANSPORT", request=request)
        if failure == "status":
            return httpx.Response(503, json={"error": {"message": "Unavailable"}}, request=request)
        return httpx.Response(200, json={"id": "test", "model": "deepseek-flash", "choices": []}, request=request)

    monkeypatch.setenv("DARA_EVAL_FORMAL_KEY_ENV", "DEEPSEEK_KEY")
    monkeypatch.setenv("DEEPSEEK_KEY", "offline-only")
    monkeypatch.delenv("OPENAI_BASE_URL", raising=False)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", simulate)
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    async with model_for(None, "deepseek-flash", 5, False, formal_gpt=True, extended_analysis=True) as model:
        result = await _project(runtime.resolve(), model, "Total units?", [("sales.csv", b"units\n3\n")],
                                [], limits=Limits(max_model_calls=5, max_tool_calls=3, max_total_tokens=99_000))
    assert attempts == ["POST"]
    assert not result["verified"] and result["task"]["error"] == {"code": "model_error", "retryable": False}
    call, = model.calls
    assert call["retryable_error"] is False and not call.get("output_limit_reached")
    assert call.get("transport_failure") == {"connect": "ConnectError", "read": "ReadTimeout"}.get(failure)
    assert call["http_status"] == (503 if failure == "status" else None)
    assert "PRIVATE-TRANSPORT" not in json.dumps(call)


@pytest.mark.asyncio
async def test_extended_profile_keeps_the_provider_and_default_separate(monkeypatch):
    monkeypatch.setenv("DARA_EVAL_FORMAL_KEY_ENV", "DEEPSEEK_KEY")
    monkeypatch.setenv("DEEPSEEK_KEY", "offline-only")
    monkeypatch.delenv("OPENAI_BASE_URL", raising=False)
    for extended, cap in ((False, 4096), (True, 8192), (False, 4096)):
        async with model_for(None, "deepseek-flash", 20, False, formal_gpt=True, extended_analysis=extended) as model:
            assert model.max_output_tokens == cap and model.adapter.config.max_retries == 0
            assert model.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("slack,history,allow", [(5000, False, True), (1200, False, False), (5000, True, False)])
async def test_body_repair_reserves_new_receipts_without_discarding_evidence(slack, history, allow):
    ref, artifact = "art_" + "a" * 32, "art_" + "b" * 32
    messages = [msg.user("Analyse the data."),
                msg.tool_result("q", "data.query", f"query_ref: {ref}\n" + "row " * 12_000),
                msg.tool_result("w", "artifacts.write", f"done\nwrote artifact 'analysis' as {artifact} (700 bytes)")]
    if history:
        messages.append(msg.tool_result("m", "memory.read", "archive"))
    submission = msg.CURRENT_ANALYSIS_SUBMIT_RESULT_SPEC
    submit, work = context_sizes.analysis_costs(messages, [], submission, 256)
    assert work + slack < work + submit
    task = SimpleNamespace(id="t", capability_ref="data_analysis@5", deadline=None, usage=Usage(),
                           limits=Limits(max_total_tokens=work + slack, max_model_calls=2, max_tool_calls=1),
                           acceptance=SimpleNamespace(required_artifacts=["analysis"]))
    runner = SimpleNamespace(_repos=SimpleNamespace(tasks=SimpleNamespace(get=AsyncMock(return_value=task))),
                             _clock=lambda: None, _checkpoint=AsyncMock(),
                             _reminders=SimpleNamespace(is_wrap_up=lambda _: False))
    run = SimpleNamespace(messages=list(messages), lease=SimpleNamespace(scope_id="u", task_id="t"),
                          context=SimpleNamespace(checkpoint=None), tools=[], model=SimpleNamespace(),
                          steps=5, analysis_rejected=None, focus_report=False, saved_sources=None)
    candidate = SimpleNamespace(artifact_refs={"analysis": artifact})
    failures = [SimpleNamespace(id="report_numbers", detail="Answer: ambiguous_cell")]
    accepted = await AgentRunner._retry_analysis_submission(runner, task, run, candidate, submission, failures)
    assert accepted is allow
    assert run.messages[:len(messages)] == messages
    assert runner._checkpoint.await_count == int(allow)
    if allow:
        assert run.repair_analysis and run.messages[-1]["kind"] == "analysis_preflight"
        assert not await AgentRunner._retry_analysis_submission(runner, task, run, candidate, submission, failures)
