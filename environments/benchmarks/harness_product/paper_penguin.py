"""Fixed Penguin Responses transport for the three evaluation roles."""
import json

if __package__:
    from .paper_models import checked_model
else:  # Isolated PersonaMem judge.
    from paper_models import checked_model

KEY = "CODEX_PENGUINE_KEY"
BASE = "https://penguinapi.org/v1"
MODEL = "gpt-6.2-sol"


def role_reply(client, key, model, messages, effort):
    """Preserve role inputs; adapt the text-only native user/judge output to Chat."""
    if model != MODEL or not key.strip() or effort != "low":
        raise ValueError("unexpected Penguin role configuration")
    body = dict(model=model, reasoning={"effort": effort}, store=False, max_output_tokens=6000,
                input=[m for m in messages if m["role"] != "system"],
                instructions="\n\n".join(m["content"] for m in messages if m["role"] == "system")
                             or "Return only the requested JSON object.")
    response = client.post(BASE + "/responses", json=body, headers={"Authorization": "Bearer " + key.strip()})
    response.raise_for_status()
    answer = response.json()
    if answer.get("status") != "completed":
        raise ValueError("incomplete Penguin response")
    raw = "".join(c["text"] for msg in answer["output"] if msg["type"] == "message"
                  for c in msg["content"] if c["type"] == "output_text")
    raw = raw.strip().removeprefix("```json").removesuffix("```").strip()
    if not isinstance(json.loads(raw), dict):
        raise ValueError("expected a JSON object")
    usage = answer.get("usage") or {}
    return {"model_receipt": checked_model(model, answer), "model": answer.get("model"),
            "choices": [{"finish_reason": "stop", "message": {"content": raw}}],
            "usage": {"prompt_tokens": usage.get("input_tokens"), "completion_tokens": usage.get("output_tokens"),
                      "total_tokens": usage.get("total_tokens"), "prompt_tokens_details": usage.get("input_tokens_details"),
                      "completion_tokens_details": usage.get("output_tokens_details")}}
