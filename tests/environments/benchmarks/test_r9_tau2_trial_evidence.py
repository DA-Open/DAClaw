"""Exercise the native phase protocol with a keyless subprocess fixture."""
from hashlib import sha256
import json
from pathlib import Path
import sys
from textwrap import dedent

import pytest

from environments.benchmarks.harness_product import extended_tau2_live as live, sample_grade
from environments.benchmarks.harness_product.tau2_trial_evidence import verify_trial_evidence


_TASK = "66"
_FAKE_NATIVE = r"""
    import hashlib
    import json
    import os
    from pathlib import Path
    import sys

    phase, upstream, settings, output, *args = sys.argv[1:]
    mode = (Path(upstream) / "mode").read_text()
    raw = Path(settings).read_bytes()
    options = json.loads(raw)
    inputs = {"settings.json": hashlib.sha256(raw).hexdigest()}
    assert not ({"OPENAI_API_KEY", "OPENAI_OFFICIAL_KEY"} & os.environ.keys())

    def request(role, *, extra=None):
        # Each role's private prompt stays local. Shared material is carried
        # explicitly by the simulator, like a user message in a normal turn.
        payload = {"type": "turn", "role": role, "number": 1, "tools": [],
                   "messages": [{"role": "system", "content": f"PRIVATE_{role}"},
                                {"role": "user", "content": "visible observation"}],
                   "response_schema": None, "call_name": phase, "seed": 7}
        if extra:
            payload.update(extra)
        print(json.dumps(payload), flush=True)
        assert json.loads(sys.stdin.readline()) == {"text": f"response for {role}"}

    if phase == "simulate":
        if mode == "judge_in_simulate":
            request("judge")
        for role in ("agent", "user"):
            request(role, extra={"hidden_reference": "private gold"} if mode == "unknown_field" else None)
        output_doc = {"canonical_task_id": options["task_id"],
                      "simulation": {"trial": options["trial"], "seed": 7},
                      "terminal_state": {"termination": "user_stop"}}
    else:
        trajectory = Path(args[1]).read_bytes()
        inputs["simulate.json"] = hashlib.sha256(trajectory).hexdigest()
        if mode == "agent_in_grade":
            request("agent")
        if options["judge"]:
            request("judge")
            # Upstream semantic communication and NL assertions may each
            # start their own request serial; the parent audit stays ordered.
            request("judge")
        if mode == "wrong_input":
            inputs["simulate.json"] = "0" * 64
        pending = [] if options["judge"] else ["NL_ASSERTION"]
        output_doc = {"native_reward": None if pending else {"reward": 0.25},
                      "pending_judge": pending, "components": {"environment": {"reward": 1.0}}}
    Path(output).write_text(json.dumps(output_doc | {"input_sha256": inputs}), encoding="utf-8")
"""


def _write(path, document):
    path.write_text(json.dumps(document), encoding="utf-8")


def _prepare(tmp, monkeypatch, mode="normal"):
    data = tmp / "official" / "tau2"
    upstream = data / "upstream-text"
    manifests = upstream / "data/tau2"
    for relative in ("benchmarks", "task_subsets"):
        (manifests / relative).mkdir(parents=True)
    _write(manifests / "benchmarks/text.json", {
        "cells": [{"domain": "retail", "language": "en"}],
        "task_subsets": {"retail": {"name": "retail-test"}},
    })
    _write(manifests / "task_subsets/retail-test.json", {"task_ids": [_TASK]})
    (upstream / "mode").write_text(mode)
    entry = tmp / "native_fixture.py"
    entry.write_text(dedent(_FAKE_NATIVE), encoding="utf-8")
    monkeypatch.setattr(live, "_NATIVE", entry)
    monkeypatch.setattr(live, "inspect_source", lambda _: {"data_revision": "synthetic"})
    return data


async def _run(tmp, monkeypatch, *, mode="normal", judge=True):
    seen = []

    def receive(role):
        async def callback(view):
            assert view["role"] == role
            assert [item["content"] for item in view["messages"]] == [f"PRIVATE_{role}", "visible observation"]
            assert "hidden_reference" not in view
            seen.append(role)
            return {"text": f"response for {role}"}
        return callback

    data = _prepare(tmp, monkeypatch, mode)
    root = tmp / "sealed" / "sample" / "native"
    result = await live.run_text(
        data, root, domain="retail", task_id=_TASK, native_python=Path(sys.executable), timeout=10,
        choose_agent=receive("agent"), choose_user=receive("user"), choose_judge=receive("judge") if judge else None,
    )
    return root, result, seen


def _sample_receipt(root):
    submission = root / "tau2-text.json"
    output = root.parent.parent
    _write(output / "sample.json", {"suite": "tau2", "task": _TASK, "verified": True,
                                    "evidence": "native/tau2-text.json",
                                    "submission_sha256": sha256(submission.read_bytes()).hexdigest()})
    return output


@pytest.mark.asyncio
async def test_keyless_three_role_protocol_binds_all_inputs(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "must-not-reach-native-process")
    root, result, seen = await _run(tmp_path, monkeypatch)
    assert seen == ["agent", "user", "judge", "judge"]
    row, = result["trials"]
    assert row["participant_calls"] == {"agent": 1, "user": 1}
    assert row["judge_calls"] == {"judge": 2}
    assert row["status"] == "evaluated" and row["native_reward"] == 0.25
    verify_trial_evidence(root, result)
    trial = root / "trial-000"
    assert b"PRIVATE_" not in (trial / "simulate-calls.jsonl").read_bytes()
    assert b"PRIVATE_" not in (trial / "grade-calls.jsonl").read_bytes()

    # A mixed source must fail for any one of the individual files even if
    # the original report and sample receipt still agree with each other.
    for filename in row["evidence_sha256"]:
        file = trial / filename
        saved = file.read_bytes()
        file.write_bytes(saved + bytes((10,)))
        with pytest.raises(ValueError, match="trial evidence mismatch"):
            verify_trial_evidence(root, result)
        file.write_bytes(saved)

    # Matching file hashes alone cannot authorize role switches in the audit.
    wrong_role = trial / "simulate-calls.jsonl"
    saved = wrong_role.read_bytes()
    roles_changed = saved.replace(b'"agent"', b'"judge"')
    wrong_role.write_bytes(roles_changed)
    row["evidence_sha256"][wrong_role.name] = sha256(roles_changed).hexdigest()
    with pytest.raises(ValueError, match="trial evidence mismatch"):
        verify_trial_evidence(root, result)
    wrong_role.write_bytes(saved)
    row["evidence_sha256"][wrong_role.name] = sha256(saved).hexdigest()

    stripped = {key: value for key, value in result.items() if key != "trial_evidence_version"}
    with pytest.raises(ValueError, match="trial evidence mismatch"):
        verify_trial_evidence(root, stripped)

    output = _sample_receipt(root)
    monkeypatch.delenv("OPENAI_API_KEY")
    monkeypatch.delenv("OPENAI_OFFICIAL_KEY", raising=False)
    file = trial / "grade.json"
    valid = file.read_bytes()
    file.write_bytes(valid + bytes((10,)))
    with pytest.raises(ValueError, match="trial evidence mismatch"):
        await sample_grade.main(tmp_path, output, "tau2")
    assert not (output / "assessment.json").exists()
    file.write_bytes(valid)
    await sample_grade.main(tmp_path, output, "tau2")
    assert json.loads((output / "assessment.json").read_bytes())["passed"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize(("mode", "phase", "roles"), [
    ("judge_in_simulate", "simulate", []),
    ("unknown_field", "simulate", []),
    ("agent_in_grade", "grade", ["agent", "user"]),
    ("wrong_input", "grade", ["agent", "user", "judge", "judge"]),
])
async def test_wrong_role_or_input_cannot_be_graded(tmp_path, monkeypatch, mode, phase, roles):
    _, result, seen = await _run(tmp_path, monkeypatch, mode=mode)
    row, = result["trials"]
    assert seen == roles
    assert result["trials_without_full_score"] == 1
    assert row["status"] == "failed" and row["error"]["phase"] == phase
    assert row["native_reward"] is None and "evidence_sha256" not in row


@pytest.mark.asyncio
async def test_judge_is_optional_without_promoting_partial_result(tmp_path, monkeypatch):
    _, result, seen = await _run(tmp_path, monkeypatch, judge=False)
    row, = result["trials"]
    assert seen == ["agent", "user"]
    assert row["status"] == "native_components_only"
    assert row["judge_calls"] == {} and row["native_reward"] is None
    assert row["pending_judge"] == ["NL_ASSERTION"]


@pytest.mark.asyncio
async def test_legacy_summary_is_readable_without_native_files(tmp_path, monkeypatch):
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_OFFICIAL_KEY", raising=False)
    root = tmp_path / "old" / "sample" / "native"
    root.mkdir(parents=True)
    _write(root / "tau2-text.json", {"task_id": _TASK, "domain": "retail", "trials_requested": 1,
                                    "trials_without_full_score": 0,
                                    "trials": [{"status": "evaluated", "native_reward": 1.0}]})
    output = _sample_receipt(root)
    await sample_grade.main(tmp_path, output, "tau2")
    assert json.loads((output / "assessment.json").read_bytes())["passed"] is True
