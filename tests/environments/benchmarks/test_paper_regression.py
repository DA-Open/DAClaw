"""Offline regression cases with invented inputs and no external inference."""
from dataclasses import replace
from datetime import datetime, timedelta
import json

import pytest
from openpyxl import load_workbook

from environments.benchmarks.harness_product import (
    document_judge, gdpval, gdpval_files, miulife, paper_deepseek, personal_probes, product,
)
from environments.benchmarks.harness_product.personal_probes_inputs import Turn


def test_fixed_route_and_incompatible_overrides(monkeypatch):
    monkeypatch.setenv("DARA_EVAL_FORMAL_KEY_ENV", paper_deepseek.KEY)
    monkeypatch.delenv("OPENAI_BASE_URL", raising=False)
    monkeypatch.delenv("DARA_EVAL_DESKTOP_RELAY", raising=False)
    model = product.formal_config()
    assert model.api_key_env == "DEEPSEEK_KEY" and model.model == "deepseek-flash"
    assert model.base_url == "https://api.deepseek.com/v1" and model.max_retries == 0
    assert str(model.protocol) == "openai_chat" and "reasoning_content" in model.echo_fields
    with pytest.raises(ValueError):
        miulife.RoleEndpoint(miulife.UPSTREAM_URL, "fixture").validate(paper_deepseek.VARIANT)
    monkeypatch.setenv("DARA_EVAL_DESKTOP_RELAY", "http://127.0.0.1:1234/v1")
    with pytest.raises(ValueError):
        product.formal_config()


def test_structured_delivery_independent_readback(tmp_path):
    sheet = dict(rows=[["Day", "Price", "Discount"], ["2026-05-01", 2.1, "25%"], ["2026-05-02", -0.5, "0%"]],
                 formats={"B": "currency", "C": "percent"}, totals=["B"])
    dest = tmp_path / "test.xlsx"
    dest.write_bytes(gdpval_files.render(dest.name, {"Sales": sheet}))
    wb = load_workbook(dest)
    try:
        tab = wb.active
        assert tab.freeze_panes == "A2" and tab["A2"].is_date and tab["C2"].value == 0.25
        assert tab["B4"].value == 1.6 and "$" in tab["B4"].number_format
    finally:
        wb.close()
    info, = gdpval_files.workbook_evidence(dest)
    table, = info["tables"]
    assert table["ref"] == table["filter"] == "A1:C3"
    assert table["columns"]["B"]["numeric_sum"] == "1.6"
    with pytest.raises(ValueError):
        gdpval_files.render(dest.name, {"Bad": {**sheet, "totals": ["C"]}})


def test_retry_only_malformed_batch_and_preserve_remaining_budget():
    items = [{"rubric_item_id": str(i), "score": 1, "criterion": "Check"} for i in range(21)]
    task = dict(prompt="Example", rubric_json=json.dumps(items))

    class Replay:
        def __init__(self, limit):
            self.calls, self.limit, self.prompts = 0, limit, []

        def __call__(self, prompt, system):
            self.calls += 1
            self.prompts.append(prompt)
            ids = {1: ["wrong"], 2: range(20), 3: [20]}[self.calls]
            return json.dumps({"verdicts": [dict(id=str(k), satisfied=True) for k in ids]})

    enough = Replay(3)
    assert gdpval.score(task, "file", enough)["earned"] == 21
    assert enough.prompts[0] == enough.prompts[1] != enough.prompts[2]
    limited = Replay(2)
    with pytest.raises(ValueError):
        gdpval.score(task, "file", limited)
    assert limited.calls == 1


def test_topics_ignore_question_passive_views_same_day_and_optout():
    clock = datetime(2026, 5, 10)
    active = ("item", "a\nb\nEvidence type: self-authored public activity")
    passive = ("item", "a\nb\nEvidence type: passive view")
    turn = Turn("t", "Pick something.", (active, active, active, passive), clock,
                tuple(clock - timedelta(days=n) for n in [1, 1, 2, 3]),
                (("hiking", "tea"), ("tea",), ("hiking", "books"), ("books",)))
    changed = replace(turn, prompt="Tell me about books.")
    assert personal_probes._activity_index(turn) == personal_probes._activity_index(changed) == ["hiking"]
    optout = replace(turn, prompt="Do not use my saved memories.")
    assert personal_probes._grounded_turn("personamem-v3", optout) == optout
    with pytest.raises(ValueError):
        personal_probes._activity_index(replace(turn, fact_times=(clock,)))


def test_query_score_is_independent_of_gated_alignment():
    metrics = dict(pr_query_score_0_10=5, pr_primary_dim_score=6, pr_preference_alignment_score=8,
                   pr_privacy_leak_violated=0, pr_avoid_leak_violated=0, pr_stale_preference_use_violated=0)
    def check(**changes):
        return document_judge.persona_metric("chatbot_personalized_response", metrics | changes)
    assert check()["pref_align_gated_percent"] == 80
    assert check(pr_stale_preference_use_violated=1)["pref_align_gated_percent"] == 0
    assert check(response_is_substantive=0)["pref_align_gated_percent"] == 0
    assert check(pr_privacy_leak_violated=1)["value"] == 5


@pytest.mark.asyncio
async def test_batch_prevalidation_and_sequential_clock():
    seen = []
    class Sim:
        read_tools = {"app.list_things", "app.get_entry"}

        async def execute(self, actor, action, key):
            seen.append((action.name, key))
            return miulife.Observation("ok", read_verified=True)
    names = ["app.list_things", "app.get_entry", "app.set_flag"]
    reads = [dict(name=n, arguments={}) for n in names]
    with pytest.raises(miulife.InvalidSimulatorAction):
        await miulife._read_many(Sim(), None, {"calls": reads}, "k", names)
    assert not seen
    result = await miulife._read_many(Sim(), None, {"calls": reads[:2]}, "k", names)
    assert result.read_verified and seen == [(names[0], "k/0"), (names[1], "k/1")]
    index = miulife._tool_index({"app": ["  - app.get_entry（id: string；page?: number）：说明"]})
    assert miulife._compact(index, ["app"]) == "app: get_entry(id,page?)"
