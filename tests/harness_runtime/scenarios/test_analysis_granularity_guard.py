"""Score actual Main query results on two opposite grain mistakes."""

import json
from decimal import Decimal

import pytest

from harness.app import build_system
from harness.config import HarnessConfig
from harness.contracts import TaskOrigin, TaskRequest
from scripts.harness.p2_demo import reports_amounts

from ..fakes import ACTOR, Clock
from ..int1_kit import ANALYSIS_ACCEPTANCE, PilotScript
from ..unit.test_repositories import repos


@pytest.fixture(params=["join-multiplies", "legitimate-repeat"])
def granularity(request, tmp_path):
    if request.param == "join-multiplies":
        manifest = tmp_path / "freight_manifest.csv"
        manifest.write_text("consignment_ref,premium\nA,38.21\nB,47.63\nC,10.14\n", encoding="utf-8")
        checkpoints = tmp_path / "shipment_checkpoints.csv"
        checkpoints.write_text("consignment_ref,marker\nA,arrival\nA,release\nB,release\n", encoding="utf-8")
        return ([manifest, checkpoints], "有处理记录的托运单，保费合计是多少？",
                "SELECT round(sum(premium), 2) FROM freight_manifest WHERE consignment_ref IN "
                "(SELECT consignment_ref FROM shipment_checkpoints)",
                "SELECT round(sum(premium), 2) FROM freight_manifest JOIN shipment_checkpoints USING (consignment_ref)",
                Decimal("85.84"), Decimal("124.05"))

    ledger = tmp_path / "handling_ledger.csv"
    ledger.write_text("entry_ticket,facility,charge\nK-01,North,17.32\nK-02,North,17.32\nK-03,South,45.60\n",
                      encoding="utf-8")
    return ([ledger], "搬运费合计是多少？", "SELECT round(sum(charge), 2) FROM handling_ledger",
            "SELECT round(sum(charge), 2) FROM (SELECT DISTINCT facility, charge FROM handling_ledger)",
            Decimal("80.24"), Decimal("62.92"))


@pytest.mark.asyncio
@pytest.mark.parametrize("correct", [True, False], ids=["business-grain", "incorrect-grain"])
async def test_granularity_score_rejects_the_wrong_sql(repos, tmp_path, granularity, correct):
    paths, goal, valid_sql, invalid_sql, expected, wrong_total = granularity
    clock = Clock()
    script = PilotScript()
    script.analysis(paths, [valid_sql if correct else invalid_sql])
    system = build_system(HarnessConfig(artifact_root=tmp_path / "artifacts"), script.model, repos=repos,
                          policy_spec={"users": {"s1": {"main": {"paths": [str(path) for path in paths]}}}}, clock=clock)
    task = await system.tasks.create(TaskRequest(request_key="grain", goal=goal, capability_ref="data_analysis@2",
        input_refs=[f"file:{path}" for path in paths], acceptance=ANALYSIS_ACCEPTANCE), ACTOR,
        TaskOrigin(agent_role="main", agent_profile_ref="main@1", run_lane="foreground", trigger_type="user"))
    await system.worker().run_once()
    stored = await repos.tasks.get("s1", task.id)
    assert stored.status == "succeeded", stored.error  # Query provenance is verified even when the grain is wrong.
    record, = await repos.memories.current("s1", now=clock(), kinds=["analysis"])
    _, text = await system.memory.read("s1", "u1", record.id)
    baseline = json.loads(text)
    amount = Decimal(baseline["queries"][0]["values"][0][0])
    assert amount == (expected if correct else wrong_total)
    assert (amount == expected and reports_amounts(baseline["answer"], expected)) is correct
    # The score is evaluated after Main. The injected query tests the mechanism, not model generalization.
    assert all(str(expected) not in message.get("content", "")
               for message in script.model.calls[0].messages if message["role"] in {"system", "user"})
