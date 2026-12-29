"""The upstream denominator covers the submitted intersection, never the whole target by default."""
import pytest
from types import SimpleNamespace
from unittest.mock import AsyncMock

from environments.benchmarks.harness_product import official_datascibench, official_spider2
from environments.benchmarks.harness_product.official_spider2 import coverage


@pytest.mark.asyncio
async def test_output_format_keeps_the_public_message_and_original_context():
    from environments.benchmarks.harness_product.data_probes import _OutputFormat

    public = "  List shops.\n\nCREATE TABLE shops (name TEXT);\n"
    messages = [dict(role="system", content="Dara"), dict(role="user", content=public)]
    context = SimpleNamespace(messages=messages, model_copy=lambda *, update: SimpleNamespace(**update))
    wrapped = _OutputFormat(SimpleNamespace(build=AsyncMock(return_value=context)), "Return SQL.")
    updated = await wrapped.build(None, None, None)
    assert updated.messages == [dict(role="system", content="Dara\n\nReturn SQL."),
                                dict(role="user", content=public)]
    assert messages[0]["content"] == "Dara"
    messages.pop(0)
    with pytest.raises(ValueError, match="system context"):
        await wrapped.build(None, None, None)


@pytest.mark.asyncio
@pytest.mark.parametrize("request_text,format_text", [
    ("List the sites.\n\nCREATE TABLE samples (id INTEGER);\n", official_spider2.OUTPUT_FORMAT),
    ("Write a self-contained parser.", official_datascibench.OUTPUT_FORMAT),
    ("Explain this sample.", "Explain the code block in plain English."),
    ("  Write one function.\r\nDo not alter the input.\n", "Return Python."),
])
async def test_worker_receives_exact_public_request_without_local_policy(tmp_path, request_text, format_text):
    from hashlib import sha256

    from environments.benchmarks.harness_product.data_probes import _ask
    from environments.benchmarks.harness_product.product import RecordingModel, public_request
    from harness.contracts import Limits
    from harness.runtime.models import ScriptedModelAdapter, result_step

    adapter = ScriptedModelAdapter([result_step("Independent fixture.")])
    model = RecordingModel(adapter, 1, ())
    limits = Limits(max_model_calls=1, max_total_tokens=100_000, max_tool_calls=1, timeout_sec=180)
    root = tmp_path / "runtime"
    root.mkdir()
    report = await _ask(root, model, request_text, limits, output_format=format_text)
    assert report["verified"] and public_request.get() is None
    context, = adapter.calls
    assert context.messages[1]["role"] == "user"
    assert context.messages[1]["content"] == request_text == context.goal
    reminder, = [m for m in context.messages if m.get("kind") == "budget_reminder"]
    assert reminder["role"] == "system" and "Remaining:" in reminder["content"]
    assert all(m["role"] == "user" for m in context.messages
               if m.get("kind") in ("dialogue_context", "dara_context_data"))
    assert sum(m["content"].count(format_text) for m in context.messages if m["role"] == "system") == 1
    assert all(format_text not in m["content"] for m in context.messages if m["role"] == "user")
    if format_text == official_datascibench.OUTPUT_FORMAT:
        assert "No prose outside the fence" in context.messages[0]["content"]
    else:
        assert context.messages[0]["content"].endswith("\n\n" + format_text)
    assert report["answer"] == "Independent fixture."
    assert report["model_calls"][0]["user_request_sha256"] == sha256(request_text.encode()).hexdigest()


def test_native_score_and_missing_ids_are_independent():
    log = ("{'local168': 1, 'local028': 0}\n"
           "Final score: 0.5, Correct examples: 1, Total examples: 2\n"
           "Real score: 0.001828, Correct examples: 1, Total examples: 547\n")
    report = coverage(log, ["local028", "local168"])
    assert report["native_denominator"] == 2
    assert report["expected_denominator"] == 3
    assert report["missing"] == ["local029"]
    assert report["correct"] == 1


@pytest.mark.parametrize("submitted,total", [(["local028", "local168"], 1), (["local028"], 2), (["local168"], 1)])
def test_native_grader_cannot_silently_drop_or_add_submissions(submitted, total):
    log = f"{{'local028': 1}}\nFinal score: 1.0, Correct examples: 1, Total examples: {total}\n"
    with pytest.raises(ValueError):
        coverage(log, submitted)
