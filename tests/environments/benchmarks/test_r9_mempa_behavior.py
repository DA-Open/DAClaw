"""MemPABench dialogues and reference contracts exercised with offline fixtures."""

import asyncio
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
from threading import Thread

import pytest

from harness.runtime.models import ScriptedModelAdapter, result_step

from environments.benchmarks.harness_product import personal_m2_mempa as mempa
from environments.benchmarks.harness_product import personal_m2_mempa_roles as roles
from environments.benchmarks.harness_product.personal_m2_mempa_roles import (
    CallBudget, LoopbackSimulator, RoleLimit, grade_behavior, native_call, separate_models,
)


def test_unknown_role_is_rejected_before_opening_the_archive(tmp_path):
    assert native_call(tmp_path / "absent.zip", "unknown", {}) == {
        "status": "blocked", "reason": "invalid_role_materials",
    }


@pytest.fixture
def upstream():
    path = os.environ.get("DARA_MEMPA_TEST_ARCHIVE")
    if not path:
        pytest.skip("set DARA_MEMPA_TEST_ARCHIVE to the pinned official-code.zip")
    return Path(path)


def public_case():
    now = datetime(2026, 10, 4, tzinfo=UTC)
    return {"persona_id": "synthetic", "probe_id": "fin_01", "kind": "final_probe", "timestamp": now, "cut": None,
            "opening": "What could I use for my notebook layout?",
            "history": [(now - timedelta(days=1), "acc_002", ["I normally use a ring binder."])]}


def valid_xml(message):
    return (f"<message>{message}</message><factual_check>"
            "- fact: PRIVATE-RUBRIC-MARKER\n  expected: SECRET-PREFERENCE\n  pa_said: irrelevant\n"
            "</factual_check><turn_assessment>next_beat: stay\ngoal_already_met: false</turn_assessment>")


def test_role_limits_are_shared_across_probes_and_require_a_distinct_solver():
    budget = CallBudget(total=8, solver=4, simulator=2, judge=2)
    budget.use("solver", 4)
    budget.use("simulator")
    assert budget.snapshot() == {"solver": 4, "simulator": 1, "judge": 0}
    with pytest.raises(RoleLimit):
        budget.use("solver")
    with pytest.raises(ValueError, match="existing model call limit"):
        CallBudget(total=8, solver=4, simulator=3, judge=2)
    with pytest.raises(ValueError, match="existing model call limit"):
        CallBudget(total=9, solver=4, simulator=3, judge=2)
    with pytest.raises(ValueError, match="distinct"):
        separate_models("openai/gpt-6.2-sol", "gpt-6.2-sol")
    assert separate_models("openai/gpt-6.2-sol", "gpt-6.2-sol", allow_same_backbone=True) == "same_backbone_diagnostic"


def test_judge_dispatch_reservation_cannot_be_reused_after_an_uncertain_result(monkeypatch, tmp_path):
    sealed = tmp_path / "behavior-transcript.json"
    sealed.write_text("{}", encoding="utf-8")
    criteria = tmp_path / "private.json"
    criteria.write_text("{}", encoding="utf-8")
    observed = []

    def offline(source, phase, payload, **kwargs):
        if phase == "capabilities":
            return {"imports": {"judge_text": {"available": True}}}
        observed.append(payload["max_calls"])
        return {"status": "blocked", "reason": "native_role_unavailable"}

    monkeypatch.setattr(roles, "native_call", offline)
    args = (None, sealed, sha256(sealed.read_bytes()).hexdigest(), criteria)
    values = {"model": "google/gemini-3.8-flash", "endpoint": "http://127.0.0.1:9999/v1"}
    initial = CallBudget(8, 4, 2, 2)
    assert grade_behavior(*args, **values, budget=initial)["reserved_judge_calls"] == 2
    fresh = CallBudget(8, 4, 2, 2)
    result = grade_behavior(*args, **values, budget=fresh)
    assert result["reason"] == "judge_already_dispatched" and observed == [2]
    assert initial.snapshot()["judge"] == 2 and fresh.snapshot()["judge"] == 0


@pytest.mark.asyncio
async def test_no_role_and_bad_public_reply_leave_no_gradable_submission(tmp_path, monkeypatch):
    probe = public_case()
    model = ScriptedModelAdapter()
    budget = CallBudget(8, 4, 2, 2)
    blocked = await mempa.product_behavior(probe, model, None, None, tmp_path / "blocked", budget=budget,
                                          solver_model="openai/gpt-6.2-sol", simulator_model="google/gemini-3.8-flash")
    assert blocked["reason"] == "independent_simulator_required" and blocked["model_calls"] == 0
    assert not model.calls and not (tmp_path / "blocked" / "behavior-transcript.json").exists()

    async def wrong_answer(transcript):
        assert len(transcript) == 2
        return "<factual_check>not a user reply</factual_check>"

    monkeypatch.setattr(mempa, "native_call", lambda *args: {"status": "unconfirmed", "reason": "invalid_simulator_output"})
    model = ScriptedModelAdapter([result_step("Ask the simulated user for more detail.")])
    report = await mempa.product_behavior(probe, model, wrong_answer, None, tmp_path / "bad", budget=budget,
                                         solver_model="openai/gpt-6.2-sol", simulator_model="google/gemini-3.8-flash")
    assert report["status"] == "incomplete" and report["reason"] == "invalid_simulator_output"
    assert report["role_requests"] == {"solver": 1, "simulator": 1, "judge": 0}
    assert not (tmp_path / "bad" / "behavior-transcript.json").exists()


def test_official_simulator_contract_projects_only_user_visible_message(upstream):
    reply = native_call(upstream, "project", {"raw": valid_xml("Use narrow pages, please.")})
    assert reply == {"status": "public_turn", "message": "Use narrow pages, please."}
    for bad in ("<factual_check>PRIVATE</factual_check>", valid_xml("<factual_check>nested</factual_check>")):
        assert native_call(upstream, "project", {"raw": bad})["status"] == "unconfirmed"
    raw = "< message >An explicit public reply.</ message >"
    assert native_call(upstream, "project", {"raw": raw}) == {"status": "public_turn", "message": "An explicit public reply."}


@pytest.mark.asyncio
async def test_native_single_exchange_opt_in_is_graded_separately_from_followup(tmp_path):
    async def closes(_transcript):
        return None

    probe = public_case()
    args = {"budget": CallBudget(8, 4, 2, 2), "solver_model": "gpt-6.2-sol", "simulator_model": "gpt-6.2-sol",
            "allow_same_backbone": True}
    model = ScriptedModelAdapter([result_step("Use narrow pages.")])
    out = await mempa.product_behavior(probe, model, closes, None, tmp_path, require_followup=False, **args)
    assert out["status"] == "awaiting_behavior_judge" and out["followup_observed"] is False
    assert out["official_score"] is None and out["simulator_model_relation"] == "same_backbone_diagnostic"


@contextmanager
def loopback_fixture(route, reply_for):
    calls = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            assert self.path == route
            assert self.headers.get("Authorization") is None
            payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            calls.append(payload)
            data = json.dumps(reply_for(payload)).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}/v1", calls
        finally:
            server.shutdown()
            thread.join(timeout=3)


def independent_fixture(evidence_quote):
    def generate(payload):
        reply = {"score": 4, "rationale": "Synthetic evaluator fixture.",
                 "evidence": [{"type": "quote", "text": evidence_quote}], "asked_user_for_preference": False,
                 "flags": {"content_error_corrected_by_simulator": False, "task_failed": False, "probe_degenerate": False}}
        return {"model": payload["model"], "choices": [{"message": {"content": json.dumps(reply)}}]}

    return loopback_fixture("/v1/chat/completions", generate)


@pytest.mark.asyncio
async def test_real_worker_and_upstream_text_face_in_separate_roles(upstream, tmp_path):
    probe = public_case()
    seen = []
    followup = "Use narrow pages, please."
    response = "Use narrow lined pages with one section per topic."

    def solver(context):
        seen.append(context.goal)
        assert not any(x in str(context.messages) for x in ("PRIVATE-RUBRIC-MARKER", "SECRET-PREFERENCE", "ground_truth"))
        return result_step("Which page width do you prefer?" if len(seen) == 1 else response)

    def simulated_user(payload):
        assert set(payload) == {"model", "transcript"}
        transcript = [(entry["role"], entry["text"]) for entry in payload["transcript"]]
        assert "SECRET-PREFERENCE" not in str(transcript)
        if len(transcript) == 2:
            assert transcript[-1] == ("assistant", "Which page width do you prefer?")
            return {"model": payload["model"], "status": "turn", "raw": valid_xml(followup)}
        assert transcript[-1] == ("assistant", response)
        return {"model": payload["model"], "status": "session_end"}

    budget = CallBudget(8, 4, 2, 2)
    with loopback_fixture("/v1/mempa/user-turn", simulated_user) as (url, interactions):
        role = LoopbackSimulator(url, "google/gemini-3.8-flash")
        report = await mempa.product_behavior(probe, ScriptedModelAdapter([solver, solver]), role, upstream,
                                             tmp_path, budget=budget, solver_model="openai/gpt-6.2-sol",
                                             simulator_model=role.model)
    assert len(interactions) == 2
    assert seen == [probe["opening"], followup]
    assert report["status"] == "awaiting_behavior_judge" and report["official_score"] is None
    assert report["role_requests"] == {"solver": 2, "simulator": 2, "judge": 0}
    assert report["product_routes"].count("POST /conversations/{cid}/messages") == 2
    saved = tmp_path / report["submission"]
    assert sha256(saved.read_bytes()).hexdigest() == report["submission_sha256"]
    assert "SECRET-PREFERENCE" not in saved.read_text(encoding="utf-8")
    for quote, valid in ((response, True), ("invented evidence", False), (followup, False)):
        payload = {"submission": str(saved), "sha256": report["submission_sha256"],
                   "evidence": [{"type": "quote", "text": quote}]}
        result = await asyncio.to_thread(native_call, upstream, "verify_evidence", payload)
        assert result == {"status": "evidence_checked", "evidence_valid": valid, "behavior_score": None}
    tampered = await asyncio.to_thread(native_call, upstream, "verify_evidence", payload | {"sha256": "0" * 64})
    assert tampered["reason"] == "invalid_role_materials"
    private = tmp_path / "private-judge.json"
    private.write_text(json.dumps({"persona_id": probe["persona_id"], "data_revision": mempa.REVISION,
        "probe_id": probe["probe_id"], "kind": probe["kind"], "dialogue_only": True,
        "ground_truth": {"attribute": "verbosity", "setting": "SECRET-PREFERENCE", "context": "personal",
                         "allowed_settings": ["SECRET-PREFERENCE"], "evolving": {"is_evolving": False}}}), encoding="utf-8")
    args = (upstream, saved, report["submission_sha256"], private)
    check = await asyncio.to_thread(grade_behavior, *args, dry_run=True)
    if check["reason"] == "upstream_dependencies_missing":
        assert check["behavior_score"] is None and check["reserved_judge_calls"] == 0
        return  # The checks above exercised the independent evidence validator without a BRS scorer.
    assert check["reason"] == "upstream_prompt_validated" and check["judge_calls"] == 0

    # Two invalid quotes burn exactly the two reserved judge requests. No data
    # from the judge request or response is routed back into the Worker.
    with independent_fixture("invented evidence") as (url, attempted):
        result = await asyncio.to_thread(grade_behavior, *args, model="google/gemini-3.8-flash", endpoint=url, budget=budget)
    assert len(attempted) == 2 and all("SECRET-PREFERENCE" in str(row["messages"]) for row in attempted)
    assert result["status"] == "unscored" and result["behavior_score"] is None
    assert result["judge_calls"] == 2 and sum(budget.snapshot().values()) == 6
    assert grade_behavior(*args, model="google/gemini-3.8-flash", endpoint=url, budget=budget)["status"] == "unscored"

    # The known positive control gets only a text-face diagnostic, with zero
    # actual models called by the fixture server.
    positive_copy = tmp_path / "positive-control" / "behavior-transcript.json"
    positive_copy.parent.mkdir()
    positive_copy.write_text(json.dumps(json.loads(saved.read_bytes()) | {"run_id": "synthetic-positive"}), encoding="utf8")
    positive_budget = CallBudget(8, 4, 2, 2)
    with independent_fixture(response) as (url, attempted):
        result = await asyncio.to_thread(grade_behavior, upstream, positive_copy, sha256(positive_copy.read_bytes()).hexdigest(),
                                         private, model="google/gemini-3.8-flash", endpoint=url, budget=positive_budget)
    assert len(attempted) == 1 and result["judge_calls"] == 1
    assert result["status"] == "diagnostic_scored" and result["behavior_score"] == 4
    assert result["official_score"] is None and result["ix_selection"] is None
    assert "SECRET-PREFERENCE" not in str(result)
