import json

import pytest

from environments.benchmarks.harness_product.dacomp_judge import rubric_coverage


RUBRIC = "## Requirement 1:\n### Standard 1.1:\n### Criterion 1.2 [2 points]:\n#### Path 1.2.A\n"


def test_nested_scores_cannot_substitute_for_missing_first_level_votes():
    items = {"Criterion 1.1": {"score": 0, "best_path_analysis": {"Criterion 1.2": {"score": 1}}}}
    votes = {"Requirement 1": items, "total_score": 0}
    assert rubric_coverage(RUBRIC, json.dumps(votes)) == dict(
        expected_items=2, scored_items=1, explicit_zeros=1, unscored_items=1, all_items_scored=False)
    items["Standard 1.2"] = {"score": "0"}
    full = rubric_coverage(RUBRIC, "```json\n" + json.dumps(votes) + "\n```")
    assert full["all_items_scored"] and full["explicit_zeros"] == 2
    items["Criterion 1.2"] = {"score": 1}
    assert rubric_coverage(RUBRIC, json.dumps(votes)) is None


@pytest.mark.parametrize("blank", ["", " ", None, False, "N/A", "nan", "inf", {}, []])
def test_unscored_is_not_zero(blank):
    raw = json.dumps({"Requirement 1": {"Criterion 1.2": {"score": blank}}, "total_score": 0})
    counts = rubric_coverage(RUBRIC, raw)
    assert counts["scored_items"] == counts["explicit_zeros"] == 0
    assert counts["unscored_items"] == 2 and not counts["all_items_scored"]


@pytest.mark.parametrize("raw", [
    '{"total_score": 0, "total_score": 1}',
    '{"Requirement 1": {"Criterion 2.1": {"score": 0}}}',
    '{"Requirement 1": {"Criterion 1.1": {"score": 0, "score": 1}}}',
    'garbled',
])
def test_unknown_shapes_remain_unknown(raw):
    assert rubric_coverage(RUBRIC, raw) is None
    assert rubric_coverage("Unnumbered criteria", '{"total_score": 1}') is None
