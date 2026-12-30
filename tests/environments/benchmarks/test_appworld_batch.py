"""Bounded AppWorld operations use public catalog parameters and native interpreter receipts."""
import ast
import json

import pytest

from environments.benchmarks.harness_product import appworld_official as app
from environments.benchmarks.harness_product.probes import appworld_actions as actions


def batch(**overrides):
    return dict({"app": "library", "method": "show_volume", "arguments": {"branch": "west"},
                 "each": [{"book": "oak"}, {"book": "elm"}], "select": ["title"]}, **overrides)


def cell(request):
    doc = {"parameters": [{"name": "branch", "required": True}, {"name": "book", "required": True}],
           "response_schemas": {"success": {"title": "string", "year": 2021}}}
    return actions._batch_cell(request["app"], request["method"], request["arguments"], request, doc)


def test_one_cell_preserves_values_and_shared_arguments():
    literal = "book name with 'quotes', brackets ] and a newline\n"
    request = batch(each=[{"book": literal}, {"book": "elm"}])
    received = app._request(json.dumps(request))
    assert received == request
    loop, = ast.parse(cell(received)).body
    assert isinstance(loop, ast.For)
    assert ast.literal_eval(loop.iter) == [{"branch": "west", "book": literal}, {"branch": "west", "book": "elm"}]
    assert ast.unparse(loop.body[0].value.func) == "apis.library.show_volume"
    assert len([node for node in ast.walk(loop) if isinstance(node, ast.For)]) == 1
    assert app._request_issue(received, "library.show_volume", {"library.show_volume": ("branch", "book")}) is None


@pytest.mark.parametrize("change", [
    {"each": []}, {"each": [{}]}, {"each": [{"book": 1}, {"book": 1}]},
    {"each": [{"book": "A"}, {"typo": "B"}]}, {"each": [{"branch": "east", "book": "B"}]},
    {"each": [{"book": i} for i in range(33)]}, {"arguments": {}}, {"app": "supervisor"},
    {"app": "api_docs"}, {"method": "login"}, {"select": ["unlisted"]}, {"select": "title"},
])
def test_invalid_or_ambiguous_batch_cannot_partially_execute(change):
    assert cell(batch(**change)) is None


def test_extra_fields_cannot_be_silently_dropped_from_single_request():
    base = dict(app="library", method="show_volume", arguments={"book": "elm"})
    assert app._request(json.dumps(base)) == base
    assert app._request(json.dumps(dict(base, select=["title"]))) == {}
    assert app._request(json.dumps(batch(then="done"))) == {}
    assert app._request(json.dumps(batch(each=[{"book": "山" * 11500}]))) == {}


def test_partial_batch_attempts_are_not_proof_of_completion():
    request = batch(each=[{"book": key} for key in ("a", "b", "c")])
    issue = app._request_issue(request, "library.reserve", {}, api_requests=2)
    assert "stopped early" in issue and "earlier changes" in issue
    assert app._request_issue(request, "library.reserve", {}, api_requests=3) is None
    assert "No batch operation ran" in app._request_issue(request, None, {}, api_requests=0)
    assert app._request("[" * 2000 + "]" * 2000) == {}


@pytest.mark.parametrize("raw", [
    '{"app":"library","method":"read","method":"reserve","arguments":{}}',
    '{"app":"library","method":"reserve","arguments":{"book":"oak","book":"elm"}}',
    r'{"app":"library","method":"reserve","arguments":{"book":"oak","b\u006fok":"oak"}}',
    '{"app":"library","method":"reserve","arguments":{},"each":[{"book":"a","book":"b"}]}',
])
def test_ambiguous_keys_are_rejected_at_every_level(raw):
    assert app._request(raw) == {}
    issue = app._request_issue({}, None, {})
    assert "unique" in issue and "each" in issue and "select" in issue
    assert "book" not in issue


def test_failed_last_call_is_not_a_successful_batch_even_with_full_request_count():
    request = app._request(json.dumps(batch()))
    assert request == batch()
    failure = "Execution failed. Traceback:\nException: Response status code is 409:\nprivate detail"
    issue = app._request_issue(request, "library.show_volume", {}, api_requests=2, result_text=failure)
    assert "execution error" in issue and "private detail" not in issue
    data = json.dumps({"title": failure})
    assert app._request_issue(request, "library.show_volume", {}, api_requests=2, result_text=data) is None
    assert "stopped early" in app._request_issue(
        request, "library.show_volume", {}, api_requests=1, result_text=failure)


@pytest.mark.asyncio
@pytest.mark.parametrize("finishes,tokens,extra,charged,prior,can_continue", [
    (["stop"], 120, {}, True, 9, True),
    (["length"], 2048, {}, True, 10, True),
    (["stop"], 120, {}, False, 9, False),
    (["stop"], 120, {"refusal": "declined"}, True, 9, False),
    (["length"], 120, {}, True, 9, False),
    (["length"], 2048, {}, True, 14, False),
    (["length", "length"], 2048, {}, True, 10, True),
    (["length", "length"], 2048, {}, True, 12, True),
    (["length", "partial"], 2048, {}, True, 11, True),
    (["partial", "length"], 2048, {}, True, 11, True),
    (["partial", "partial"], 2048, {}, True, 13, False),
    (["partial"], 2048, {}, False, 9, False),
    (["partial"], 256, {}, True, 9, False),
    (["length", "length"], 2048, {}, True, 13, False),
    (["length", "stop"], 2048, {}, True, 10, False),
    (["stop", "length"], 2048, {}, True, 10, False),
    (["length", "length", "length"], 2048, {}, True, 10, False),
])
async def test_decide_again_only_after_receipted_actionless_turn(finishes, tokens, extra, charged, prior, can_continue):
    from types import SimpleNamespace
    from openai.types.chat import ChatCompletion
    from harness.runtime.models.config import ModelConfig
    from harness.runtime.models.openai_chat import OpenAIChatAdapter
    from environments.benchmarks.harness_product.product import RecordingModel

    sent, turns = [], []
    action = json.dumps({"app": "library", "method": "show_volume", "arguments": {"book": "oak"}})

    async def create(**kwargs):
        sent.append(kwargs)
        failed = len(sent) <= len(finishes)
        count = tokens if failed else 32
        message = {"role": "assistant", "content": "" if failed else action}
        if failed:
            message.update(extra)
        finish = finishes[len(sent) - 1] if failed else "stop"
        if finish == "partial":
            message["content"] = '{"app":"library","method":"remove_volume","arguments":'
            finish = "length"
        return ChatCompletion.model_validate({
            "id": "example", "object": "chat.completion", "model": "offline", "created": 0,
            "choices": [{"index": 0, "finish_reason": finish, "message": message}],
            "usage": ({"prompt_tokens": 51, "completion_tokens": count, "total_tokens": 51 + count}
                      if charged else None),
        })

    fake = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    provider = OpenAIChatAdapter(ModelConfig(provider="deepseek", model="offline", max_retries=0), client=fake)
    model = RecordingModel(provider, 15, ())
    app.enable_json(model)
    model.calls.extend({"tools": []} for _ in range(prior))
    view = {"role": "agent", "messages": [{"role": "user", "content": "Check the library catalogue."}]}
    choose = app._budgeted_decision(model, 15)
    async with app.native_worker("offline", lambda _: None, turns, []) as deliver:
        if can_continue:
            assert await deliver("agent", view, choose) == action
            prefix = len(sent[0]["messages"])
            for i, finish in enumerate(finishes, 1):
                assert sent[i]["messages"][:prefix] == sent[0]["messages"]
                assert sent[i]["messages"][prefix]["role"] == "system"
                assert app._budget_message(15 - prior - i) in sent[i]["messages"][prefix]["content"]
                assert len(sent[i]["messages"]) == prefix + 1 + (finish in {"length", "partial"})
                assert "remove_volume" not in json.dumps(sent[i]["messages"])
            assert turns[0]["usage"]["output_tokens"] == tokens * len(finishes) + 32
        else:
            with pytest.raises(RuntimeError, match="did not verify"):
                await deliver("agent", view, choose)
    assert len(sent) == len(model.calls) - prior == len(finishes) + can_continue
    assert len(sent) == len(turns[0]["model_measurements"]) == turns[0]["adapter_attempts"]
    assert all(call["max_tokens"] == 2048 for call in sent)
    assert len(model.calls) <= 15 and turns[0]["verified"] is can_continue
    assert not provider.require_billed_json and provider.config.max_retries == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("spent,remaining,expected", [
    ([1024, 1024], 4, [2048, 4096, 2048]),
    ([1024, 1025], 4, [2048, 2048, 2048]),
    ([512, 512, 512], 4, [2048, 4096, 4096]),
    ([512, 512, 512], 3, [2048, 4096, 2048]),
])
async def test_only_saved_output_can_extend_an_action_window(spent, remaining, expected):
    from types import SimpleNamespace
    from openai.types.chat import ChatCompletion
    from harness.runtime.models.config import ModelConfig
    from harness.runtime.models.openai_chat import OpenAIChatAdapter
    from environments.benchmarks.harness_product.product import RecordingModel

    limits = []
    result = json.dumps({"app": "supervisor", "method": "complete_task", "arguments": {"status": "fail"}})

    async def create(**kwargs):
        limits.append(kwargs["max_tokens"])
        failed = len(limits) < 3
        count = limits[-1] if failed else 32
        content = ["", '{"app":"discarded",', result][len(limits) - 1]
        assert "discarded" not in json.dumps(kwargs["messages"])
        return ChatCompletion.model_validate({
            "id": "fixture", "object": "chat.completion", "model": "offline", "created": 0,
            "choices": [{"index": 0, "finish_reason": "length" if failed else "stop",
                         "message": {"role": "assistant", "content": content}}],
            "usage": {"prompt_tokens": 10, "completion_tokens": count, "total_tokens": count + 10},
        })

    fake = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    provider = OpenAIChatAdapter(ModelConfig(provider="deepseek", model="offline", max_retries=0), client=fake)
    model = RecordingModel(provider, len(spent) + remaining, ())
    app.enable_json(model)
    model.calls.extend({"tools": []} for _ in spent)
    paid = [{"model_measurements": [{"native_usage": {"fields": {
        "completion_tokens": {"value": value, "status": "reported"}}}}]} for value in spent]
    view = {"role": "agent", "messages": [{"role": "user", "content": "Check a volume."}]}
    async with app.native_worker("offline", lambda _: None, [], [], max_output_tokens=4096) as deliver:
        choose = app._budgeted_decision(model, model.cap, paid_turns=paid)
        assert await deliver("agent", view, choose) == result
    assert limits == expected
    assert sum(spent) + sum(limits) <= 2048 * (len(spent) + len(limits))


def test_unreported_windows_create_no_credit():
    from harness.runtime.models.base import ModelError

    for missing in ([], [{"model_measurements": [{"native_usage": {"status": "unknown"}}]}]):
        with pytest.raises(ModelError):
            app._saved_output(missing, 1)
