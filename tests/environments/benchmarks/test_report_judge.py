import json
from hashlib import sha256

import pytest

from environments.benchmarks.harness_product import report_judge as judge


def test_report_must_match_verified_trial(tmp_path):
    report = tmp_path / "sample" / "product" / "report.md"
    report.parent.mkdir(parents=True)
    report.write_bytes(b"evaluated report")
    sample = dict(suite=judge.SUITE, task=judge.CASE, verified=True, evidence="product/report.md",
                  submission_sha256=sha256(report.read_bytes()).hexdigest())
    (tmp_path / "sample.json").write_text(json.dumps(sample))
    assert judge.submission(tmp_path) == ("evaluated report", sample["submission_sha256"])
    report.write_bytes(b"changed report")
    with pytest.raises(ValueError, match="unbound"):
        judge.submission(tmp_path)


def test_rubric_reconciles_section_totals_and_caps():
    limits = {"Criterion 1.1": 4, "Criterion 1.2": 2}
    section = {"Criterion 1.1": {"score": 3}, "Criterion 1.2": {"score": 1}, "total_score": 4}
    result = {"Requirement 1": section, "total_score": 4}
    assert judge.rubric_score(result, limits) == 4
    for scores in [(1, 3), (4, 1), (3, True)]:
        section["Criterion 1.1"]["score"], section["Criterion 1.2"]["score"] = scores
        with pytest.raises(ValueError):
            judge.rubric_score(result, limits)


def test_comparison_requires_every_reference_and_bounded_scores():
    comparisons = [{"Readability": {"score": score}, "Analytical Depth": {"score": -9}}
                   for score in [-4, -3, 3, 4, 8]]
    scores = judge.compare_scores(comparisons)
    assert scores["Readability"]["normalized"] == 0.2
    assert scores["Analytical Depth"]["normalized"] == 0
    with pytest.raises(ValueError):
        judge.compare_scores(comparisons[1:])
    comparisons[0]["Readability"]["score"] = 11
    with pytest.raises(ValueError):
        judge.compare_scores(comparisons)
