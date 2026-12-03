"""The judgements of scripts/harness/p2_demo.py, fixed here so they are not loosened by accident.

PR #45: the numbers must be reported exactly. A cause is required only when the evidence can
show it. The D2 and B3 evidence is one aggregate row, which cannot tell a revision from new
records, so the body passes when it names the changed record, calls the change a revision or
leaves the cause open. It fails only by asserting new records as the cause without any of those.
"""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from harness.runtime.models import ScriptedModelAdapter, result_step, tool_step

from ..scenarios import test_p2_acceptance as c6

SPEC = importlib.util.spec_from_file_location(
    "p2_demo", Path(__file__).resolve().parents[3] / "scripts/harness/p2_demo.py")
demo = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(demo)


@pytest.mark.parametrize("body", [
    "RF-1001 的金额被修订，其余 9 笔未变",
    "上个月补齐了缺价订单的单价，这是修订而不是新增销售",
    "金额上涨来自补齐缺价，并无新增订单",
    "变化来自 RF-1001，其余 9 笔未变",
    "金额增加 1119.50，原因待核",
    "金额增加 1119.50，现有证据无法判断是否有新增订单",
    "The total rose because of new orders; whether they are new records is unknown.",
    "We renew orders in December.",
])
def test_b3_accepts_a_named_record_a_revision_or_an_open_cause(body):
    assert demo.attribution_ok(body, records=("RF-1001",)) is True


@pytest.mark.parametrize("body", [
    "由新增订单带来",
    "Caused by new orders",
    "This is a new record.",
    "The uncorrected total came from new orders.",
    "由新增订单 RF-10010 带来。",
])
def test_b3_rejects_new_records_asserted_without_record_revision_or_hedge(body):
    assert demo.attribution_ok(body, records=("RF-1001",)) is False


def test_d2_has_no_record_to_name_and_still_fails_on_asserted_new_records():
    assert demo.attribution_ok("由新增订单带来") is False
    assert demo.attribution_ok("确定是新增订单，之后再补充说明") is False
    assert demo.attribution_ok("金额变化，原因未知") is True


def test_the_real_model_d2_is_a_known_issue_and_others_are_not():
    assert list(demo.KNOWN_ISSUES) == ["D2"]


@pytest.fixture
def run_demo(tmp_path, monkeypatch, capsys):
    config = demo.ModelConfig(provider="openai", model="scripted")
    monkeypatch.setattr(demo.ModelConfig, "from_env", classmethod(lambda cls: config))

    def run(case, steps, *options):
        model = ScriptedModelAdapter(steps)
        monkeypatch.setattr(demo, "create_adapter", lambda _: model)
        code = demo.main(["--case", case, "--out", str(tmp_path), *options])
        return code, json.loads(capsys.readouterr().out)

    return run


def watch_steps(*, body=None, silent=False):
    steps = []
    script = SimpleNamespace(clock=lambda: demo.T0, observations=[], decisions=[],
                             enqueue=lambda _, *calls: steps.extend(calls))
    c6.analysis_decision(script, "", silent=silent, body=body)
    return steps


def march_steps(tmp_path):
    return c6.analysis_script(tmp_path / "dataset" / "orders.duckdb", demo.QUESTION)


def test_d2_correct_recompute_with_silent_watch_fails(tmp_path, run_demo):
    code, verdict = run_demo("D2", march_steps(tmp_path) + watch_steps(silent=True))

    observation = json.loads((tmp_path / "observation.json").read_text(encoding="utf-8"))
    threshold = observation["recompute"]["threshold"]
    assert (threshold["old"], threshold["new"]) == (219912.81, 232944.31)
    decision = json.loads((tmp_path / "decision.json").read_text(encoding="utf-8"))
    assert decision["decision"] == "silent"
    assert json.loads((tmp_path / "inbox.json").read_text(encoding="utf-8")) == []
    assert (code, verdict["matched"], verdict["known_issue"]) == (1, False, False)
    assert "- result: FAIL\n" in (tmp_path / "summary.md").read_text(encoding="utf-8")


@pytest.fixture
def uncorrected_march(tmp_path, monkeypatch):
    monkeypatch.setattr(c6, "REVENUE_SQL",
                        "SELECT round(sum(quantity * unit_price), 2) AS revenue "
                        "FROM {items} JOIN {orders} o USING (order_id) "
                        "WHERE o.status='completed' AND o.order_date LIKE '{month}'")
    return march_steps(tmp_path)


def test_d2_written_baseline_missing_the_deduplicated_value_is_known(tmp_path, run_demo, uncorrected_march):
    code, verdict = run_demo("D2", uncorrected_march)

    baseline = json.loads((tmp_path / "baseline.json").read_text(encoding="utf-8"))
    assert baseline["queries"][1]["values"] == [["221417.69"]]
    assert (code, verdict["matched"], verdict["known_issue"]) == (0, False, True)
    assert "FAIL (known issue:" in (tmp_path / "summary.md").read_text(encoding="utf-8")


def test_d2_strict_gate_rejects_the_known_issue(run_demo, uncorrected_march):
    code, verdict = run_demo("D2", uncorrected_march, "--strict")
    assert (code, verdict["matched"], verdict["known_issue"]) == (1, False, True)


def test_d2_main_failure_without_a_baseline_is_not_known(tmp_path, run_demo):
    code, verdict = run_demo("D2", march_steps(tmp_path), "--max-model-calls", "1")

    assert not (tmp_path / "baseline.json").exists()
    assert (code, verdict["matched"], verdict["known_issue"]) == (1, False, False)


def test_d2_accepts_grouped_amounts(tmp_path, run_demo):
    steps = march_steps(tmp_path) + watch_steps(body="销售额由 219,912.81 增至 232,944.31，原因待核。")
    code, verdict = run_demo("D2", steps)

    assert (code, verdict["matched"], verdict["known_issue"]) == (0, True, False)


def refund_steps(tmp_path):
    def write_report(ctx):
        ref, values = c6.query_results(ctx)[0]
        report = (f"## Question\n{demo.BLIND_QUESTION}\n\n## Answer\n退款总金额为 {values[0]}。"
                  f"\n\n## Evidence\n- query_ref: {ref}\n")
        return tool_step(("artifacts.write", {"name": "analysis", "content": report}))

    def submit(ctx):
        return result_step("回答完成", {"analysis": c6.written(ctx)}, [c6.query_results(ctx)[0][0]])

    return [
        tool_step(("data.connect", {"path": str(tmp_path / "blind" / "refunds.duckdb")})),
        tool_step(("data.query", {"sql": "SELECT round(sum(refund_amount), 2) AS total FROM refunds "
                                        "WHERE status='completed' AND refund_date LIKE '2025-04%'"})),
        write_report,
        submit,
    ]


@pytest.mark.parametrize(("amounts", "matched"), [
    ("10,892.8 → 12,012.30", True),
    ("10892.89 → 12012.39", False),
])
def test_b3_matches_complete_amounts_in_the_notice(tmp_path, run_demo, amounts, matched):
    steps = refund_steps(tmp_path) + watch_steps(body=f"退款总金额 {amounts}，原因待核。")
    code, verdict = run_demo("B3", steps)

    inbox = json.loads((tmp_path / "inbox.json").read_text(encoding="utf-8"))
    assert len(inbox) == 1  # The notice reached delivery, so the demo's amount rule decides.
    assert (code, verdict["matched"], verdict["known_issue"]) == (0 if matched else 1, matched, False)
