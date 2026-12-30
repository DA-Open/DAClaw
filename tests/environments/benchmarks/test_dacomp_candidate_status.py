"""A candidate, a verified product report and a sealed DAComp submission are different observations."""
import json

import pytest

from environments.benchmarks.harness_product import dacomp_official as official
from environments.benchmarks.harness_product.dacomp_diagnostics import terminal_status
from environments.benchmarks.harness_product.dacomp_trajectory import DACompCase
from environments.benchmarks.harness_product.inputs import Case
from environments.benchmarks.harness_product.product import run_case
from harness.runtime.models import result_step


async def _scripted_trial(root, case_cls=DACompCase):
    case = Case(official.SUITE, "dacomp-123", "Report confirmed seats for 2030-04.",
                data=(("ledger.csv", b"seats\n2\n7\n"),))
    trial = root / "solve"
    trial.mkdir()
    result = await run_case(case, trial / "product", max_calls=4, retries=0, url=None, model_name="fixture",
                            token_budget=100_000, case_cls=case_cls)
    assert not result.get("runner_error")
    official.save(trial / "run.json", dict(result, suite=official.SUITE, case=case.id))
    snapshot, = (root / "solve.private-diagnostics").glob("*.json")
    return case, trial, official.read(snapshot)


@pytest.mark.asyncio
async def test_attempt_without_report_is_not_a_submission_even_in_legacy_snapshot(tmp_path):
    class MissingReport(DACompCase):
        def script(self, steps):
            super().script([*steps[:3], result_step("Finished.")])

    case, trial, snapshot = await _scripted_trial(tmp_path, MissingReport)
    assert snapshot["turns"][-1]["submitted"] is None
    state = snapshot["terminal"]
    assert state["candidate_attempted"] and state["final_verdict"]
    assert not state["verification_passed"] and state["verified_result_ref"] is None
    assert state["submission_sealed"] is state["submitted"] is False
    legacy = {key: state[key] for key in ("status", "error", "final_verdict")}
    snapshot["terminal"] = dict(legacy, submitted=True)
    original = json.dumps(snapshot)
    assert terminal_status(snapshot)["candidate_attempted"] and not terminal_status(snapshot)["submitted"]
    checked = terminal_status(snapshot, case=case, trial=trial)
    assert checked["legacy_submitted"] and checked["candidate_attempted"]
    assert checked["verification_passed"] is checked["submission_sealed"] is checked["submitted"] is False
    assert json.dumps(snapshot) == original


@pytest.mark.asyncio
async def test_seal_requires_independent_receipt_checked_against_verified_report(tmp_path):
    case, trial, snapshot = await _scripted_trial(tmp_path)
    state = snapshot["terminal"]
    assert state["candidate_attempted"] and state["verification_passed"]
    assert state["verified_result_ref"] == snapshot["turns"][-1]["submitted"]
    assert state["submission_sealed"] is state["submitted"] is None
    assert terminal_status(snapshot, trial=trial, case=case)["submission_sealed"] is False
    official.export(case, trial)
    assert terminal_status(snapshot, trial=trial)["submission_sealed"] is None
    checked = terminal_status(snapshot, trial=trial, case=case)
    assert checked["submitted"] is checked["submission_sealed"] is True
    with pytest.raises(ValueError, match="diagnostic task"):
        terminal_status(dict(snapshot, task="different"), trial=trial, case=case)
    (trial / "submission" / case.id / f"{case.id}.md").write_text("changed", encoding="utf8")
    with pytest.raises(ValueError, match="digest mismatch"):
        terminal_status(snapshot, trial=trial, case=case)


def test_task_success_without_matching_verification_does_not_authorize_a_seal(tmp_path):
    task = dict(id="t", status="succeeded", error=None, result_ref="current",
                steps=[dict(type="model_call", step_kind="candidate_result")],
                verification=[dict(status="passed", result_ref="different")])
    official.save(tmp_path / "run.json", dict(suite=official.SUITE, case="dacomp-123", tasks=[task]))
    (tmp_path / "submission").mkdir()
    snapshot = dict(task="t", terminal=dict(status="succeeded", submitted=True, final_verdict=True))
    checked = terminal_status(snapshot, trial=tmp_path)
    assert checked["candidate_attempted"] and not checked["verification_passed"]
    assert checked["submission_sealed"] is False
