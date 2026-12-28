"""HALO output reservation and interruption tests, using the production Worker and a fake provider."""
from types import SimpleNamespace

from openai.types.chat import ChatCompletion
import pytest

from environments.benchmarks.harness_product import interactive_halo as halo, personal_live
from environments.benchmarks.harness_product.interactive_worker import enable_json, native_worker
from environments.benchmarks.harness_product.product import RecordingModel
from harness.runtime.models.config import ModelConfig
from harness.runtime.models.openai_chat import OpenAIChatAdapter


FINAL = '{"decision":"final","content":null}'


def reply(content="", *, finish="length", n=2048, refused=False):
    message = dict(role="assistant", content=content, reasoning_content="private-test")
    if refused:
        message["refusal"] = "declined"
    return ChatCompletion.model_validate(dict(
        id="fixture", object="chat.completion", model="fake", created=0,
        choices=[dict(index=0, finish_reason=finish, message=message)],
        usage=dict(prompt_tokens=500, completion_tokens=n, total_tokens=500+n)))


async def exchange(replies, *, remaining=2, resumed=False, reserve=4096):
    requests, turns, guarded = [], [], []

    async def create(**wire):
        requests.append(wire)
        return replies[len(requests)-1]

    config = ModelConfig(provider="deepseek", model="fake", max_output_tokens=4096, max_retries=0)
    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    provider = OpenAIChatAdapter(config, client=client)
    model = RecordingModel(provider, remaining, ())
    enable_json(model)
    choose = personal_live.dara_text(model, json_retry=True, max_output_tokens=4096)
    options = {"resume_length": True} if resumed else {}
    decide = halo.halo_decider(choose, model, remaining, **options)
    view = dict(role="agent", messages=[dict(role="user", content="Use the current appointment.")])
    answer = None
    async with native_worker("fake", guarded.append, turns, [], max_output_tokens=reserve) as send:
        try:
            answer = await send("agent", view, decide)
        except RuntimeError:
            assert not turns[0]["verified"]
    assert len(guarded) == len(requests) == len(model.calls) == turns[0]["adapter_attempts"]
    assert not provider.describe_empty_json and not provider.describe_actionless_length
    assert "private-test" not in str((turns, requests, model.calls))
    return answer, requests, turns[0], model.calls


@pytest.mark.asyncio
async def test_halo_new_compact_decision_after_billed_actionless_length():
    answer, requests, turn, calls = await exchange([reply(), reply(FINAL, finish="stop", n=21)])
    assert answer == FINAL and turn["verified"] and turn["usage"]["total_tokens"] == 3069
    assert [q["max_tokens"] for q in requests] == [2048, 4096]
    assert requests[0]["messages"] == requests[1]["messages"][:len(requests[0]["messages"])]
    assert any(m["content"] == halo._LENGTH for m in requests[1]["messages"])
    assert calls[0]["halo_actionless_length"] and calls[0]["halo_json_repair_requested"]
    assert "candidate_summary_sha256" not in calls[0] and calls[1]["halo_length_window"] == 4096


@pytest.mark.asyncio
@pytest.mark.parametrize("first,remaining,reserve", [
    (reply(), 1, 4096), (reply(), 2, 2048), (reply(n=2047), 2, 4096),
    (reply(refused=True), 2, 4096),
])
async def test_halo_length_no_budget_or_insufficient_evidence(first, remaining, reserve):
    answer, requests, turn, calls = await exchange([first], remaining=remaining, reserve=reserve)
    assert not answer and not turn["verified"] and len(requests) == 1
    assert not calls[0].get("halo_json_repair_requested")


@pytest.mark.asyncio
@pytest.mark.parametrize("replies,windows,resumed", [
    ([reply(), reply(n=4096)], [2048, 4096], False),
    ([reply(finish="stop", n=2), reply()], [2048, 2048], False),
    ([reply(n=4096)], [4096], True),
    ([reply('{"decision":', n=4096)], [4096], True),
    ([reply(finish="stop", n=2)], [4096], True),
])
async def test_halo_never_spend_a_third_call_on_one_view(replies, windows, resumed):
    answer, requests, turn, calls = await exchange(replies, remaining=3, resumed=resumed)
    assert answer is None and not turn["verified"]
    assert [q["max_tokens"] for q in requests] == windows
    assert not calls[-1].get("halo_json_repair_requested")
