"""Check packaged watch examples and evaluation-case markers in static model inputs."""
import json
import re
from datetime import datetime, timezone

import pytest

from harness.agents import PackageInstructions
from harness.agents.registry import PACKAGE_ROOT
from harness.capabilities import CapabilityRegistry
from harness.tools.connectors.memory import MemoryReadConnector, MemorySearchConnector


def test_prompts_and_tool_descriptions_do_not_leak_eval_cases():
    markers = (
        "219912.81", "232944.31", "13031.5", "march sales", "march revenue",
        "completed order", "group meeting", "presentation order", "friday to thursday",
        "moved to thursday", "room description", "组会", "汇报",
        # blind samples
        "安全培训", "safety training", "10892.80", "12012.30", "RF-1001", "退款", "refund",
    )
    sources = {
        path.name: path.read_text(encoding="utf-8")
        for path in (PACKAGE_ROOT / "prompts").glob("*.md")
    }
    for spec in (MemorySearchConnector.spec, MemoryReadConnector.spec):
        sources[spec.name] = spec.description

    matches = []
    for name, content in sources.items():
        normalized = " ".join(content.casefold().split())
        matches.extend(f"{name}: {marker}" for marker in markers if marker in normalized)
        if re.search(r"\b169\b", normalized):
            matches.append(f"{name}: 169")
    assert not matches, "\n".join(matches)


@pytest.mark.asyncio
@pytest.mark.parametrize("capability", ["personal_watch@1", "analysis_watch@1"])
async def test_pack_includes_two_usable_decision_examples(capability):
    pack = CapabilityRegistry.builtin().resolve(capability)
    prompt = await PackageInstructions()(pack.instructions_ref)
    examples = [json.loads(block) for block in re.findall(r"```json\n(.*?)\n```", prompt, flags=re.S)]
    assert [example["decision"] for example in examples] == ["propose_notify", "silent"]
    from harness.personal.decision import ProactiveDecision

    start = datetime(2026, 11, 25, 2, tzinfo=timezone.utc)
    end = datetime(2026, 11, 26, 2, tzinfo=timezone.utc)
    notify, silent = [ProactiveDecision.model_validate(example) for example in examples]
    assert notify.draft and start < notify.valid_until < end
    assert any(ref.startswith("event:") for ref in notify.evidence_refs)
    assert silent.draft is None and silent.valid_until is None
    if capability == "personal_watch@1":
        assert all("claims" not in example for example in examples)
    else:
        assert notify.claims and notify.claims[0].query_ref in notify.evidence_refs
    for name in ("memory.read", "memory.search", "artifacts.write", "submit_result", "dedup_key"):
        assert name in prompt
