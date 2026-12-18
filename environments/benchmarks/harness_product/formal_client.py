"""One bounded, explicitly invoked formal product turn."""
from pathlib import Path

from .inputs import Case
from .product import FORMAL_MODEL, run_case, write_json


async def ask_text(prompt: str, out: Path) -> str:
    if not isinstance(prompt, str) or not prompt.strip() or len(prompt) > 8000:
        raise ValueError("expected a non-empty prompt of at most 8000 characters")
    out.parent.mkdir(parents=True, exist_ok=True)
    result = await run_case(Case("trial-text", "decision", prompt), out, max_calls=1,
                            retries=0, url=None, model_name=FORMAL_MODEL, formal_gpt=True)
    write_json(out / "result.json", result)
    if result["status"] != "delivered" or result["adapter_calls"] != 1 or not result["hypothesis"]:
        raise RuntimeError("missing product reply")
    return result["hypothesis"]
