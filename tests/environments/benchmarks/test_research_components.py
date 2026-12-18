"""The formal catalog must distinguish an unavailable grade from a failed check."""
import pytest

from environments.benchmarks.harness_product.isolated_datasci import _verdict, score
from harness.research_assessment import project
from harness.research_evaluation_formal import _receipt


def test_no_function_execution_when_disabled(monkeypatch, tmp_path):
    monkeypatch.delenv("DARA_EVAL_DATASCI_RUNTIME", raising=False)
    assert score(tmp_path, "case", {}) is None


def test_both_task_metrics_and_tests_are_required():
    record = dict(upstream_metric_executed=True, tests=10, metrics=[{"passed": True}, {"passed": True}],
                  test_errors=0, test_failures=0)
    assert _verdict(record) is True
    assert _verdict(record | {"upstream_metric_executed": False}) is None
    assert _verdict(record | {"test_failures": 1}) is False
    with pytest.raises(ValueError):
        _verdict(record | {"tests": 9})
    record["metrics"][0]["passed"] = False
    assert _verdict(record) is False


@pytest.mark.parametrize("targets,passed", [([4, 4], True), ([1, 4], False), ([0, 4], False)])
def test_recall_cannot_promote_a_partial_persona_evaluation(targets, passed):
    result = _receipt("personamem-v3") | {"submission_sha256": "b"*64}
    report = {k: result[k] for k in ("suite", "task", "submission_sha256")}
    project(result, report | dict(targets=targets, passed=passed))
    assert result["grading"] == "ungraded"
    assert f"{targets[0]}/4" in result["assessment"]["detail"]
    for bad in ([1, 0], [True, 1], [5, 4], [-1, 4], [1, 2, 3]):
        with pytest.raises(ValueError):
            project(result, report | dict(targets=bad, passed=passed))
