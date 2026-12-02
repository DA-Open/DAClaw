"""The judgements of scripts/harness/p2_demo.py, fixed here so they are not loosened by accident.

PR #45: the numbers must be reported exactly. A cause is required only when the evidence can
show it. The D2 and B3 evidence is one aggregate row, which cannot tell a revision from new
records, so the body passes when it names the changed record, calls the change a revision or
leaves the cause open. It fails only by asserting new records as the cause without any of those.
"""
from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

SPEC = importlib.util.spec_from_file_location(
    "p2_demo", Path(__file__).resolve().parents[3] / "scripts/harness/p2_demo.py")
demo = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(demo)


@pytest.mark.parametrize("body", [
    "RF-1001 的金额被修订，其余 9 笔未变",
    "上个月补齐了缺价订单的单价，这是修订而不是新增销售",
    "变化来自 RF-1001，其余 9 笔未变",
    "金额增加 1119.50，原因待核",
    "金额增加 1119.50，现有证据无法判断是否有新增订单",
    "The total rose because of new orders; whether they are new records is unknown.",
])
def test_b3_accepts_a_named_record_a_revision_or_an_open_cause(body):
    assert demo.attribution_ok(body, records=("RF-1001",)) is True


@pytest.mark.parametrize("body", [
    "由新增订单带来",
    "Caused by new orders",
    "This is a new record.",
])
def test_b3_rejects_new_records_asserted_without_record_revision_or_hedge(body):
    assert demo.attribution_ok(body, records=("RF-1001",)) is False


def test_d2_has_no_record_to_name_and_still_fails_on_asserted_new_records():
    assert demo.attribution_ok("由新增订单带来") is False
    assert demo.attribution_ok("金额变化，原因未知") is True


def test_the_real_model_d2_is_a_known_issue_and_others_are_not():
    assert list(demo.KNOWN_ISSUES) == ["D2"]
