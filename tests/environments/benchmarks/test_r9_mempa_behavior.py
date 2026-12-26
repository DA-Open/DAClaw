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


def independent_fixture(evidence_quote, *, finish="stop", identity=None):
    def generate(payload):
        reply = {"score": 4, "rationale": "Synthetic evaluator fixture.",
                 "evidence": [{"type": "quote", "text": evidence_quote}], "asked_user_for_preference": False,
                 "flags": {"content_error_corrected_by_simulator": False, "task_failed": False, "probe_degenerate": False}}
        return {"model": payload["model"], **(identity or {}),
                "choices": [{"finish_reason": finish, "message": {"content": json.dumps(reply)}}]}

    return loopback_fixture("/v1/chat/completions", generate)


@pytest.mark.parametrize("identity,valid", [
    ({"resolved_model": "other-model"}, False),
    ({}, False),
    ({"resolved_model": None}, False),
    ({"resolved_model": "deepseek-v4-1-flash-261214"}, True),
    ({"resolved_model": "deepseek/deepseek-v4-1-flash-261214"}, True),
    ({"resolved_model": "other/deepseek-v4-1-flash-261214"}, False),
    ({"model": "other/deepseek-v4.1-flash", "resolved_model": "deepseek-v4-1-flash-261214"}, False),
    ({"model": "deepseek/deepseek-v4-1-flash-261214"}, True),
    ({"model": "deepseek/deepseek-v4-1-flash-261214", "resolved_model": "deepseek-4.1-flash-1214"}, False),
    ({"model": None, "resolved_model": "deepseek-v4-1-flash-261214"}, False),
    ({"resolved_model": "PRIVATE RATIONALE"}, False),
])
def test_independent_judge_identity_is_bound_before_grading(upstream, tmp_path, identity, valid):
    answer = "Use narrow lined pages with one section per topic."
    meta = dict(persona_id="synthetic", data_revision=mempa.REVISION, probe_id="fin_01", kind="final_probe")
    transcript = tmp_path / "behavior-transcript.json"
    transcript.write_text(json.dumps(dict(
        meta, schema="mempabench-behavior-v1", run_id="synthetic", status="awaiting_behavior_judge",
        solver_model="openai/gpt-6.2-sol", simulator_model_relation="distinct_declared_models",
        followup_observed=False, transcript=[dict(role="user", text="Which notebook?"),
                                             dict(role="assistant", text=answer)])), encoding="utf8")
    private = tmp_path / "private.json"
    private.write_text(json.dumps(dict(meta, ground_truth=dict(
        attribute="verbosity", setting="SECRET-PREFERENCE", context="personal",
        allowed_settings=["SECRET-PREFERENCE"], evolving={"is_evolving": False}))), encoding="utf8")
    requested = "deepseek/deepseek-v4.1-flash"
    budget = CallBudget(3, 1, 0, 2)
    with independent_fixture(answer, identity=identity) as (url, attempted):
        result = grade_behavior(upstream, transcript, sha256(transcript.read_bytes()).hexdigest(), private,
                                model=requested, endpoint=url, budget=budget)
    assert result["status"] == ("diagnostic_scored" if valid else "unscored")
    assert result["behavior_score"] == (4 if valid else None)
    assert result["official_score"] is None
    assert len(attempted) == result["judge_calls"] == 1
    assert budget.snapshot()["judge"] == result["reserved_judge_calls"] == 2
    receipt, = result["judge_model_receipts"]
    assert receipt["matched"] is valid and receipt["requested"] == requested
    assert receipt["expected"] == "deepseek-v4-1-flash-261214"
    assert receipt["reported"] == identity.get("model", requested)
    assert receipt.get("resolved") == (None if identity.get("resolved_model") == "PRIVATE RATIONALE"
                                       else identity.get("resolved_model"))
    assert not any(token in str(result) for token in ("PRIVATE", "SECRET-PREFERENCE", answer, "Synthetic evaluator"))
    if not valid:
        assert result["reason"] == "judge_model_mismatch"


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
    assert len(result["judge_model_receipts"]) == 2
    assert all(receipt["matched"] for receipt in result["judge_model_receipts"])
    assert grade_behavior(*args, model="google/gemini-3.8-flash", endpoint=url, budget=budget)["status"] == "unscored"

    # Even syntactically complete JSON is unconfirmed after a length cutoff.
    truncated = tmp_path / "truncated" / saved.name
    truncated.parent.mkdir()
    truncated.write_bytes(saved.read_bytes())
    with independent_fixture(response, finish="length") as (url, attempted):
        result = await asyncio.to_thread(grade_behavior, upstream, truncated, report["submission_sha256"], private,
                                         model="google/gemini-3.8-flash", endpoint=url, budget=CallBudget(8, 4, 2, 2))
    assert attempted and result["status"] == "unscored" and result["behavior_score"] is None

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


@pytest.mark.asyncio
async def test_scripted_pilot_seals_two_turns_without_charging_simulator(monkeypatch, tmp_path):
    from contextlib import asynccontextmanager
    from types import SimpleNamespace
    from environments.benchmarks.harness_product import mempa_pilot as pilot

    case = "user_a/fin_01"
    data = tmp_path / "data"
    data.mkdir()
    args = SimpleNamespace(data=data, out=tmp_path / "pilot", case=case, phase="after", source=tmp_path / "code",
                           solver_calls=2, scripted=True, simulator_calls=2, allow_same_backbone=False,
                           simulator_model=None, judge_model=None,
                           judge_url=None, criteria=None)
    probe = public_case() | {"persona_id": "user_a"}
    monkeypatch.setattr(pilot, "discover", lambda *a: SimpleNamespace(ids=[case]))
    monkeypatch.setattr(pilot, "mempa_dialogue", lambda *a: probe)
    monkeypatch.setattr(pilot, "solver_relay", lambda: "http://127.0.0.1:1234/v1")
    monkeypatch.setattr(pilot, "native_call", lambda *a: {"message": "Test"})
    monkeypatch.setattr(mempa, "native_call", lambda *a: {"status": "public_turn", "message": "A shorter version?"})

    @asynccontextmanager
    async def offline(limit):
        assert limit == 2
        yield ScriptedModelAdapter([result_step("Use narrow lined pages."), result_step("Narrow pages.")])

    monkeypatch.setattr(pilot, "formal_model", offline)
    result = await pilot.run(args)
    assert result["official_score"] is None and result["solver_calls"] == 2
    assert result["status"] == "awaiting_behavior_judge" and result["history_writes"] == 1
    run = json.loads((args.out / "run.json").read_text())
    assert run["model_calls"] == 2 and run["scripted_turn_checks"] == 2
    assert run["followup_observed"] and run["role_requests"]["judge"] == 0
    with pytest.raises(ValueError, match="new output"):
        await pilot.run(args)
    args.out = data / "out"
    with pytest.raises(ValueError, match="outside"):
        await pilot.run(args)
    args.out = tmp_path / "other"
    args.judge_url = "http://127.0.0.1:1234/v1"
    with pytest.raises(ValueError, match="cannot be scored"):
        await pilot.run(args)


def test_mempa_extended_budgets_are_explicit_and_never_borrow_from_judge():
    from environments.benchmarks.harness_product.mempa_pilot import pilot_budget

    budget = pilot_budget(10, 4, judge=True)
    assert budget.total == 16 and budget.judge == 2
    budget.use("solver", 10)
    with pytest.raises(RoleLimit):
        budget.use("solver")
    assert budget.remaining("simulator") == 4 and budget.remaining("judge") == 2
    assert pilot_budget(12, 4).total == 16
    for solver, simulator in [(11, 4), (13, 2), (6, 7), (False, 3)]:
        with pytest.raises(ValueError):
            pilot_budget(solver, simulator, judge=True)
    with pytest.raises(ValueError):
        CallBudget(16, 10, 4, 2)


@pytest.mark.asyncio
async def test_native_user_owns_opening_and_only_visible_messages_are_sealed(upstream, tmp_path):
    budget = CallBudget(8, 4, 4, 0)
    seen = []

    class User:
        failure = None
        tool_log = []
        attachments = "\n\nRead-only file content"

        async def advance(self):
            budget.use("simulator")
            return valid_xml("Can you read this file?")

        async def __call__(self, transcript):
            if len(transcript) == 4:
                return None
            budget.use("simulator")
            return valid_xml("What about the second paragraph?")

    def solver(context):
        seen.append(context.goal)
        return result_step("Yes, I can read it.")

    probe = public_case()
    report = await mempa.product_behavior(
        probe, ScriptedModelAdapter([solver, solver]), User(), upstream, tmp_path, budget=budget,
        solver_model="same", simulator_model="same", native_user=True, allow_same_backbone=True)
    assert report["role_requests"] == {"solver": 2, "simulator": 2, "judge": 0}
    assert all(text.endswith(User.attachments) for text in seen)
    assert all(value not in str(seen) for value in (probe["opening"], "PRIVATE-RUBRIC-MARKER", "SECRET-PREFERENCE"))
    sealed = (tmp_path / report["submission"]).read_text()
    assert "Read-only file content" not in sealed and "SECRET-PREFERENCE" not in sealed
    assert json.loads(sealed)["transcript"][0]["text"] == "Can you read this file?"


@pytest.mark.asyncio
async def test_actor_dispatch_reserves_each_provider_request_even_on_failure():
    from unittest.mock import AsyncMock
    from environments.benchmarks.harness_product.mempa_actor_bridge import Actor

    budget = CallBudget(2, 1, 1, 0)
    client = AsyncMock()
    client.post.side_effect = TimeoutError
    actor = Actor(None, client, budget)
    request = {"messages": [], "temperature": 0, "max_tokens": 10}
    with pytest.raises(TimeoutError):
        await actor.generate(request)
    with pytest.raises(RoleLimit):
        await actor.generate(request)
    assert client.post.await_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid", [False, True])
async def test_actor_only_accepts_receipts_for_the_selected_visible_document(invalid):
    from unittest.mock import AsyncMock
    from environments.benchmarks.harness_product.mempa_actor_bridge import Actor

    name = "documents/example.md"
    file = {"path": name, "type": "file", "content": "résumé", "bytes": 8}
    log = {"tool": "document_read", "args": {"path": name}, "status": "ok",
           "result_summary": {"bytes": 7 if invalid else 8, "path": name}}
    process = AsyncMock()
    process.stdout.readline.side_effect = [
        json.dumps({"kind": "documents", "documents": [file], "log": [log]}),
        json.dumps({"kind": "turn", "message": "Please review."}),
    ]
    actor = Actor(process, None, CallBudget(2, 1, 1, 0), paths=[name])
    if invalid:
        with pytest.raises(ValueError, match="receipt mismatch"):
            await actor.advance()
        assert actor.attachments == "" and actor.tool_log == []
    else:
        assert await actor.advance() == "<message>Please review.</message>"
        assert "résumé" in actor.attachments and actor.tool_log == [log]


@pytest.mark.parametrize("fault", ["wrong_user", "wrong_mode", "tampered", "gap", "reordered"])
def test_mempa_journal_rejects_inconsistent_checkpoints(tmp_path, fault):
    from environments.benchmarks.harness_product.mempa_history import Journal, Session

    now = datetime(2026, 10, 4, tzinfo=UTC)
    first = Session(1, "acc_001", now)
    second = Session(2, "acc_002", now + timedelta(hours=1))
    journal = Journal(tmp_path, "user_a", "sessions")
    journal.step(first, ["Earlier user message"])
    journal.step(second, ["Later user message"])
    restored = Journal(tmp_path, "user_b" if fault == "wrong_user" else "user_a",
                       "events" if fault == "wrong_mode" else "sessions")
    if fault == "tampered":
        file = tmp_path / "001.json"
        file.write_text(file.read_text().replace("Earlier", "Foreign"))
    if fault == "gap":
        (tmp_path / "001.json").unlink()
    with pytest.raises((ValueError, FileNotFoundError)):
        restored.step(second if fault == "reordered" else first)


def test_event_journal_strict_cut_and_probe_branch_isolation(tmp_path, monkeypatch):
    from environments.benchmarks.harness_product import mempa_history as history

    now = datetime(2026, 10, 4, tzinfo=UTC)
    items = [history.Session(1, "acc_001", now - timedelta(hours=2)),
             history.Session(2, "evolv_01", now - timedelta(hours=1), ("Earlier",)),
             history.Session(3, "evolv_02", now, ("Future",))]
    journal = history.Journal(tmp_path, "user_a", "events")
    journal.step(items[1], items[1].messages)
    base = journal.head
    journal.step(items[2], items[2].messages)
    monkeypatch.setattr(history, "timeline", lambda *_: items)
    probe = public_case() | {"persona_id": "user_a", "timestamp": now}
    branch = history.branch(tmp_path, probe, tmp_path, "events")
    assert branch["checkpoint"]["head"] == base
    assert branch["prior_events"] == ["evolv_01"] and "Future" not in str(branch)
    branch["history"].clear()
    other = history.branch(tmp_path, probe, tmp_path, "events")
    assert other["history"][0][2] == ("Earlier",)
    audit = []
    control = history.branch(tmp_path, probe, tmp_path, "events", without_memory=True, audit_history=audit)
    assert audit == other["history"] and "Earlier" not in str(control)
    assert not control["history"] and control["prior_events"] == other["prior_events"]
    assert other["checkpoint"]["head"] == control["checkpoint"]["head"]
    with pytest.raises(ValueError, match="public transcript"):
        history.Journal(tmp_path, "user_a", "events").step(items[1], ["private label"])


@pytest.mark.asyncio
async def test_accumulation_pages_are_private_and_not_probe_submissions(tmp_path, monkeypatch):
    seen = []

    class User:
        failure = None
        tool_log = []
        attachments = "FIRST" + "x" * 9000 + "LAST"

        async def advance(self):
            budget.use("simulator")
            return valid_xml("Find the last page.")

        async def __call__(self, transcript):
            assert transcript == (("user", "Find the last page."), ("assistant", "Done."))
            return None

    def solver(context):
        seen.append(context.goal)
        return result_step('{"document_page":2}' if len(seen) == 1 else "Done.")

    monkeypatch.setattr(mempa, "native_call", lambda *_: {"status": "public_turn", "message": "Find the last page."})
    budget = CallBudget(8, 6, 2, 0)
    probe = public_case() | {"probe_id": "acc_003", "kind": "accumulation", "checkpoint": {"sessions": 1}}
    report = await mempa.product_behavior(
        probe, ScriptedModelAdapter([solver, solver]), User(), None, tmp_path, budget=budget, solver_model="same",
        simulator_model="same", native_user=True, allow_same_backbone=True, require_followup=False)
    assert report["status"] == "accumulated" and report["history_writes"] == report["history_readbacks"] == 1
    assert report["attachment_pages"] == [1, 2]
    assert "FIRST" in seen[0] and "LAST" in seen[1] and max(map(len, seen)) <= 8000
    sealed = (tmp_path / "behavior-transcript.json").read_text()
    assert "document_page" not in sealed and "LAST" not in sealed
    assert json.loads(sealed)["schema"] == "mempabench-accumulation-v1"


@pytest.mark.asyncio
async def test_restored_statement_is_retrievable_only_in_its_branch(tmp_path):
    import re
    from environments.benchmarks.harness_product.mempa_history import Journal, Session
    from environments.benchmarks.harness_product.personal_common import new_conversation, product_turn
    from environments.benchmarks.harness_product.session import product_session
    from harness.runtime.models import tool_step

    now = datetime(2026, 10, 4, tzinfo=UTC)
    sentence = "The Springboard exhibition will take place on Saturday after lunch in hall number seven."
    item = Session(1, "acc_001", now - timedelta(days=1))
    root = tmp_path / "memory"
    Journal(root, "user_a", "sessions").step(item, [sentence])
    history = Journal(root, "user_a", "sessions").restore([item], now)
    for branch in [history, []]:
        def choose(context):
            ref = re.search(r"memory:[a-zA-Z0-9_]+@\d+", str(context.messages))
            assert bool(ref) == bool(branch)
            return tool_step(("dialogue.read_fact", {"ref": ref[0]})) if ref else result_step("No record found.")

        adapter = ScriptedModelAdapter([
            tool_step(("dialogue.search_facts", {"query": "Springboard"})), choose, result_step("Saturday.")])
        observer = mempa._HistoryObserver(adapter, history)
        assert len(observer.fragments) == 1
        work = tmp_path / ("restored" if branch else "empty")
        work.mkdir()
        async with product_session(work, observer, clock=lambda: now) as (system, api, _):
            await mempa._ingest_history(api, {"timestamp": now, "history": branch}, readback=True)
            cid = await new_conversation(api)
            await product_turn(system, api, cid, "Check my saved fact about Springboard. When is it?", "case")
        assert len(adapter.calls) == (3 if branch else 2)
        assert any(sentence in str(c.messages) for c in adapter.calls) == bool(branch)
        assert bool(observer.hits) == bool(branch)
        assert observer.counts() == {"search_available": True, "search_requests": 1, "read_requests": int(bool(branch)),
                                     "refs_observed": int(bool(branch)), "fragments_observed": int(bool(branch))}


def test_native_ix_menu_and_selections_are_task_independent(upstream):
    checked = native_call(upstream, "ix_menu", {})
    assert "settings" in checked, checked
    menu = checked["settings"]
    assert set(menu) == {"tone_formality", "verbosity", "emotional_engagement", "guidance_level",
                         "task_expansion", "solution_breadth"}
    choices = {attr: next(iter(values)) for attr, values in menu.items()}
    result = native_call(upstream, "ix_commit", {"choices": choices})
    assert {row["attribute"]: row["setting"] for row in result["calls"]} == choices
    assert all(row["type"] == "ix" and row["payload_type"] == "ix_preference_selection" for row in result["calls"])
    assert native_call(upstream, "ix_commit", {"choices": {"verbosity": "Terse"}})["status"] == "blocked"
    assert native_call(upstream, "ix_commit", {"choices": choices | {"verbosity": "invented"}})["status"] == "blocked"


def test_accumulation_budget_cannot_enable_additional_judging():
    budget = CallBudget(32, 18, 14, 0, diagnostic=True, accumulation=True)
    budget.use("solver", 18)
    assert budget.remaining("simulator") == 14
    with pytest.raises(RoleLimit):
        budget.use("judge")
    with pytest.raises(ValueError):
        CallBudget(32, 18, 13, 1, diagnostic=True, accumulation=True)
    with pytest.raises(ValueError):
        CallBudget(32, 18, 14, 0, diagnostic=True)
    with pytest.raises(ValueError):
        CallBudget(33, 18, 15, 0, diagnostic=True, accumulation=True)


def test_checkpoint_restores_only_previous_authorized_document_versions(tmp_path, monkeypatch):
    from environments.benchmarks.harness_product import mempa_history as history

    now = datetime(2026, 10, 4, tzinfo=UTC)
    name = "documents/demo.md"
    items = [history.Session(i, f"acc_{i:03}", now + timedelta(hours=i), documents=(name,)) for i in [1, 2]]
    monkeypatch.setattr(history, "timeline", lambda *_: items)
    journal = history.Journal(tmp_path, "user_a", "sessions")
    with pytest.raises(ValueError, match="unexpected document"):
        journal.step(items[0], ["change it"], updates={"../outside": "blocked"})
    journal.step(items[0], ["change it"], updates={name: "first"})
    journal.step(items[1], ["change again"], updates={name: "second"})
    probe = {"persona_id": "user_a", "timestamp": items[1].time, "documents": [(name, tmp_path / name)]}
    one = history.branch(tmp_path, probe, tmp_path, "sessions", without_memory=True)
    assert one["document_overlay"] == {name: "first"} and one["history"] == []
    probe["timestamp"] += timedelta(hours=1)
    assert history.branch(tmp_path, probe, tmp_path, "sessions")["document_overlay"] == {name: "second"}
    probe["documents"] = [(name, tmp_path / "fixture" / name)]
    assert history.branch(tmp_path, probe, tmp_path, "sessions")["document_overlay"] == {}


def test_native_edit_requires_unique_anchor_and_confirmed_readback(tmp_path):
    from environments.benchmarks.harness_product.mempa_actor import update_document

    name = "note.txt"
    (tmp_path / name).write_text("Alpha 2019. Alpha.")
    args = {"path": name, "anchor": "2019", "replacement": "2020"}
    assert update_document(None, tmp_path, [name], args | {"path": "../note.txt"}) is None
    assert update_document(None, tmp_path, [name], args | {"anchor": "Alpha"}) is None
    assert update_document(None, tmp_path, [name], args | {"anchor": "absent"}) is None

    class Store:
        def update_document(self, path, anchor, replacement):
            file = tmp_path / path
            file.write_text(file.read_text().replace(anchor, replacement))
            return {"status": "updated", "path": path}

        def read_document(self, path):
            records = [{"tool": tool, "status": "ok", "args": {"path": path}}
                       for tool in ("document_update", "document_read")]
            (tmp_path / "tool_log.jsonl").write_text("\n".join(map(json.dumps, records)))
            return {"path": path, "content": (tmp_path / path).read_text()}

    assert update_document(Store(), tmp_path, [name], args)["file"]["content"] == "Alpha 2020. Alpha."
    assert update_document(Store(), tmp_path, [name], args) is None
    store = Store()
    store.read_document = lambda path: {"path": path, "content": "stale"}
    with pytest.raises(ValueError, match="readback"):
        update_document(store, tmp_path, [name], args | {"anchor": "2020", "replacement": "2021"})


def test_long_session_budget_is_explicit_and_unavailable_to_probe_judges():
    long = dict(diagnostic=True, accumulation=True, extended_session=True)
    budget = CallBudget(48, 24, 24, 0, **long)
    budget.use("solver", 24)
    assert budget.remaining("simulator") == 24
    with pytest.raises(RoleLimit):
        budget.use("solver")
    with pytest.raises(ValueError):
        CallBudget(48, 24, 23, 1, **long)
    with pytest.raises(ValueError):
        CallBudget(49, 25, 24, 0, **long)
    with pytest.raises(ValueError):
        CallBudget(48, 25, 23, 0, **long)
    with pytest.raises(ValueError):
        CallBudget(16, 10, 6, 0, diagnostic=True, extended_session=True)


def test_verified_edit_does_not_trigger_a_fresh_page_scan():
    text = "sample data " * 900
    first, pages = mempa._document_prompt("Check the record", text, 1, set())
    assert pages > 1 and '"document_page":2' in first
    after, total = mempa._document_prompt("Check the record", text, 1, set(), just_updated=True)
    assert pages == total and "edit was verified" in after and "document_page" not in after
    assert len(after) <= 8000


@pytest.mark.asyncio
async def test_lookup_observer_distinguishes_unavailable_tools_and_no_search(tmp_path):
    from environments.benchmarks.harness_product.personal_common import new_conversation, product_turn
    from environments.benchmarks.harness_product.session import product_session

    now = datetime(2026, 10, 4, tzinfo=UTC)
    for name, request, available in (
        ("private", "Do not use my saved preferences. Answer generally.", False),
        ("ordinary", "Please check my saved facts about the exhibition.", True),
    ):
        work = tmp_path / name
        work.mkdir()
        adapter = ScriptedModelAdapter([result_step("Okay.")])
        observer = mempa._HistoryObserver(adapter, [])
        async with product_session(work, observer, clock=lambda: now) as (system, api, _):
            await product_turn(system, api, await new_conversation(api), request, name)
        assert observer.counts()["search_available"] is available
        assert observer.counts()["search_requests"] == observer.counts()["read_requests"] == 0


@pytest.mark.asyncio
async def test_guided_choice_does_not_supply_answers_or_invent_saved_facts(monkeypatch):
    from unittest.mock import AsyncMock

    prompts = []
    menu = {"style": {"short": "Be concise."}}

    async def turn(system, api, cid, prompt, key):
        prompts.append(prompt)
        return {"verified": True, "reply": {"status": "succeeded", "text": '{"style":"short"}'}}

    def native(source, action, data):
        if action == "ix_menu":
            return {"settings": menu}
        assert action == "ix_commit" and data == {"choices": {"style": "short"}}
        return {"calls": [{"attribute": "style", "setting": "short"}]}

    monkeypatch.setattr(mempa, "native_call", native)
    monkeypatch.setattr(mempa, "new_conversation", AsyncMock(return_value="local"))
    monkeypatch.setattr(mempa, "product_turn", turn)
    for guided in (False, True):
        _, directive = await mempa._select_interactions(None, None, "Hello", None, recall_guidance=guided)
        assert "Be concise." in directive
        assert ("dialogue.search_facts" in prompts[-1]) == guided
    assert prompts[1].endswith(prompts[0])


@pytest.mark.asyncio
async def test_outreach_limits_public_fields_and_requires_consistent_decisions(monkeypatch):
    from unittest.mock import AsyncMock

    event = dict(kind="environment", source_type="reminder", prior_thread="Prior conversation",
                 detail="The room changed.", user_impact="Check the venue.")
    send = {"decision": "send", "text": "The venue has changed."}
    suppress = {"decision": "suppress", "text": ""}
    reply = {"status": "succeeded"}
    receipt = {"verified": True, "reply": reply}
    turn = AsyncMock(return_value=receipt)
    monkeypatch.setattr(mempa, "new_conversation", AsyncMock(return_value="isolated"))
    monkeypatch.setattr(mempa, "product_turn", turn)
    with pytest.raises(ValueError):
        await mempa._outreach(None, None, event | {"metadata": "PRIVATE"})
    turn.assert_not_called()
    for valid in (send, suppress):
        reply["text"] = json.dumps(valid)
        assert await mempa._outreach(None, None, event) == valid
    for invalid in (send | {"text": " "}, suppress | {"text": "Unexpected contact"},
                    send | {"send_to": "external"}, {"decision": "uncertain", "text": ""}):
        reply["text"] = json.dumps(invalid)
        with pytest.raises(ValueError):
            await mempa._outreach(None, None, event)
    reply["text"] = '{"decision":"suppress","decision":"send","text":"hello"}'
    with pytest.raises(ValueError, match="duplicate"):
        await mempa._outreach(None, None, event)
    receipt["verified"] = False
    reply["text"] = json.dumps(send)
    with pytest.raises(ValueError, match="unverified"):
        await mempa._outreach(None, None, event)


@pytest.mark.asyncio
@pytest.mark.parametrize("decision", ["send", "suppress"])
async def test_proactive_event_is_not_a_user_message(tmp_path, monkeypatch, decision):
    from unittest.mock import AsyncMock

    event = dict(kind="environment", source_type="reminder", prior_thread="Prior conversation",
                 detail="Only in trigger", user_impact="Check the venue.")
    notification = {"decision": decision, "text": "Venue changed." if decision == "send" else ""}
    budget = CallBudget(8, 6, 2, 0)
    user = AsyncMock()
    user.model = "same"
    user.failure = None
    user.tool_log = []
    user.attachments = ""
    user.advance.side_effect = [event, valid_xml("What is next?")]
    user.return_value = None
    monkeypatch.setattr(mempa, "native_call", lambda *_: {"status": "public_turn", "message": "What is next?"})

    def respond(context):
        assert "Only in trigger" not in context.goal
        assert ("Venue changed." in context.goal) == (decision == "send")
        return result_step("Check the venue.")

    probe = public_case() | {"probe_id": "acc_007", "kind": "accumulation", "checkpoint": {"sessions": 1}}
    model = ScriptedModelAdapter([result_step(json.dumps(notification)), respond])
    report = await mempa.product_behavior(
        probe, model, user, None, tmp_path, budget=budget, solver_model="same", simulator_model="same",
        native_user=True, allow_same_backbone=True, require_followup=False)
    user.send.assert_awaited_once_with(notification)
    assert report["status"] == "accumulated" and report["outreach_decision"] == decision
    assert report["role_requests"]["solver"] == 2
    data = json.loads((tmp_path / report["submission"]).read_text())
    assert data["outreach"] == notification
    assert data["transcript"] == [{"role": "user", "text": "What is next?"},
                                  {"role": "assistant", "text": "Check the venue."}]


@pytest.mark.asyncio
@pytest.mark.parametrize("returned", ["other-model", None, "deepseek-v4.1-flash", "deepseek-v4-1-flash-261214"])
async def test_actor_checks_pinned_model_before_sending_a_user_turn(returned):
    import httpx
    from unittest.mock import AsyncMock
    from environments.benchmarks.harness_product.mempa_actor_bridge import Actor

    data = {"model": returned, "choices": [{"finish_reason": "stop", "message": {"content": "Hello"}}]}
    transport = httpx.MockTransport(lambda req: httpx.Response(200, json=data))
    budget = CallBudget(2, 1, 1, 0)
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:1/v1/") as client:
        actor = Actor(None, client, budget)
        actor.model = "deepseek-v4.1-flash"
        actor.send = AsyncMock()
        request = {"messages": [], "temperature": 0, "max_tokens": 10}
        if returned == "deepseek-v4-1-flash-261214":
            await actor.generate(request)
            actor.send.assert_awaited_once_with({"content": "Hello"})
        else:
            with pytest.raises(ValueError, match="model"):
                await actor.generate(request)
            actor.send.assert_not_awaited()
            assert actor.failure == "simulator_model_mismatch"
        assert budget.remaining("simulator") == 0
        assert actor.model_receipts[0]["reported"] == returned


def test_offline_preflight_reports_both_import_and_menu_failures(monkeypatch, tmp_path):
    from environments.benchmarks.harness_product import mempa_preflight as check

    replies = {"capabilities": {"status": "inspected", "imports": {
        "simulator_session": {"available": False, "missing_module": "loguru"},
        "judge_text": {"available": False, "missing_module": "tiktoken"}}},
        "ix_menu": {"status": "blocked", "reason": "upstream_dependencies_missing", "missing_module": "json_repair"}}
    monkeypatch.setattr(check, "native_call", lambda source, op, payload: replies[op])
    report = check.inspect_roles(tmp_path)
    assert not report["ready"]
    assert report["problems"] == {"simulator_session": "loguru", "judge_text": "tiktoken", "ix_menu": "json_repair"}
    replies["capabilities"] = {"status": "inspected", "imports": {"judge_text": {"available": True}}}
    assert not check.inspect_roles(tmp_path)["ready"]
    replies["ix_menu"] = {"settings": {str(i): {"option": "description"} for i in range(6)}}
    assert check.inspect_roles(tmp_path)["ready"]


@pytest.mark.asyncio
async def test_mismatched_actor_cannot_seal_history(tmp_path):
    import httpx
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from environments.benchmarks.harness_product.mempa_actor_bridge import Actor

    event = {"kind": "generate", "messages": [], "temperature": 0, "max_tokens": 10}
    process = SimpleNamespace(stdout=SimpleNamespace(readline=AsyncMock(return_value=json.dumps(event).encode())))
    data = {"model": "other", "choices": [{"finish_reason": "stop", "message": {"content": "Hello"}}]}
    transport = httpx.MockTransport(lambda req: httpx.Response(200, json=data))
    budget = CallBudget(2, 1, 1, 0)
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:1/v1/") as client:
        actor = Actor(process, client, budget)
        actor.send = AsyncMock()
        probe = public_case() | {"probe_id": "acc_001", "kind": "accumulation", "history": []}
        report = await mempa.product_behavior(
            probe, ScriptedModelAdapter(), actor, None, tmp_path, budget=budget, solver_model=actor.model,
            simulator_model=actor.model, native_user=True, allow_same_backbone=True, require_followup=False)
        actor.send.assert_not_awaited()
    assert report["status"] == "incomplete" and report["reason"] == "simulator_model_mismatch"
    assert report["role_requests"] == {"solver": 0, "simulator": 1, "judge": 0}
    assert report["simulator_model_receipts"][0]["reported"] == "other"
    assert not (tmp_path / "behavior-transcript.json").exists()


def test_model_alias_is_not_a_license_to_substitute_another_build():
    from environments.benchmarks.harness_product.diagnostic_models import model_receipt

    request = "deepseek-flash"
    response = {"model": request, "resolved_model": "deepseek-4.1-flash-1214"}
    assert model_receipt(request, response)["matched"]
    assert not model_receipt(request, response | {"resolved_model": "deepseek-v4-1-flash-261214"})["matched"]
    assert not model_receipt(request, {"model": "other", "resolved_model": response["resolved_model"]})["matched"]
    assert not model_receipt(request, {"model": request})["matched"]


def test_qualified_judge_keeps_provider_and_deployment_distinct():
    from environments.benchmarks.harness_product.diagnostic_models import judge_model_receipt

    model = "deepseek/deepseek-flash"
    reply = {"model": model, "resolved_model": "deepseek-4.1-flash-1214"}
    assert judge_model_receipt(model, reply)["matched"]
    for change in ({"model": "deepseek-flash"}, {"resolved_model": "deepseek-v4-1-flash-261214"},
                   {"model": "other/deepseek-flash"}, {"resolved_model": "other/deepseek-4.1-flash-1214"}):
        assert not judge_model_receipt(model, reply | change)["matched"]
    assert not judge_model_receipt(model, {"model": model})["matched"]
    exact = "google/gemini-3.8-flash"
    assert judge_model_receipt(exact, {"model": exact})["matched"]
    assert not judge_model_receipt(exact, {"model": exact, "resolved_model": "other-model"})["matched"]
