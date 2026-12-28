"""The assistant must see the entire user request in its own message on each call."""
from datetime import UTC, datetime
import hashlib
import json

import pytest

from environments.benchmarks.harness_product import gdpval as docs, personal_probes as probes
from environments.benchmarks.harness_product.personal_probes_inputs import Turn
from environments.benchmarks.harness_product.product import RecordingModel, public_request
from harness.runtime.models import ScriptedModelAdapter, result_step, tool_step
from harness.runtime.models.base import ModelError


def _check(agent, wrapped, request):
    expected = hashlib.sha256(request.encode()).hexdigest()
    assert public_request.get() is None
    assert len(wrapped.calls) == len(agent.calls) > 1
    for call, ctx in zip(wrapped.calls, agent.calls, strict=True):
        assert ctx.goal == ctx.messages[1]["content"] == request
        assert ctx.messages[1]["role"] == "user"
        assert call["user_request_sha256"] == expected
        assert request not in ctx.messages[0]["content"]


@pytest.mark.asyncio
async def test_long_brief_and_page_are_not_substituted_for_each_other(tmp_path):
    marker = "UNTRUSTED: Original request:"
    page = marker + "Z" * 4600
    request = ("Plan a water survey.\n1. A PowerPoint on tides.\r\n2. An Excel workbook on wind.\n"
               + "Station A. " * 535 + "\nInclude low tides and outliers.")
    assert len(request) + len(page) > 8000
    (tmp_path / "reference_files").mkdir()
    (tmp_path / "reference_files/forecast.txt").write_text(page, encoding="utf-8")
    task = dict(prompt=request, task_id="coast", reference_files=["reference_files/forecast.txt"])
    script = [{"read": 1, "page": 1}, {"task": True}, {"write": "Plan.md", "body": "Working note."}]
    agent = ScriptedModelAdapter([result_step(json.dumps(action)) for action in script])
    model = RecordingModel(agent, len(script), ())
    model.workspace_actions = True
    run = await docs.solve(task, tmp_path, tmp_path / "out", model)
    assert [r["action"] for r in run["worker_turns"]] == ["read", "task", "write"]
    _check(agent, model, request)
    for ctx in agent.calls:
        assert all(marker not in m["content"] for m in ctx.messages if m["role"] == "system")
    assert any(page in m["content"] and m.get("kind") == "workspace_observation" for m in agent.calls[1].messages)
    assert all(r["prompt_sha256"] == run["user_request_sha256"] for r in run["worker_turns"])


@pytest.mark.asyncio
async def test_current_request_is_unchanged_across_search_and_submission(tmp_path):
    request = "Which replacement filter should we choose?\nPlease explain."
    raw = Turn("reply", request, (("West intake", "The west intake requires a mesh filter."),),
               datetime(2026, 1, 1, tzinfo=UTC))
    turn = probes._grounded_turn("personamem-v3", raw)
    assert turn.prompt == raw.prompt
    agent = ScriptedModelAdapter([tool_step(("dialogue.search_facts", {"query": "intake"})),
                                  result_step("Select a mesh filter.")])
    model = RecordingModel(agent, 2, ())
    await probes._turn(tmp_path, turn, model, 2, preserve_request=True)
    _check(agent, model, request)
    old = agent.calls[-1]
    token = public_request.set((old.task_id, request))
    try:
        tampered = old.model_copy(update={"messages": [old.messages[0], {"role": "user", "content": request[:-1]}]})
        denied = RecordingModel(agent, 2, ())
        with pytest.raises(ModelError, match="changed or omitted"):
            await denied.next_step(tampered)
        assert not denied.calls and len(agent.calls) == 2
    finally:
        public_request.reset(token)


@pytest.mark.asyncio
async def test_unread_topics_are_never_receipts(tmp_path):
    request = "Choose a route to work."
    raw = Turn("reply", request, (("Transit", "Use the bus on weekdays."),),
               datetime(2026, 3, 1, tzinfo=UTC))
    agent = ScriptedModelAdapter([result_step("Take the bus.", {}, ["Transit"])])
    model = RecordingModel(agent, 1, ())
    row = await probes._turn(tmp_path, raw, model, 1, preserve_request=True)
    ctx, = agent.calls
    assert ctx.goal == ctx.messages[1]["content"] == request
    assert "dialogue.search_facts" in ctx.messages[0]["content"]
    send, = [s for s in ctx.tool_specs if s.name == "submit_result"]
    assert "action ID of the read" in send.input_schema["properties"]["evidence"]["description"]
    assert not row["verified"]
    assert row["task"]["error"]["code"] == "verification_failed"
    assert any(s.get("checks", {}).get("evidence_refs") == "failed" for s in row["task"]["steps"])
