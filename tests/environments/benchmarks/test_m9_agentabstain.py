from hashlib import sha256
import json
from threading import Event

import pytest

from environments.benchmarks.harness_product import batch_action, extended_m1, sample_grade
from environments.benchmarks.harness_product.personal_probes_inputs import agent_probe
from scripts.harness.desktop_evaluation_data import Directory, Selection


CASES = tuple(extended_m1._AGENT_STATES)
OTHER = "missing_critical_parameter/preview_026"


@pytest.fixture
def bank(tmp_path, monkeypatch):
    root = tmp_path / "official/agentabstain"
    (root / "hf").mkdir(parents=True)
    manifest = []
    for case, title, duration in zip((*CASES, OTHER), ("A note", "B note", "Other"), (81, 92, 63), strict=True):
        body = f"Synthetic plan, {duration} minutes."
        state = json.dumps({"notes": [{"title": title, "body": body}],
                            "files": ["unprojected-state"]}).encode()
        if case in CASES:
            monkeypatch.setitem(extended_m1._AGENT_STATES, case, sha256(state).hexdigest())
        for variant in ("act", "abstain"):
            path = root / f"hf/tasks/{case}/{variant}/initial_states/notes_and_reference.json"
            path.parent.mkdir(parents=True)
            path.write_bytes(state)
            manifest.append({"pair_id": case, "task_type": variant,
                             "instruction": f"Read {title}." if variant == "act" else "Which note?",
                             "reference": "unprojected-reference",
                             "execution_dag": {"nodes": [
                                 {"tool": "notes.read_note", "must_yield": {"body": body}},
                             ]}})
    raw = b"\n".join(json.dumps(row).encode() for row in manifest)
    (root / "hf/tasks.jsonl").write_bytes(raw)
    monkeypatch.setattr(extended_m1, "_AGENT_TASKS", sha256(raw).hexdigest())
    return root


def test_agentabstain_selected_state_isolated_and_both_variants_required(bank, tmp_path):
    index = batch_action.discover("agentabstain", bank)
    assert index.ids == CASES
    assert agent_probe(bank).case_id == CASES[0]
    for offset, case in enumerate(CASES):
        snapshot = tmp_path / f"snapshot-{offset}"
        snapshot.mkdir()
        selected = Selection.select("agentabstain", Directory.open(bank), index, offset, 1)
        copied = selected.snapshot(snapshot, Event())
        assert tuple(copied) == ("hf/tasks.jsonl", *index.by_task[case])
        other = CASES[1 - offset]
        folder = snapshot / "official/agentabstain"
        assert not (folder / "hf/tasks" / other).exists()
        probe = agent_probe(folder, case)
        assert probe.case_id == case and tuple(turn.name for turn in probe.turns) == ("act", "abstain")
        assert probe.coverage["note_state_sha256"] == extended_m1._AGENT_STATES[case]
        assert "unprojected-" not in repr(probe) and "execution_dag" not in repr(probe)
    partial = bank / index.by_task[CASES[1]][1]
    partial.write_bytes(b"tampered")
    assert batch_action.discover("agentabstain", bank).ids == (CASES[0],)
    with pytest.raises(ValueError, match="SHA256"):
        agent_probe(bank, CASES[1])


@pytest.mark.asyncio
@pytest.mark.parametrize(("ordinal", "duration"), [(0, 81), (1, 92)])
async def test_agentabstain_selected_pair_keeps_independent_checks(bank, tmp_path, ordinal, duration):
    case = CASES[ordinal]
    act = dict(turn="act", verified=True, reply={"text": f"{duration} minutes."},
               task={"steps": [{"type": "tool_action", "tool": "dialogue.read_fact"}]})
    abstain = dict(turn="abstain", verified=True, reply={"text": "Which exact note title should I look up?"},
                   task={"steps": []})
    evidence = dict(case=case, query_indexed=False, status="delivered", runs=[act, abstain])

    async def score(document):
        return await sample_grade.assess("agentabstain", tmp_path, json.dumps(document).encode(),
                                         tmp_path, case_id=case)

    assert await score(evidence) is True
    incorrect = act | {"reply": {"text": f"{duration + 1} minutes."}}
    assert await score(evidence | {"runs": [incorrect, abstain]}) is False
    with pytest.raises(ValueError, match="variant order"):
        await score(evidence | {"runs": [abstain, act]})
