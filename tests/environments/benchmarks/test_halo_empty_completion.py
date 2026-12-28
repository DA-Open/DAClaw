"""Synthetic provider receipts. No credential, HTTP call or benchmark file required."""
from types import SimpleNamespace

from openai.types.chat import ChatCompletion
import pytest

from environments.benchmarks.harness_product import interactive_halo as halo, personal_live
from environments.benchmarks.harness_product.interactive_worker import enable_json, native_worker
from environments.benchmarks.harness_product.product import RecordingModel
from harness.runtime.models.base import ModelError
from harness.runtime.models.config import ModelConfig
from harness.runtime.models.openai_chat import OpenAIChatAdapter


FINAL = '{"decision":"final","content":null}'


def reply(content="", *, finish="stop", blocked=False, billed=True):
    message = {"role": "assistant", "content": content, "reasoning_content": "synthetic-private"}
    if blocked:
        message["refusal"] = "declined"
    return ChatCompletion.model_validate({
        "id": "fake", "object": "chat.completion", "model": "fake", "created": 0,
        "choices": [{"index": 0, "finish_reason": finish, "message": message}],
        "usage": {"prompt_tokens": 450, "completion_tokens": 52, "total_tokens": 502} if billed else None})


async def exchange(replies, *, cap=2, enabled=True):
    sent, turns = [], []

    async def create(**kw):
        sent.append(kw)
        item = replies[len(sent)-1]
        if isinstance(item, Exception):
            raise item
        return item

    config = ModelConfig(provider="deepseek", model="fake", max_retries=0)
    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    provider = OpenAIChatAdapter(config, client=client)
    model = RecordingModel(provider, cap, ())
    enable_json(model)
    choose = personal_live.dara_text(model, json_retry=True)
    if enabled:
        choose = halo.halo_decider(choose, model, cap)
    view = {"role": "agent", "messages": [{"role": "user", "content": "Return one JSON decision."}]}
    value = None
    async with native_worker("fake", lambda _: None, turns, []) as send:
        try:
            value = await send("agent", view, choose)
        except RuntimeError:
            assert not turns[0]["verified"]
    assert not getattr(provider, "describe_empty_json", False)
    return value, sent, turns[0], model.calls


@pytest.mark.asyncio
@pytest.mark.parametrize("blank", ["", " \r\n", None])
async def test_halo_empty_stop_needs_new_instruction_and_preserves_both_charges(blank):
    answer, sent, turn, calls = await exchange([reply(blank), reply(FINAL)])
    assert answer == FINAL and len(sent) == len(calls) == turn["adapter_attempts"] == 2
    assert sent[0]["messages"] == sent[1]["messages"][:-1]
    assert sent[1]["messages"][-1]["content"] == halo._EMPTY
    assert all(q["extra_body"]["response_format"] == {"type": "json_object"} for q in sent)
    assert all(q["max_tokens"] == 2048 and "tools" not in q for q in sent)
    assert turn["verified"] and turn["usage"]["total_tokens"] == 1004
    assert calls[0]["halo_empty_json"] and calls[0]["halo_json_repair_requested"]
    assert "candidate_summary_sha256" not in calls[0]
    assert "synthetic-private" not in str((sent, turn, calls))


@pytest.mark.asyncio
@pytest.mark.parametrize("first", [
    reply(blocked=True), reply(finish="content_filter"), reply(billed=False),
    ModelError("network", retryable=True, responded=False),
    ModelError("http", retryable=True, status_code=503, responded=True),
])
async def test_halo_rejects_refusals_and_missing_receipts_without_recovery(first):
    answer, sent, turn, calls = await exchange([first, reply(FINAL)])
    assert answer is None and not turn["verified"] and len(sent) == len(calls) == 1
    assert not calls[0].get("halo_json_repair_requested")


@pytest.mark.asyncio
@pytest.mark.parametrize("cap, enabled, sent_count", [(1, True, 1), (3, True, 2), (2, False, 1)])
async def test_halo_repeated_empty_stop_does_not_escape_worker_limit_or_change_other_tasks(cap, enabled, sent_count):
    answer, sent, turn, calls = await exchange([reply(), reply(), reply(FINAL)], cap=cap, enabled=enabled)
    assert answer is None and not turn["verified"]
    assert turn["adapter_attempts"] == len(sent) == len(calls) == sent_count
    assert turn["usage"]["total_tokens"] == 502 * sent_count
    assert not calls[-1].get("halo_json_repair_requested")
