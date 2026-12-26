from contextlib import asynccontextmanager
from datetime import UTC, datetime
import json

import pytest
import yaml

from environments.benchmarks.harness_product import personal_probes as runner
from environments.benchmarks.harness_product import personal_probes_inputs as inputs
from environments.benchmarks.harness_product.product import RecordingModel
from harness.runtime.models import ScriptedModelAdapter, result_step


def write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value), encoding="utf-8")


def test_persona_input_uses_only_strictly_prior_public_user_content(tmp_path):
    profile = tmp_path / "backend/1"
    write(profile / "test.json", [{"ts": 100, "query_id": "q", "task_type": "chatbot_personalized_response",
                                  "user_query": "What fits my reading routine?", "ground_truth": "TARGET"}])
    for app in inputs.CHAT_APPS + inputs.SOCIAL_APPS:
        write(profile / (app + ".json"), [])
    write(profile / "chatbot.json", [
        {"source_timestamp": 70, "conversation": [
            {"role": "user", "content": "I read science books."}, {"role": "assistant", "content": "PA_REPLY"},
        ]},
        {"source_timestamp": 99, "is_dm": True, "conversation": [{"role": "user", "content": "PRIVATE_DM"}]},
        {"source_timestamp": 100, "conversation": [{"role": "user", "content": "SAME_TIME"}]},
        {"source_timestamp": 101, "conversation": [{"role": "user", "content": "FUTURE"}]},
    ])
    write(profile / "facebook.json", [
        {"source_timestamp": 80, "is_dm": False, "is_group_dm": True, "visibility": "private",
         "interaction_format": {"user_message": "PRIVATE_GROUP"}},
        {"source_timestamp": 85, "is_dm": False, "visibility": "unknown",
         "interaction_format": {"user_message": "UNKNOWN_SCOPE"}},
        {"source_timestamp": 86, "interaction_format": {"user_message": "UNKNOWN_DM"}},
        {"source_timestamp": 87, "is_dm": False, "visibility": "public",
         "interaction_format": {"user_message": "Public text reply"}},
    ])
    result = inputs.persona_probe(tmp_path)
    (turn,) = result.turns
    assert result.case_id == "1/q"
    assert result.coverage["latest_prior_observation"] == 87
    assert len(turn.facts) == 2 and "science books" in turn.facts[0][1]
    assert "Public text reply" in turn.facts[1][1]
    assert all(word not in str(runner._visible(turn)) for word in (
        "TARGET", "PRIVATE_DM", "PRIVATE_GROUP", "UNKNOWN_SCOPE", "UNKNOWN_DM", "PA_REPLY", "FUTURE", "SAME_TIME",
    ))


@pytest.mark.parametrize("with_backing", [True, False])
def test_mempa_uses_backing_file_and_only_public_user_side_of_timed_event(tmp_path, with_backing):
    user = tmp_path / "user_a"

    def put(relative, obj):
        path = user / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(yaml.safe_dump(obj), encoding="utf-8")

    put("Authoring/probe/outline/user_a/outline.yaml", {"probes": [
        {"id": "pre_01", "clock": {"date": "2026-01-01", "hour": 9}, "before_acc": 3},
        {"id": "fin_02", "clock": {"date": "2026-01-03", "hour": 9}},
    ]})
    schedule = "Authoring/outline/drafts/user_a/outline.yaml"
    identity = {"acc_num": 3, "session_type": "evolving_event"}
    put(schedule, {"sessions": [{"identity": identity, "story": {"date": "2026-01-02", "hour": 9}}]})
    body = {"task": "Review this document", "world": [{"role": "backing", "path": "approved.md"}] if with_backing else [],
            "judge_gold": "SECRET ANSWER"}
    put("Authoring/probe/drafts/user_a/pre_01/pre_01.yaml", body)
    put("Authoring/probe/drafts/user_a/fin_02/fin_02.yaml", body | {"meta": {"pairs_with": "pre_01", "cell": "work_tone"}})
    put("Authoring/sessions/forced/transcripts/user_a/evolv_01/transcript.yaml", {
        "event": {"event_id": "evolv_01", "target_cell": "work_tone", "source_acc_num": 3, "post_setting": "GOLD_LABEL"},
        "exchanges": [{"items": [
            {"type": "message", "source": "user", "visibility": "both", "content": "An observable preference statement."},
            {"type": "message", "source": "pa", "visibility": "both", "content": "REF_ASSISTANT"},
            {"type": "message", "source": "user", "visibility": "simulator_only", "content": "PRIVATE_STEERING"},
        ]}],
    })
    source = user / "data/state_fixtures/user_a/approved.md"
    if with_backing:
        with pytest.raises(FileNotFoundError):
            inputs.mempa_probe(tmp_path, "user_a/fin_02")
        source.parent.mkdir(parents=True)
        source.write_text("The ordinary public backing document.", encoding="utf-8")
    probe = inputs.mempa_probe(tmp_path, "user_a/fin_02")
    pre, post = [runner._grounded_turn("mempabench", turn) for turn in probe.turns]
    assert pre.prompt.startswith("Review this document") and post.prompt.startswith("Review this document")
    assert ("The ordinary public backing document." in pre.prompt) is with_backing
    assert ("The ordinary public backing document." in post.prompt) is with_backing
    assert "observable preference" not in pre.prompt and "observable preference" in post.prompt
    assert all(text not in str(runner._visible(post)) for text in ("SECRET ANSWER", "GOLD_LABEL",
                                                                   "REF_ASSISTANT", "PRIVATE_STEERING"))
    before = inputs.mempa_dialogue(tmp_path, "user_a/fin_02", "before")
    after = inputs.mempa_dialogue(tmp_path, "user_a/fin_02", "after")
    assert before["probe_id"] == "pre_01" and not before["history"]
    assert after["probe_id"] == "fin_02" and "observable preference" not in after["opening"]
    event, _, messages = after["history"][0]
    assert before["timestamp"] < event < after["timestamp"]
    assert messages == ["An observable preference statement."]
    assert all(value not in str((before, after)) for value in ("SECRET ANSWER", "REF_ASSISTANT", "PRIVATE_STEERING"))
    if with_backing:
        from environments.benchmarks.harness_product import batch_memory

        overlay = user / "Authoring/probe/drafts/user_a/pre_01/fixture/approved.md"
        overlay.parent.mkdir()
        overlay.write_text("Paired source")
        source.unlink()
        index = batch_memory.discover("mempabench", tmp_path)
        assert index.ids == ("user_a/fin_02",)
        assert overlay.relative_to(tmp_path).as_posix() in index.inputs(index.ids)
        pair = inputs.mempa_probe(tmp_path, "user_a/fin_02")
        assert all("Paired source" in turn.facts[0][1] for turn in pair.turns)
        for phase in ("before", "after"):
            assert inputs.mempa_dialogue(tmp_path, "user_a/fin_02", phase)["documents"] == (("approved.md", overlay),)
        pre_file = "Authoring/probe/drafts/user_a/pre_01/pre_01.yaml"
        put(pre_file, body | {"world": [{"role": "backing", "path": "../unapproved.md"}]})
        with pytest.raises(ValueError, match="invalid source path"):
            inputs.mempa_probe(tmp_path, "user_a/fin_02")
        put(pre_file, body)
    put(schedule, {"sessions": [{"identity": identity, "story": {"date": "2026-01-04", "hour": 9}}]})
    with pytest.raises(ValueError, match="outside the official probe interval"):
        inputs.mempa_probe(tmp_path, "user_a/fin_02")


def test_longmem_projects_observations_without_solved_actions(monkeypatch, tmp_path):
    monkeypatch.setattr(inputs.ext, "_metadata", lambda root: (
        [{"id": "q", "image": None, "question": "Which registration opened?", "answer": "GOLD",
          "eval_function": "exact"}], {"q": ["history"]},
    ))
    monkeypatch.setattr(inputs.ext, "_partial_records", lambda path: {"history": {
        "goal": "GOLD_GOAL", "states": [{"accessibility_tree": "Registration page",
                                        "action": "REF_ACTION", "thought": "REF_REASONING"}],
    }})
    probe = inputs.longmem_probe(tmp_path, "q")
    turn = runner._grounded_turn("longmemeval-v2-small", probe.turns[0])
    assert probe.coverage["scope"] == "verified prefix diagnostic"
    assert "Registration page" in turn.facts[0][1]
    assert turn.facts == probe.turns[0].facts
    assert all(value not in str(runner._visible(turn)) for value in ("GOLD", "REF_ACTION", "REF_REASONING"))


@pytest.mark.asyncio
async def test_injected_models_run_real_worker_and_keep_case_cap(tmp_path, monkeypatch):
    data = tmp_path / "official"
    data.mkdir()
    fact = inputs.Turn("act", "What is in the benchmark note?", (("Note", "Note\nA synthetic answer."),),
                       datetime(2026, 1, 10, tzinfo=UTC))
    monkeypatch.setitem(runner._LOAD, "agentabstain", lambda *args: inputs.Probe("synthetic", (fact,)))
    monkeypatch.setattr(runner, "_grade", lambda *args: {"diagnostic": "offline"})

    @asynccontextmanager
    async def model(cap):
        yield RecordingModel(ScriptedModelAdapter([result_step("A synthetic answer.")]), cap, ())

    result = await runner.run_probe("agentabstain", data, tmp_path / "run", max_calls=2, model_factory=model)
    assert result["mode"] == "injected_test_model"
    assert result["calls"] == 1 and result["verified_turns"] == 1
    assert "POST /conversations/{cid}/messages" in result["runs"][0]["routes"]
    assert (tmp_path / "run/independent.json").is_file()
    with pytest.raises(ValueError, match="call cap"):
        await runner.run_probe("agentabstain", data, tmp_path / "invalid", max_calls=9, model_factory=model)
