"""Accounting must not change the stored message or the outgoing request."""
from copy import deepcopy

import pytest
from harness.contracts import canonical_json
from harness.runtime.context_sizes import message_chars, measure
from harness.runtime.messages import Message
from harness.runtime.models.base import ToolNames
from harness.runtime.models.openai_chat import OpenAIChatAdapter


@pytest.mark.parametrize("field", ["reasoning_content", "reasoning"])
def test_chat_reasoning_estimated_once_without_changing_replay(field):
    synthetic = "synthetic reasoning " * 900
    message = Message(role="assistant", content="continue", reasoning=synthetic,
                      native={"protocol": "openai_chat", "fields": {field: synthetic}}).to_dict()
    before = deepcopy(message)
    wire = OpenAIChatAdapter._assistant(Message.model_validate(message), ToolNames([]), {field})
    assert wire[field] == synthetic and canonical_json(wire).count(synthetic) == 1
    adjusted = {key: value for key, value in message.items() if key != "reasoning"}
    assert message_chars(message) == len(canonical_json(adjusted))
    assert message_chars(message) >= len(canonical_json(wire))
    assert measure([message]).est_tokens == measure([adjusted]).est_tokens
    assert before == message


@pytest.mark.parametrize("override", [
    {"role": "user"}, {"reasoning": "distinct text"}, {"native": {"protocol": "openai_chat", "fields": None}},
    {"native": {"protocol": "other", "fields": {"reasoning_content": "same"}}},
])
def test_only_matching_native_chat_reasoning_is_deduplicated(override):
    message = {"role": "assistant", "reasoning": "same", "native": {
        "protocol": "openai_chat", "fields": {"reasoning_content": "same"}}} | override
    assert message_chars(message) == len(canonical_json(message))
