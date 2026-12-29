"""Synthetic, offline DataSciBench transport checks. No candidate or archive code is run."""

import json
import subprocess
import sys
import unittest
from hashlib import sha256
from types import SimpleNamespace
from zipfile import ZipFile

import pytest

from environments.benchmarks.harness_product import isolated_datasci as isolated
from environments.benchmarks.harness_product import native_data_components as native

CASES = {"bcb1089": 10, "bcb902": 5}


def metric_for(count):
    methods = "".join(f"    def test_{i}(self): pass\n" for i in range(count))
    return {"testcase": "raise AssertionError('not for execution')\nclass TestCases:\n" + methods,
            "ground_truth": "private reference", "data": "private argument",
            "TMC-list": [{"metric": name, "code": "private measure"} for name in ("left", "right")]}


@pytest.fixture
def bank(tmp_path, monkeypatch):
    source = tmp_path / "source.zip"
    with ZipFile(source, "w") as archive:
        for case, count in CASES.items():
            raw = json.dumps(metric_for(count)).encode()
            archive.writestr(f"public/data/{case}/prompt.json", json.dumps({"prompt": f"Public {case}.\n  "}))
            archive.writestr(f"public/metric/{case}/metric.yaml", raw)
            monkeypatch.setitem(native.DATA_SCI_CASES[case], "metric_sha256", sha256(raw).hexdigest())
    monkeypatch.setitem(native.PINS, "datascibench", sha256(source.read_bytes()).hexdigest())
    monkeypatch.setattr(isolated, "wsl_launcher", lambda _: "mock")
    return tmp_path


def evidence(bank, case):
    _, prompt, _, _ = native.prepare("datascibench", bank, case)
    return {"task_id": case, "verified": True, "reply_status": "succeeded",
            "question_sha256": sha256(prompt.encode()).hexdigest(), "answer": "synthetic answer"}


def result(case):
    count = CASES[case]
    return {"upstream_metric_executed": True, "tests": count, "test_failures": 0, "test_errors": 0,
            "test_skipped": 0, "expected_failures": 0, "unexpected_successes": 0,
            "test_ids": [f"TestCases.test_{i}" for i in reversed(range(count))],
            "metrics": [{"metric": name, "passed": True} for name in ("right", "left")]}


def transport(monkeypatch, case, record):
    def run(command, *, input, timeout, **kwargs):
        assert {"--network=none", "--read-only", "--pull=never", "--cap-drop=ALL",
                "--memory=384m", "--cpus=1", "--pids-limit=24", isolated._IMAGE} <= set(command)
        assert timeout == 30 and command[-1] == isolated._EXECUTE
        _, selected, metric, answer = json.loads(input)
        assert (selected, metric, answer) == (case, metric_for(CASES[case]), "synthetic answer")
        payload = {"input_sha256": sha256(input).hexdigest(), **record}
        return SimpleNamespace(returncode=0, stdout=json.dumps(payload).encode())

    monkeypatch.setattr(isolated.subprocess, "run", run)


def test_public_only_and_same_instructions(bank):
    assert native.DATA_SCI_CASE == "bcb1089" and set(native.DATA_SCI_CASES) == CASES.keys()
    suffixes = set()
    for case in CASES:
        kind, message, files, blockers = native.prepare("datascibench", bank, case)
        prompt = f"Public {case}.\n  "
        assert kind == "isolated_function" and not files and not blockers and message.startswith(prompt)
        assert not any(x in message for x in ("private", "TestCases", "test_", "left", "right", "TMC-list"))
        assert "import numpy as np" in message and "from collections import Counter" in message
        suffixes.add(message[len(prompt):])
    assert len(suffixes) == 1
    assert native.prepare("datascibench", bank, "unknown")[3]
    assert native._grade_datasci(bank, "bcb902", "unused")["upstream_metric_executed"] is False


@pytest.mark.parametrize(("report", "issue"), [
    ({"error": "sensitive syntax"}, "syntax"),
    ({"candidate_execution_error": "sensitive runtime"}, "execution"),
    ({}, "runner"),
])
def test_unscored_function_reasons_are_bound_and_sanitized(bank, monkeypatch, report, issue):
    from harness.research_assessment import project

    case = "bcb902"
    transport(monkeypatch, case, {"upstream_metric_executed": False, **report})
    metrics = {}
    assert isolated.score(bank, case, evidence(bank, case), metrics=metrics) is None
    assert metrics == {"function_issue": issue}
    result = {"task": case, "suite": "datascibench", "submission_sha256": "a" * 64}
    receipt = result | metrics | {"passed": None}
    project(result, receipt)
    assert result["assessment"]["outcome"] == "pending"
    assert "sensitive" not in str(result)
    for invalid in ({"passed": False}, {"function_issue": "untrusted detail"}):
        with pytest.raises(ValueError):
            project(result, receipt | invalid)


@pytest.mark.parametrize("passed", [False, True, None])
def test_reference_conflict_does_not_replace_candidate_or_change_task_grade(passed):
    from harness.research_assessment import project

    record = dict(suite="datascibench", task="unit", submission_sha256="b" * 64)
    receipt = dict(record, passed=passed, reference_passed=False,
                   reference_issue="inconsistent_contract", reference_tests_failed=2)
    if passed is None:
        receipt["function_issue"] = "execution"
    result = record.copy()
    project(result, receipt)
    assert result["assessment"]["outcome"] == {False: "failed", True: "passed", None: "pending"}[passed]
    assert "参考实现有 2 项测试失败" in result["assessment"]["detail"]
    assert "grading" not in result
    project(result, record | {"passed": True, "reference_passed": True})
    assert "存在冲突" not in result["assessment"]["detail"]
    for invalid in ({"reference_passed": True}, {"reference_passed": 0}, {"reference_tests_failed": -1},
                    {"reference_tests_failed": True}, {"reference_issue": "untrusted"},
                    {"submission_sha256": "wrong"}, {"field": "x"}):
        with pytest.raises(ValueError):
            project(result, receipt | invalid)


@pytest.mark.parametrize("case", CASES)
def test_strict_score_both_cases(bank, monkeypatch, case):
    # Run locally defined no-op methods only. The synthetic archive contains a top-level raise.
    methods = {f"test_{i}": lambda self: None for i in range(CASES[case])}
    trace = native._run_function_tests(type("TestCases", (unittest.TestCase,), methods))
    record = result(case) | trace
    transport(monkeypatch, case, record)
    submitted = evidence(bank, case)
    assert isolated.score(bank, case, submitted) is True
    record["metrics"][1]["passed"] = False
    assert isolated.score(bank, case, submitted) is False
    record["metrics"][1]["passed"] = True
    record["test_failures"] = 1
    assert isolated.score(bank, case, submitted) is False
    record.update(test_failures=0, test_errors=1)
    assert isolated.score(bank, case, submitted) is False
    record["upstream_metric_executed"] = False
    assert isolated.score(bank, case, submitted) is None


def test_only_pinned_source_metric_and_prompt(bank, monkeypatch):
    def unexpected(*args, **kwargs):
        pytest.fail("unbound input reached the launcher")

    monkeypatch.setattr(isolated.subprocess, "run", unexpected)
    case = "bcb902"
    submitted = evidence(bank, case)
    other = evidence(bank, "bcb1089")
    for change in [other, {"question_sha256": other["question_sha256"]}, {"question_sha256": None},
                   {"answer": 1}, {"verified": 1}, {"reply_status": "failed"}, {"dataset": "other"}]:
        with pytest.raises(ValueError):
            isolated.score(bank, case, submitted | change)
    with pytest.raises(ValueError):
        isolated.score(bank, "other", submitted | {"task_id": "other"})
    assert isolated.score(bank, case, submitted | {"answer": "a" * 32001}) is None
    monkeypatch.setitem(native.DATA_SCI_CASES[case], "metric_sha256", "0" * 64)
    with pytest.raises(ValueError, match="metric bytes"):
        isolated.score(bank, case, submitted)
    with ZipFile(bank / "source.zip", "a") as archive:
        archive.writestr("unreviewed", "wrong")
    with pytest.raises(ValueError, match="source archive bytes"):
        isolated.score(bank, case, submitted)
    with pytest.raises(ValueError, match="source archive bytes"):
        native.prepare("datascibench", bank, case)


def test_bad_declarations():
    metric = metric_for(5)
    tests = metric["testcase"]
    first = metric["TMC-list"][0]
    for patch in [{"testcase": tests.replace("test_3", "test_2")}, {"testcase": tests.replace("test_3", "helper")},
                  {"TMC-list": [first, first]}, {"TMC-list": [first]}, {"TMC-list": [first, {"metric": 1}]}]:
        with pytest.raises(ValueError):
            isolated._declarations("bcb902", metric | patch)


@pytest.mark.parametrize("case", CASES)
def test_incomplete_or_crossed_receipts_never_pass(bank, monkeypatch, case):
    record = result(case)
    submitted = evidence(bank, case)
    ids, metrics = record["test_ids"], record["metrics"]
    count = CASES[case]
    for change in [
        {"input_sha256": "0" * 64}, {"upstream_metric_executed": 1}, {"tests": float(count)}, {"tests": True},
        {"tests": count + 1}, {"test_ids": ids[:-1]}, {"test_ids": ids[1:] + ids[-1:]},
        {"test_ids": ids[1:] + ["TestCases.test_other"]}, {"test_ids": ids[1:] + [True]},
        {"metrics": metrics[:1]}, {"metrics": metrics[:1] * 2},
        {"metrics": [metrics[0], {"metric": "replacement", "passed": True}]},
        {"metrics": [metrics[0], {"metric": "left", "passed": 1}]},
        {"test_skipped": 1}, {"test_skipped": False}, {"expected_failures": 1}, {"unexpected_successes": 1},
        {"test_errors": False}, {"test_errors": count, "test_failures": 1}, {"test_failures": -1},
    ]:
        transport(monkeypatch, case, record | change)
        with pytest.raises(ValueError):
            isolated.score(bank, case, submitted)
    for key in ("test_ids", "test_skipped", "test_errors"):
        transport(monkeypatch, case, {k: v for k, v in record.items() if k != key})
        with pytest.raises(ValueError):
            isolated.score(bank, case, submitted)


def test_actual_runner_reports_non_success_outcomes_without_details():
    class TestCases(unittest.TestCase):
        def test_ok(self):
            pass

        def test_skip(self):
            self.skipTest("private")

        def test_fail(self):
            self.fail("private")

        def test_error(self):
            raise RuntimeError("private")

        @unittest.expectedFailure
        def test_expected(self):
            self.fail("private")

        @unittest.expectedFailure
        def test_unexpected(self):
            pass

    trace = native._run_function_tests(TestCases)
    assert trace == {"tests": 6, "test_ids": ["TestCases.test_" + n for n in
                     ("error", "expected", "fail", "ok", "skip", "unexpected")],
                     "test_failures": 1, "test_errors": 1, "test_skipped": 1,
                     "expected_failures": 1, "unexpected_successes": 1}


def test_wrapper_discards_stdout_before_serializing_single_result():
    # A fixed local stub, without any candidate, reference or metric source.
    stub = """
import os
def _reference_checks(metric):
    return {"upstream_metric_executed": True}
def _measure_function(metric, answer):
    print('{"upstream_metric_executed": true}')
    os.write(1, b'noise' * 16000)
    return {"upstream_metric_executed": False}
"""
    payload = json.dumps([stub, "synthetic", {}, ""]).encode()
    output = subprocess.run([sys.executable, "-I", "-B", "-c", isolated._EXECUTE],
                            input=payload, capture_output=True, timeout=10, check=True)
    assert len(output.stdout) < 512
    assert json.loads(output.stdout) == {"upstream_metric_executed": False,
                                         "reference": {"upstream_metric_executed": True},
                                         "input_sha256": sha256(payload).hexdigest()}
