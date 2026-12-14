"""Public-task trial contracts without external requests or upstream installations."""
import asyncio
import json

import pytest

from environments.benchmarks.harness_product import appworld_trial as music, trial
from environments.benchmarks.harness_product.probes.appworld_trial import project


QUERY = {"table": "playlist_songs", "fields": ["title"], "order_by": "duration", "descending": False, "limit": 1}


def test_bounded_query_projects_only_requested_columns():
    plan = music.parse_plan("```json\n" + json.dumps(QUERY) + "\n```")
    rows = [{"title": "long", "duration": 240}, {"title": "short", "duration": 90, "private": "hidden"}]
    assert project(rows, plan) == [{"title": "short"}]
    for bad in [{"fields": ["private"]}, {"limit": 99}, {"limit": True}, {"descending": 1},
                {"table": "other"}, {"order_by": "other"}, {"code": "arbitrary"}]:
        with pytest.raises(ValueError):
            music.parse_plan(json.dumps(QUERY | bad))


@pytest.mark.asyncio
async def test_model_failure_is_not_a_submitted_answer(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "no-live-call")
    monkeypatch.setattr(trial, "revision", lambda: {})
    out = tmp_path / "trial"

    async def solve(root, output, ask):
        await ask("bounded public input")

    async def refused(case, step, **kwargs):
        assert kwargs == dict(max_calls=1, retries=0, formal_gpt=True, url=None, model_name="gpt-6.2-sol")
        assert case.message() == "bounded public input"
        step.mkdir()
        return dict(adapter_calls=1, model_inputs=[dict(provider_failure="insufficient_quota")],
                    status="failed", elapsed_sec=0, tool_actions=0, tasks=[])

    monkeypatch.setattr(music, "solve", solve)
    monkeypatch.setattr(trial, "run_case", refused)
    with pytest.raises(RuntimeError):
        await trial.solve("appworld", tmp_path, out)
    result = json.loads((out / "summary.json").read_bytes())
    assert result["status"] == "provider_unavailable" and result["score"] is None
    assert result["model_calls"] == 1 and result["denominator"] == 1
    with pytest.raises(FileExistsError):
        await trial.solve("appworld", tmp_path, out)
    assert not (out / "grade.json").exists()


@pytest.mark.asyncio
async def test_grade_rejects_keys_changes_and_unavailable_judge(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "never-forward")
    monkeypatch.delenv("OPENAI_OFFICIAL_KEY", raising=False)
    artifact = tmp_path / "submission.json"
    artifact.write_text("{}")
    summary = dict(suite="appworld", task=music.TASK, status="submitted",
                   submission_sha256=trial.ensure_artifact(tmp_path, "appworld"))
    trial.write_json(tmp_path / "summary.json", summary)
    with pytest.raises(ValueError, match="without model keys"):
        await trial.grade(tmp_path, tmp_path)
    monkeypatch.delenv("OPENAI_API_KEY")
    artifact.write_text("changed")
    with pytest.raises(ValueError, match="changed artifact"):
        await trial.grade(tmp_path, tmp_path)
    artifact.write_text("{}")
    decisions = iter([False, True])

    async def decide(root, out):
        return dict(graded=next(decisions), passed=False, judge="mock")

    monkeypatch.setattr(music, "grade", decide)
    with pytest.raises(ValueError, match="definitive"):
        await trial.grade(tmp_path, tmp_path)
    assert not (tmp_path / "grade.json").exists()
    assert not (await trial.grade(tmp_path, tmp_path))["passed"]
    with pytest.raises(FileExistsError):
        await trial.grade(tmp_path, tmp_path)


def test_exhausted_budget_and_large_prompts_never_dispatch(tmp_path):
    before = set(tmp_path.iterdir())
    turns = trial.ProductTurns(tmp_path)
    with pytest.raises(ValueError, match="length"):
        asyncio.run(turns.ask("x" * 8001))
    turns.remaining = 0
    with pytest.raises(ValueError, match="exhausted"):
        asyncio.run(turns.ask("question"))
    assert before == set(tmp_path.iterdir())


def test_version_probe_does_not_forward_model_credentials(monkeypatch):
    from environments.benchmarks.harness_product import __main__ as cli

    monkeypatch.setenv("OPENAI_API_KEY", "local-test-value")
    monkeypatch.setenv("OPENAI_OFFICIAL_KEY", "local-test-value")
    monkeypatch.setenv("DARA_EVAL_GIT", str(cli.Path(__file__).resolve().parent / "git"))
    commands = []

    def capture(argv, *, cwd, env, timeout):
        assert cli.Path(argv[0]).is_absolute()
        assert "OPENAI_API_KEY" not in env and "OPENAI_OFFICIAL_KEY" not in env
        commands.append(argv[1])
        return b"abcdef" if argv[1] == "rev-parse" else b""

    monkeypatch.setattr(cli.subprocess, "check_output", capture)
    monkeypatch.setattr(cli.platform, "platform", lambda: "offline")
    assert cli.revision()["commit"] == "abcdef"
    assert commands == ["rev-parse", "diff", "ls-files"]
