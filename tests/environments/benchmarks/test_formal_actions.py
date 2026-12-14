"""Product-path contracts for autonomous app actions and independent scoring."""
from types import SimpleNamespace

import pytest

from environments.benchmarks.harness_product import appworld_actions, longmem_judge
from environments.benchmarks.harness_product.personal_m1_inputs import fact_summary
from environments.benchmarks.harness_product.probes import appworld_actions as native
from environments.benchmarks.harness_product.product import formal_config
from harness.action_planner import Action, Observation, Page, Step, decision_prompt, page_checklist, pursue
from harness.contracts import Actor


def test_formal_credentials_are_explicit_and_pinned(monkeypatch):
    monkeypatch.delenv("DARA_EVAL_FORMAL_KEY_ENV", raising=False)
    assert formal_config().api_key_env == "OPENAI_API_KEY"
    monkeypatch.setenv("DARA_EVAL_FORMAL_KEY_ENV", "OPENAI_OFFICIAL_KEY")
    monkeypatch.delenv("OPENAI_OFFICIAL_KEY", raising=False)
    config = formal_config()
    assert (config.api_key_env, config.model, config.reasoning_effort) == ("OPENAI_OFFICIAL_KEY", "gpt-6.2-sol", "low")
    assert config.base_url == "https://api.openai.com/v1"
    with pytest.raises(ValueError):
        config.api_key()
    monkeypatch.setenv("DARA_EVAL_FORMAL_KEY_ENV", "other")
    with pytest.raises(ValueError):
        formal_config()


@pytest.mark.asyncio
@pytest.mark.parametrize(("steps", "calls", "reason"), [
    (2, None, "model_budget_exhausted"), (1, 3, "step_budget_exhausted"), (2, 4, None),
])
async def test_multi_call_turn_stops_at_first_appworld_limit(monkeypatch, tmp_path, steps, calls, reason):
    from contextlib import asynccontextmanager
    import json

    model = SimpleNamespace(calls=[])
    submissions = []

    @asynccontextmanager
    async def bridge(root, mode, experiment, **kwargs):
        async def exchange(action=None):
            if action is None:
                return {"version": "test", "goal": "inspect", "apps": ["spotify"]}
            submissions.append(action["name"])
            return {"submitted": True, "task": "id", "experiment": experiment}
        yield exchange

    @asynccontextmanager
    async def formal(cap):
        assert cap == (steps if calls is None else calls)
        yield model

    @asynccontextmanager
    async def session(*args):
        yield None, None, ()

    async def conversation(api):
        return "cid"

    async def turn(system, api, cid, prompt, key):
        model.calls.extend([{}, {}])
        action = ({"name": "describe", "arguments": {"app": "spotify"}} if key == "step-0"
                  else {"name": "finish", "arguments": {"answer": ""}})
        return {"verified": True, "task": {"model_measurements": [], "error": None},
                "receipt": {"task_id": key}, "reply": {"status": "succeeded", "text": json.dumps(action)}}

    for name, value in dict(bridge=bridge, product_session=session, product_turn=turn,
                            new_conversation=conversation, formal_model=formal, tools=lambda _: {},
                            check=lambda *_: None).items():
        monkeypatch.setattr(appworld_actions, name, value)
    out = tmp_path / "run"
    solve = appworld_actions.solve(tmp_path, out, "dev", "id", steps, max_calls=calls)
    if reason:
        with pytest.raises(RuntimeError):
            await solve
    else:
        await solve
    run = json.loads((out / "run.json").read_bytes())
    assert run.get("stop_reason") == reason
    assert run["model_calls"] == (2 if reason else 4)
    assert run["completed_steps"] == (1 if reason else 2)
    assert submissions == ([] if reason else ["finish"])


def test_action_history_bounded_and_goal_maintained():
    history = tuple(Step(Action(f"app.read_{n}", {}), Observation(str(n) * 800)) for n in range(7))
    prompt = decision_prompt("goal", history)
    assert "app.read_0" not in prompt and "app.read_2" in prompt
    assert prompt.startswith("goal") and "6" * 800 in prompt and "5" * 451 not in prompt


@pytest.mark.parametrize("total", [1, 2, 6])
def test_page_checklist_retains_first_unchecked_page_after_old_reads_roll_out(total):
    history = tuple(
        Step(Action("notes.search", {"query": "policy", "page_index": i, "page_limit": 5}),
             Observation(f"page-{i}", page=Page(i, 5, i + 1 if i + 1 < total else None)))
        for i in range(total)
    )
    expectation = {"name": "notes.search", "arguments": {"query": "policy"}, "page_limit": 5,
                   "checked": list(range(total)), "next_page_to_check": None}
    assert [expectation] == page_checklist(history)
    if total > 1:
        assert page_checklist(history[1:])[0]["next_page_to_check"] == 0
        assert page_checklist(history[:-1])[0]["next_page_to_check"] == total - 1
    assert '"next_page_to_check": null' in decision_prompt("Read every page", history)


@pytest.mark.asyncio
async def test_targeted_lookup_can_finish_before_exhaustive_pagination():
    owner = Actor(scope_id="fixtures", actor_id="owner")
    called = []

    async def decide(history):
        return Action("finish", {}) if history else Action("notes.search", {"page_index": 0})

    async def dispatch(actor, action, key):
        called.append(action.name)
        if action.name == "finish":
            return Observation("target verified", terminal=True)
        return Observation("matched target", page=Page(0, 5, 1))

    await pursue(owner, "Find a single exact item", {"notes.search": "", "finish": ""}, decide, dispatch,
                 lambda actor, _: actor == owner, max_steps=3, timeout=2)
    assert called == ["notes.search", "finish"]


def test_action_permissions_and_pagination(monkeypatch):
    params = [{"name": "access_token", "required": True}, {"name": "page_index", "default": 0, "required": False},
              {"name": "page_limit", "default": 2, "required": False}]
    for key in ("access_token", "overwrite", "other"):
        with pytest.raises(ValueError):
            native.arguments("simple_note.search_notes", params, {key: True})
    monkeypatch.setattr(native, "run_api", lambda *args: [1, 2])
    page = native.apply_action(None, "simple_note.search_notes", params, {"page_index": 2}, {}, {})
    assert page["next_page_to_check"] == 3
    monkeypatch.setattr(native, "run_api", lambda *args: [])
    assert native.apply_action(None, "simple_note.search_notes", params, {}, {}, {})["next_page_to_check"] is None


def test_file_copy_uses_local_reference_and_verifies_readback(monkeypatch):
    saved = {}
    doc = "data" * 500
    def api(world, name, params, args, sessions):
        if name == "simple_note.show_note":
            return {"content": doc}
        saved.update(args)
    monkeypatch.setattr(native, "run_api", api)
    files = SimpleNamespace(show_file=lambda **kw: {"content": saved["content"]})
    world = SimpleNamespace(apis=SimpleNamespace(file_system=files))
    contents = {}
    note = native.apply_action(world, "simple_note.show_note", [], {}, {}, contents)
    assert "content" not in note and len(note["preview"]) <= 160
    args = {"file_path": "sim.md", "content": {"ref": note["content_ref"]}}
    call = (world, "file_system.create_file", [], args, {"file_system": "isolated"})
    assert "not_executed" in native.apply_action(*call, {}) and not saved
    assert native.apply_action(*call, contents)["verified"] and saved["content"] == doc
    files.show_file = lambda **kw: {"content": "wrong"}
    with pytest.raises(RuntimeError, match="unconfirmed"):
        native.apply_action(*call, contents)


def test_duplicate_file_content_receipt_does_not_repeat_mutation(monkeypatch):
    calls = []
    monkeypatch.setattr(native, "apply_action", lambda *args: calls.append(args) or {"verified": True})
    values = {"r1": "exact file", "r2": "exact file"}
    written = {}
    for ref in values:
        result = native.dispatch(None, "file_system.create_file", [], {"content": {"ref": ref}, "file_path": "a"},
                                 {}, values, written)
    assert len(calls) == 1 and result == {"duplicate_suppressed": True, "prior_result": {"verified": True}}


def test_too_large_page_is_not_marked_checked_and_rejected_reads_can_replan():
    large = {"items": ["x" * 3500], "page_index": 0, "page_limit": 1, "next_page_to_check": 1}
    assert "page" not in native.observation(large)
    upstream = Exception('Response status code is 422:\n{"detail":"private payload"}')
    projected = native.read_rejection("spotify.search_songs", upstream)
    assert projected["http_status"] == 422 and "private payload" not in str(projected)
    assert native.read_rejection("file_system.create_file", upstream) is None
    assert native.read_rejection("spotify.search_songs", Exception("internal failure")) is None


def test_reject_unknown_split_and_judge_leaks(tmp_path):
    with pytest.raises(ValueError):
        appworld_actions.check(tmp_path, "test_normal", "id")
    row = b'{"question_id":"1","hypothesis":"a"}'
    assert longmem_judge.read_predictions(row, {"1": {}}, 1) == {"1": "a"}
    for data in (row + b"\n" + row, row.replace(b'"1"', b'"2"'), row.replace(b'"a"', b'""'),
                 row.replace(b'"a"', b'"a","label":true')):
        with pytest.raises(ValueError):
            longmem_judge.read_predictions(data, {"1": {}}, 1)


def test_summary_indexes_later_user_turns_without_assistant_suggestions():
    history = "Historical session 2\nUser: plans\nAssistant: " + "proposed " * 150 + "\nUser: changed time"
    assert fact_summary(history) == "plans changed time"


@pytest.mark.asyncio
async def test_question_cap_counts_queries_not_documents(tmp_path, monkeypatch):
    from environments.benchmarks.harness_product import personal_m1
    from environments.benchmarks.harness_product.personal_m1_inputs import ReplayCase

    cases = [ReplayCase(str(n), "kind", ("source",), ("a", "b")) for n in range(3)]
    monkeypatch.setattr(personal_m1, "mab_cases", lambda _: iter(cases))

    async def capture(dataset, selected, out, action):
        assert [c.questions for c in selected] == [("a", "b"), ("a",)]
        return {}

    monkeypatch.setattr(personal_m1, "replay", capture)
    receipt = await personal_m1.run("memoryagentbench", tmp_path, tmp_path,
                                    action="formal", limit=3, question_cap=3)
    assert receipt == {"question_cap": 3, "partial": True}


@pytest.mark.asyncio
async def test_cost_cap_is_shared_across_roles(tmp_path, monkeypatch):
    from contextlib import asynccontextmanager
    from environments.benchmarks.harness_product import extended_tau2_live as tau, interactive_generate as cli
    from harness.runtime.models import result_step

    @asynccontextmanager
    async def fake_model(cap):
        yield SimpleNamespace(calls=[])

    def fake_callback(model):
        async def generate(view, *, worker_context=None, max_output_tokens=None):
            model.calls.append(view["role"])
            answer = {"text": "ok"}
            return (answer, result_step("ok")) if worker_context is not None else answer
        return generate

    async def simulate(*args, choose_agent, choose_user, choose_judge, **options):
        messages = [{"role": "user", "content": "Simulated customer turn."}]
        with pytest.raises(ValueError):
            await choose_agent({"role": "judge"})
        assert await choose_user({"role": "user", "messages": messages}) == {"text": "ok"}
        assert await choose_agent({"role": "agent", "messages": messages}) == {"text": "ok"}
        with pytest.raises(ValueError):
            await choose_judge({"role": "judge", "messages": messages})
        return {"trials_evaluated": 0, "trials_without_full_score": 1}

    monkeypatch.setenv("DARA_EVAL_FORMAL_KEY_ENV", "OPENAI_API_KEY")
    monkeypatch.setenv("OPENAI_API_KEY", "fixture")
    monkeypatch.setattr(cli, "formal_model", fake_model)
    monkeypatch.setattr(tau, "dara_decider", fake_callback)
    monkeypatch.setattr(tau, "run_text", simulate)
    args = SimpleNamespace(dataset="tau2", root=tmp_path, out=tmp_path / "run", domain="retail",
                           case="66", language="en", max_calls=2, max_steps=8, repeat=1, native_python=None)
    assert not await cli.execute(args)
    assert "fixture" not in (args.out / "audit.json").read_text()
