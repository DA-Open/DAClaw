"""Verify the native inputs and role audits behind one sealed tau2 score."""
from collections import Counter
from hashlib import sha256
import json
import re


TRIAL_EVIDENCE_VERSION = 1
PHASE_ROLES = {"simulate": frozenset({"agent", "user"}), "grade": frozenset({"judge"})}
_TRIAL_FILES = {"settings.json", "simulate.json", "grade.json", "simulate-calls.jsonl", "grade-calls.jsonl"}
_DIGEST = re.compile(r"[a-f0-9]{64}")


def assistant_channel_audit(messages):
    """Zero-based transcript indices. One turn may appear in both lists."""
    mixed, multiple = [], []
    for index, message in enumerate(messages):
        if message["role"] != "assistant" or not (calls := message.get("tool_calls")):
            continue
        if (message.get("content") or "").strip():
            mixed.append(index)
        if len(calls) > 1:
            multiple.append(index)
    return {"text_with_tools": mixed, "multiple_tool_calls": multiple}


def _require(condition):
    if not condition:
        raise ValueError("tau2 trial evidence mismatch")


def combine_phase_evidence(simulation, grade):
    _require(isinstance(simulation, dict) and isinstance(grade, dict))
    _require(all(simulation[key] == grade[key] for key in simulation.keys() & grade.keys()))
    sources = simulation | grade
    _require(sources.keys() == _TRIAL_FILES)
    return sources


def _audit_counts(raw, roles):
    counts = Counter()
    for line in raw.splitlines():
        item = json.loads(line)
        _require(isinstance(item, dict))
        role = item.get("role")
        _require(isinstance(role, str) and role in roles)
        counts[role] += 1
        _require(type(item.get("number")) is int and item["number"] == counts[role]
                 and isinstance(item.get("prompt_sha256"), str) and _DIGEST.fullmatch(item["prompt_sha256"]))
    return dict(counts)


def verify_trial_evidence(root, summary):
    """Historical summaries can be projected, but do not have source binding."""
    row, = summary["trials"]
    if "trial_evidence_version" not in summary:
        _require("evidence_sha256" not in row)
        return
    _require(type(summary["trial_evidence_version"]) is int
             and summary["trial_evidence_version"] == TRIAL_EVIDENCE_VERSION and root is not None)
    _require(type(row.get("trial")) is int and row["trial"] == 0 and row.get("path") == "trial-000"
             and row.get("status") == "evaluated")
    expected = row.get("evidence_sha256")
    _require(isinstance(expected, dict) and expected.keys() == _TRIAL_FILES)
    trial = root / "trial-000"
    _require(trial.resolve().parent == root.resolve() and not trial.is_symlink())

    def read(name):
        path = trial / name
        _require(path.resolve().parent == trial.resolve() and not path.is_symlink())
        payload = path.read_bytes()
        _require(sha256(payload).hexdigest() == expected[name])
        return payload

    settings = json.loads(read("settings.json"))
    simulation = json.loads(read("simulate.json"))
    grade = json.loads(read("grade.json"))
    _require(settings["trial"] == row["trial"] and settings["repeat"] == summary["trials_requested"]
             and all(settings[key] == summary[key] for key in ("task_id", "domain", "language")))
    inputs = {"settings.json": expected["settings.json"]}
    _require(simulation["input_sha256"] == inputs
             and grade["input_sha256"] == inputs | {"simulate.json": expected["simulate.json"]})
    _require(simulation["canonical_task_id"] == summary["task_id"]
             and simulation["simulation"]["trial"] == row["trial"]
             and simulation["terminal_state"] == row["terminal_state"])
    reward = grade["native_reward"]
    _require(isinstance(reward, dict) and type(reward.get("reward")) in (int, float)
             and reward["reward"] == row["native_reward"]
             and grade["components"]["environment"]["reward"] == row["environment_reward"]
             and grade["pending_judge"] == row["pending_judge"] == [])
    for phase, field in (("simulate", "participant_calls"), ("grade", "judge_calls")):
        _require(_audit_counts(read(f"{phase}-calls.jsonl"), PHASE_ROLES[phase]) == row[field])
    _require(settings["judge"] is True or not row["judge_calls"])
