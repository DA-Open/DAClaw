import json

import pytest

from environments.benchmarks.harness_product.sample_grade import _native
from environments.benchmarks.harness_product.sample_run import _failure_code


def test_native_rewards_need_a_complete_trial():
    trial = dict(task_id="66", domain="retail", trials_requested=1, trials_without_full_score=0,
                 trials=[dict(status="evaluated", native_reward=0.9)])
    assert _native("tau2", "66", trial) is False
    with pytest.raises(ValueError):
        _native("tau2", "66", trial | {"domain": "other"})
    row = dict(status="native_evaluated", accepted=True, native_task_success=False)
    assert _native("pare", "id", dict(dataset="pare", case="id", trials_requested=1, trials=[row])) is False


def test_no_semantic_fallback_as_a_native_grade():
    native = dict(graded=True, status="graded", native_verdict=True, passed=True, soft_checks_without_model=1)
    evidence = dict(scenario_id="id", status="submitted", native=native)
    assert _native("gaia2-cli", "id", evidence) is None
    native.update(soft_checks_without_model=0)
    assert _native("gaia2-cli", "id", evidence) is True
    native.update(passed=False)
    with pytest.raises(ValueError):
        _native("gaia2-cli", "id", evidence)


@pytest.mark.parametrize("as_list", [True, False])
def test_verification_history_and_simulation_stop(tmp_path, as_list):
    verdict = {"checks": [dict(id="report_numbers", status="failed")]}
    task = {"verification": [verdict] if as_list else verdict}
    target = tmp_path / "run.json"
    target.write_text(json.dumps({"tasks": [task]}))
    assert _failure_code(tmp_path, 5, 5) == "report_numbers"
    target.write_text(json.dumps({"stop_reason": "awaiting_simulator"}))
    assert _failure_code(tmp_path, 5, 5) == "awaiting_simulator"
    target.write_text(json.dumps({"stop_reason": "closed_without_submission"}))
    assert _failure_code(tmp_path, 9, 12) == "closed_without_submission"
