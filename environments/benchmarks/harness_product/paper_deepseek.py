"""Single-account DeepSeek profile for solver, native simulator and judges."""
import json

if __package__:
    from .paper_models import checked_model
else:  # Isolated PersonaMem judge.
    from paper_models import checked_model

KEY = "DEEPSEEK_KEY"
BASE = "https://api.deepseek.com/v1"
MODEL = "deepseek-flash"
# The public API exposes a rolling alias. Keep the intended release separate.
RELEASE = "deepseek-4.1-flash-1214"
VARIANT = "deepseek_flash"
ROLE_MAX_TOKENS = 6000
GDPVAL_JUDGE_MAX_TOKENS = 16_384


class InvalidRoleResponse(ValueError):
    """Expose only completion status and token counts, never raw reasoning."""

    def __init__(self, choice, usage):
        super().__init__("invalid DeepSeek role response")
        reason = choice.get("finish_reason")
        self.finish_reason = reason if reason in ("stop", "length", "content_filter", "tool_calls") else "other"
        self.usage = {k: usage[k] for k in ("prompt_tokens", "completion_tokens", "total_tokens")
                      if isinstance(usage, dict) and type(usage.get(k)) is int}


def role_reply(client, key, model, messages, effort, *, max_tokens=ROLE_MAX_TOKENS):
    if model != MODEL or not key.strip() or effort != "low":
        raise ValueError("unexpected DeepSeek role configuration")
    body = dict(model=model, messages=messages, reasoning_effort=effort, max_tokens=max_tokens,
                response_format={"type": "json_object"})
    response = client.post(BASE + "/chat/completions", json=body,
                           headers={"Authorization": "Bearer " + key.strip()})
    response.raise_for_status()
    answer = response.json()
    choice = answer["choices"][0]
    raw = choice["message"]["content"]
    try:
        valid = choice["finish_reason"] == "stop" and isinstance(raw, str) and isinstance(json.loads(raw), dict)
    except json.JSONDecodeError:
        valid = False
    if not valid:
        raise InvalidRoleResponse(choice, answer.get("usage"))
    # Keep provider reasoning outside the simulator and grading artifacts.
    return {"model_receipt": checked_model(model, answer, release=RELEASE),
            "model": answer.get("model"), "usage": answer.get("usage"),
            "choices": [{"finish_reason": "stop", "message": {"content": raw}}]}
