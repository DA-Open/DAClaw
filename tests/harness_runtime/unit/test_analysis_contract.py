"""Versioned analysis shares one core, with explicit historical evidence only."""
import pytest

from harness.agents import PackageInstructions
from harness.capabilities import CapabilityRegistry
from harness.capabilities.analysis import analysis_contract, is_dialogue_analysis
from harness.context.builder import SimpleContextBuilder, StaticToolCatalog
from harness.contracts import AgentRole, FeatureFlags, TaskRequest


@pytest.mark.parametrize("requested,role,lookup,effective", [
    (1, AgentRole.MAIN, True, 1),
    (2, AgentRole.MAIN, True, 2),
    (4, AgentRole.MAIN, True, 4),
    (5, AgentRole.PROACTIVE, True, 4),
    (5, AgentRole.MAIN, False, 4),
    (5, AgentRole.MAIN, True, 5),
])
def test_selection_preserves_task_identity_and_checks(requested, role, lookup, effective):
    packs = CapabilityRegistry.builtin()
    ref = f"data_analysis@{requested}"
    required = packs.resolve(ref).required_checks
    req = TaskRequest(request_key="dialogue:test", goal="Read totals", capability_ref=ref,
                      acceptance={"checks": [{"id": name} for name in required]})
    fingerprint = req.request_hash()
    active, acceptance = analysis_contract(req, role, FeatureFlags(main_memory_lookup=lookup))
    assert active == f"data_analysis@{effective}"
    assert tuple(check.id for check in acceptance.checks) == packs.resolve(active).required_checks
    assert req.request_hash() == fingerprint
    assert is_dialogue_analysis(req) == (requested == 5)
    assert not is_dialogue_analysis(req.model_copy(update={"request_key": "regular"}))


@pytest.mark.asyncio
async def test_current_and_historical_use_the_same_live_analysis_instructions():
    packs = CapabilityRegistry.builtin()
    plain = packs.resolve("data_analysis@4")
    archive = packs.resolve("data_analysis@5")
    assert archive.tools - {"memory.search", "memory.read"} == plain.tools
    assert archive.result_schema["properties"]["artifact_refs"] == plain.result_schema["properties"]["artifact_refs"]
    builder = SimpleContextBuilder(None, instructions=PackageInstructions(), tools=StaticToolCatalog([]),
                                   capabilities=packs, recomputer=None, memory=None)
    current = await builder._capability_text(plain.ref)
    historical = await builder._capability_text(archive.ref)
    assert current and historical.count(current) == 1
    assert historical.count("{{workflow_guidance}}") == 1
    assert "{{current_analysis}}" not in historical
    assert "da-history" in historical and "da-history" not in current
