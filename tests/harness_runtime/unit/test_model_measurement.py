import pytest
from pydantic import ValidationError

from harness.contracts import ModelNativeUsage, NativeUsageField


def test_native_usage_distinguishes_zero_absent_null_and_invalid_without_leaking_fields():
    report = ModelNativeUsage.from_report("openai_chat", {
        "prompt_tokens": "15",
        "completion_tokens": None,
        "prompt_tokens_details": {"cached_tokens": 0, "cache_write_tokens": 92},
        "api_key": "private synthetic value",
    })
    payload = report.model_dump(mode="json")
    assert payload == {
        "status": "observed", "protocol": "openai_chat",
        "fields": {
            "prompt_tokens": {"status": "invalid", "reason": "not_integer"},
            "completion_tokens": {"status": "invalid", "reason": "null"},
            "prompt_tokens_details.cached_tokens": {"status": "reported", "value": 0},
            "completion_tokens_details.reasoning_tokens": {"status": "absent"},
        },
    }
    assert ModelNativeUsage.model_validate(payload) == report
    assert ModelNativeUsage.from_report("openai_chat", None).status == "unknown"
    assert ModelNativeUsage.from_report("openai_chat", {}).fields["prompt_tokens"].status == "absent"


def test_native_usage_preserves_protocol_meanings_and_rejects_boolean_and_negative_counts():
    responses = ModelNativeUsage.from_report("openai_responses", {
        "input_tokens": 50,
        "output_tokens": True,
        "input_tokens_details": None,
        "output_tokens_details": {"reasoning_tokens": -1},
    })
    assert responses.fields["input_tokens"].value == 50
    assert responses.fields["output_tokens"].reason == "not_integer"
    assert responses.fields["input_tokens_details.cached_tokens"].reason == "null"
    assert responses.fields["output_tokens_details.reasoning_tokens"].reason == "negative"

    messages = ModelNativeUsage.from_report("anthropic_messages", {
        "input_tokens": 9, "output_tokens": 4, "cache_read_input_tokens": 30, "cache_creation_input_tokens": 6,
    })
    assert messages.fields["input_tokens"].value == 9
    assert messages.fields["cache_read_input_tokens"].value == 30
    assert messages.fields["cache_creation_input_tokens"].value == 6
    assert ModelNativeUsage.from_report("unrecognized", {"input_tokens": 9}).status == "unknown"


@pytest.mark.parametrize(
    "field",
    [
        {"status": "reported", "value": False},
        {"status": "reported", "value": "0"},
        {"status": "reported", "value": -1},
        {"status": "reported"},
        {"status": "absent", "value": 0},
        {"status": "invalid"},
    ],
)
def test_persisted_native_counter_rejects_inconsistent_states(field):
    with pytest.raises(ValidationError):
        NativeUsageField.model_validate(field)
