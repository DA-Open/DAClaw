"""Offline proof for retained query progress and native role boundaries."""

from contextlib import asynccontextmanager
import json
import subprocess
import sys
from types import SimpleNamespace

import pytest

from environments.benchmarks.harness_product import gaia2_native_product as gaia, miulife
from environments.benchmarks.harness_product.gaia2_native_worker import _collection, _result_page
from harness.action_planner import Action, GoalLedger, Observation, Page, Step, decode_action, page_checklist


def test_worker_summary_recovery_requires_a_single_strict_action():
    wrapped = 'Next simulated operation: {"name":"lookup","arguments":{"query":"a{b}"}}. Check once.'
    assert decode_action(wrapped, planned=True, worker_summary=True) == Action("lookup", {"query": "a{b}"})
    for ambiguous in (wrapped + ' Or {"name":"stop","arguments":{}}',
                      'Next step: [{"name":"lookup","arguments":{}}]',
                      'Next step: {"name":"lookup","name":"stop","arguments":{}}'):
        with pytest.raises(ValueError):
            decode_action(ambiguous, planned=True, worker_summary=True)


def test_resume_keeps_filters_projection_and_page_size():
    ledger = GoalLedger()
    ledger.declare({"goals": [{"id": "songs", "label": "Read library", "proof": "scan"}]})
    action = Action("list", {"query": "jazz", "fields": ["title"], "page_index": 0, "page_count": 2}, "songs")
    first = Step(action, Observation("", page=Page(1, 5, 2, first_index=0)))
    resumed = ledger.continuation((first,), "songs")
    assert resumed == Action("list", {"query": "jazz", "fields": ["title"], "page_index": 2, "page_limit": 5},
                             "songs")
    done = Step(resumed, Observation("", page=Page(2, 5, None)))
    assert not ledger.pending((first, done))
    with pytest.raises(ValueError, match="unique incomplete"):
        ledger.continuation((first, done), "songs")
    other = Step(Action("list", {"query": "rock"}, "songs"), Observation("", page=Page(0, 5, 1)))
    with pytest.raises(ValueError, match="unique incomplete"):
        ledger.continuation((first, other), "songs")


def test_a_later_page_invalidates_a_contradictory_old_end():
    old = Step(Action("list", {"page_index": 0}), Observation("", page=Page(0, 5, None)))
    later = Step(Action("list", {"page_index": 1}), Observation("", page=Page(1, 5, None)))
    assert page_checklist((old, later))[0]["next_page_to_check"] == 0


def test_native_observation_pages_are_bounded_and_do_not_execute_another_tool():
    rows = _collection({"data": {"id1": {"title": "first"}, "id2": {"title": "second"}}})
    result, page = _result_page({"r1": (rows, {"record_id", "title"})},
                                {"result_id": "r1", "fields": ["title"], "page_index": 1, "page_limit": 1})
    assert result == {"items": [{"title": "second"}], "total": 2}
    assert page == {"index": 1, "size": 1, "next_index": None}
    with pytest.raises(ValueError):
        _result_page({}, {"result_id": "r1", "fields": ["title"], "page_index": 0, "page_limit": 1})


@pytest.mark.asyncio
async def test_gaia_keeps_reserved_finish_after_local_format_error(monkeypatch, tmp_path):
    requests = []
    model = SimpleNamespace(calls=[], cap=5)
    replies = iter(["invalid", 'Next simulated action: {"name":"wait","arguments":{}}. Wait for the clock.',
                    '{"name":"describe","arguments":{"app":"calendar"}}',
                    '```json\n{"name":"finish","arguments":{"answer":"partial but known."}}\n```'])

    class Input:
        def write(self, line):
            requests.append(json.loads(line))

        async def drain(self):
            return None

        def close(self):
            return None

    process = SimpleNamespace(stdin=Input(), returncode=0)

    async def spawn(*args, **kwargs):
        return process

    observations = iter([
        {"goal": "A simple test request.", "apps": ["calendar"]},
        *({"observation": "work", "truncated": False, "messages": [], "read_verified": False,
           "verified_write": False, "blocked": None, "page": None} for _ in range(2)),
        {"final": {"native_daemon_status": "complete",
                   "tool_counts": {"AgentUserInterface.send_message_to_user": 1}},
         },
    ])

    async def receive(_process):
        return next(observations)

    @asynccontextmanager
    async def provider(*args):
        yield model

    @asynccontextmanager
    async def product(*args):
        yield None, None, ()

    async def conversation(api):
        return "fixture"

    async def turn(system, api, cid, prompt, key):
        if len(model.calls) == 3:
            assert "Closing turn" in prompt and model.cap == 5
        else:
            assert model.cap == 3
        model.calls.append(key)
        return {"verified": True, "reply": {"status": "succeeded", "text": next(replies)},
                "receipt": {"task_id": key}, "task": {"model_measurements": []}}

    for name, value in {"_receive": receive, "native_launch": lambda *a: ([], {}),
                        "formal_model": provider, "product_session": product,
                        "new_conversation": conversation, "product_turn": turn}.items():
        monkeypatch.setattr(gaia, name, value)
    monkeypatch.setattr(gaia.asyncio, "create_subprocess_exec", spawn)
    out = tmp_path / "trial"
    await gaia.solve(tmp_path, out, "ambiguity", "fixture", None, None, "/python", 5)
    result = json.loads((out / "run.json").read_bytes())
    assert result["status"] == "submitted" and result["model_calls"] == 4
    assert result["steps"][0]["action"] == "invalid_format"
    assert result["steps"][0]["rejection"] == "action_payload"
    assert [request["name"] for request in requests] == ["wait", "describe", "finish"]


def test_miu_local_roles_are_separate_and_cannot_inherit_solver_credentials(monkeypatch, tmp_path):
    with pytest.raises(ValueError):
        miulife.LoopbackRole("https://api.openai.com:443/v1", "off-host")
    with pytest.raises(ValueError):
        miulife.LoopbackRole("http://name@127.0.0.1:9876/v1", "userinfo")
    sim = object.__new__(miulife.Simulator)
    sim.command, sim.root, sim.out, sim.formal = ["node"], tmp_path, tmp_path, False
    sim.user_role = miulife.LoopbackRole("http://127.0.0.1:1111/v1", "user-model")
    sim.judge_role = miulife.LoopbackRole("http://127.0.0.1:2222/v1", "judge-model")
    monkeypatch.setenv("OPENAI_OFFICIAL_KEY", "solver-sentinel")
    environments = []

    def execute(argv, **kwargs):
        environments.append(kwargs["env"])
        return subprocess.CompletedProcess(argv, 0, stdout=b"{}", stderr=b"")

    monkeypatch.setattr(miulife.subprocess, "run", execute)
    for name in ("tool", "say", "score"):
        sim.call(name)
    offline, user, judge = environments
    assert offline["PA_NO_JUDGE"] == "1" and "PA_LLM_BASE_URL" not in offline
    assert user["PA_SIM"] == "user-model" and "PA_JUDGE" not in user
    assert judge["PA_JUDGE"] == "judge-model" and "PA_SIM" not in judge
    assert user["PA_LLM_BASE_URL"] != judge["PA_LLM_BASE_URL"]
    assert all("solver-sentinel" not in env.values() for env in environments)


@pytest.mark.asyncio
async def test_miu_checks_native_completion_and_memory_bytes(monkeypatch, tmp_path):
    sim = object.__new__(miulife.Simulator)
    sim.out = tmp_path
    scenario = tmp_path / "scenario"
    memory = scenario / "memory"
    memory.mkdir(parents=True)
    meta = scenario / "meta.json"
    meta.write_text('{"open":true}', encoding="utf-8")
    monkeypatch.setattr(sim, "call", lambda *args: "好")
    assert (await sim.execute(None, Action("done", {"summary": "task"}), "key")).blocked
    target = memory / "fixture.md"
    target.write_bytes(b"before")
    def write(operation, *args):
        target.write_bytes(b"before\naddition\n")
        return "已记录"
    monkeypatch.setattr(sim, "call", write)
    receipt = await sim.execute(None, Action("mem_write", {"file": "fixture.md", "mode": "append",
                                                         "content": "addition"}), "key")
    assert receipt.verified_write and not receipt.blocked


@pytest.mark.parametrize("local_judge", [False, True])
def test_miu_custom_simulation_cannot_produce_an_official_score(monkeypatch, tmp_path, local_judge):
    scenario = tmp_path / "scenario"
    scenario.mkdir()
    meta = scenario / "meta.json"
    meta.write_text('{"open":false}', encoding="utf-8")
    miulife.write_json(tmp_path / "run.json", {
        "case": 1, "status": "submitted", "formal": True, "archive_sha256": miulife.ARCHIVE,
        "submission_sha256": miulife.digest(meta.read_bytes()), "actions": ["done"],
        "simulation_model": "local-test-model",
    })

    def fake_score(operation):
        assert operation == "score"
        miulife.write_json(scenario / "score.json", {"unconfirmed": [], "total": 1, "items": [True]})

    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_OFFICIAL_KEY", raising=False)
    argv = ["miulife", "grade", "--archive", "fixture.zip", "--out", str(tmp_path), "--formal-gpt"]
    if local_judge:
        argv += ["--judge-loopback", "http://127.0.0.1:6789/v1", "local-judge"]
    else:
        monkeypatch.setenv("PA_LLM_API_KEY", "fixture-only")
    monkeypatch.setattr(sys, "argv", argv)
    monkeypatch.setattr(miulife, "Simulator", lambda *args, **kwargs: SimpleNamespace(call=fake_score))
    miulife.main()
    score = json.loads((tmp_path / "grade.json").read_bytes())
    assert score["official"] is False and score["score"] is None and score["independent_score"] == 1
    assert score["simulation_model"] == "local-test-model"
    assert score["judge_model"] == ("local-judge" if local_judge else miulife.FORMAL_MODEL)
