"""Offline tests for the OfficeQA benchmark adapter."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

from environments.benchmarks.officeqa import bench, runner, reward


def _write_questions(path: Path, rows: list[dict]) -> Path:
    header = "uid,question,answer,source_docs,source_files,difficulty\n"
    lines = []
    for row in rows:
        lines.append(
            ",".join(
                f'"{str(row.get(key, "")).replace(chr(34), chr(34) * 2)}"'
                for key in ("uid", "question", "answer", "source_docs", "source_files", "difficulty")
            )
        )
    path.write_text(header + "\n".join(lines) + "\n", encoding="utf-8")
    return path


def _cfg(tmp_path: Path, *, corpus_dir: Path, questions_file: Path, **agent) -> dict:
    cfg = {
        "data": {
            "subset": "pro",
            "questions_file": str(questions_file),
            "corpus_dir": str(corpus_dir),
        },
        "paths": {"bench_root": str(tmp_path / "bench"), "daclaw_env_file": str(tmp_path / ".env")},
        "agent": {
            "base_url": "http://127.0.0.1:1/v1",
            "model": "fake-model",
            "api_key_env": "OFFICEQA_TEST_KEY",
            "max_agent_turns": 4,
            "agent_temperature": 1.0,
            "max_token_length": None,
            "extra_body": None,
            "enabled_toolsets": ["terminal", "file"],
            "terminal_backend": "local",
            "system_prompt": None,
        },
        "scoring": {"tolerance": 0.0, "report_tolerances": [0.0, 0.01]},
        "run": {
            "task_timeout": 30,
            "max_retries": 1,
            "workers": 1,
            "keep_workspaces": False,
            "sample_size": 0,
            "sample_seed": 7,
            "limit": 0,
            "uids": [],
            "difficulty": "",
        },
    }
    cfg["agent"].update(agent)
    return cfg


class _FakeCompletions:
    def __init__(self, script):
        self.script = list(script)
        self.calls = []

    async def create(self, **kwargs):
        self.calls.append(kwargs)
        step = self.script.pop(0)
        if isinstance(step, Exception):
            raise step
        return step


class _FakeClient:
    def __init__(self, script):
        self.completions = _FakeCompletions(script)
        self.chat = SimpleNamespace(completions=self.completions)


def _response(content="", tool_calls=None, prompt_tokens=10, completion_tokens=5):
    message = SimpleNamespace(content=content, tool_calls=tool_calls)
    usage = SimpleNamespace(prompt_tokens=prompt_tokens, completion_tokens=completion_tokens)
    return SimpleNamespace(choices=[SimpleNamespace(message=message)], usage=usage)


def _tool_call(call_id, name, arguments):
    return SimpleNamespace(
        id=call_id,
        type="function",
        function=SimpleNamespace(name=name, arguments=json.dumps(arguments)),
    )


# ---------------------------------------------------------------- official scorer


def test_official_reward_scoring_examples():
    assert reward.score_answer("123.45", "123.45", 0.01) == 1.0
    assert reward.score_answer("543 million", "543 million", 0.0) == 1.0
    assert reward.score_answer("100", "101", 0.0) == 0.0
    assert reward.score_answer("100", "101", 0.01) == 1.0
    assert reward.score_answer("2,602", "reasoning... <FINAL_ANSWER>2,602</FINAL_ANSWER>", 0.0) == 1.0
    assert reward.score_answer("March 1977", "March 1977", 0.0) == 1.0
    assert reward.score_answer("March 1977", "April 1977", 0.0) == 0.0
    assert reward.score_answer("$7,046,001.98", "$7,046,001.98", 0.0) == 1.0
    assert (
        reward.score_answer(
            "[Massachusetts, 0.866]",
            "Massachusetts, with a ratio of 0.866",
            0.0,
        )
        == 1.0
    )
    # Direct-answer guard: multiple answer numbers / oversized reply are rejected.
    assert reward.score_answer("2,602", "2,602 or 2,603", 1.0) == 0.0
    assert reward.score_answer("42", "4" * 260, 1.0) == 0.0


# ---------------------------------------------------------------- data selection


def test_load_and_select_questions(tmp_path):
    questions = _write_questions(
        tmp_path / "q.csv",
        [
            {"uid": "UID0003", "question": "Q3?", "answer": "3", "difficulty": "hard", "source_files": "b.txt"},
            {"uid": "UID0001", "question": "Q1?", "answer": "1", "difficulty": "easy", "source_files": "a.txt"},
            {"uid": "UID0002", "question": "Q2?", "answer": "2", "difficulty": "hard", "source_files": "c.txt"},
        ],
    )
    rows = runner.load_questions(str(questions))
    assert [r["uid"] for r in rows] == ["UID0003", "UID0001", "UID0002"]

    selected = runner.select_questions(rows, uids=["UID0002", "UID0001"])
    assert [r["uid"] for r in selected] == ["UID0002", "UID0001"]

    assert [r["uid"] for r in runner.select_questions(rows, difficulty="hard")] == ["UID0003", "UID0002"]
    assert [r["uid"] for r in runner.select_questions(rows, limit=2)] == ["UID0003", "UID0001"]
    a = runner.select_questions(rows, sample_size=2, sample_seed=7)
    b = runner.select_questions(rows, sample_size=2, sample_seed=7)
    assert [r["uid"] for r in a] == [r["uid"] for r in b]
    assert len(a) == 2


# ---------------------------------------------------------------- end to end


def test_run_task_executes_tool_and_scores_answer(tmp_path):
    corpus = tmp_path / "corpus"
    corpus.mkdir()
    (corpus / "treasury_bulletin_1941_01.txt").write_text(
        "Total national defense expenditures: 42 million.\n", encoding="utf-8"
    )
    questions = _write_questions(
        tmp_path / "q.csv",
        [
            {
                "uid": "UID0001",
                "question": "What were total defense expenditures?\nPlease provide a precise and concise answer.",
                "answer": "42 million",
                "difficulty": "hard",
                "source_files": "treasury_bulletin_1941_01.txt",
            }
        ],
    )
    row = runner.load_questions(str(questions))[0]
    client = _FakeClient(
        [
            _response(
                "",
                tool_calls=[
                    _tool_call(
                        "call_1",
                        "read_file",
                        {"path": "corpus/treasury_bulletin_1941_01.txt"},
                    )
                ],
            ),
            _response("The table reports 42 million.\n<FINAL_ANSWER>42 million</FINAL_ANSWER>"),
        ]
    )
    cfg = _cfg(tmp_path, corpus_dir=corpus, questions_file=questions)
    run_dir = tmp_path / "bench" / "runs" / "test"
    rec = asyncio.run(runner.run_task(row, cfg, run_dir / "UID0001", client))

    assert rec["status"] == "ok"
    assert rec["passed"] is True
    assert rec["score"] == 1.0
    assert rec["predicted_answer"] == "42 million"
    assert rec["turns_used"] == 2
    assert rec["finished_naturally"] is True
    assert rec["usage"]["prompt_tokens"] == 20
    assert rec["usage"]["completion_tokens"] == 10
    assert rec["tool_errors"] == []
    assert (run_dir / "UID0001" / "result.json").is_file()

    messages = json.loads((run_dir / "UID0001" / "messages.json").read_text(encoding="utf-8"))
    tool_messages = [m for m in messages if m.get("role") == "tool"]
    assert tool_messages and "42 million" in tool_messages[0]["content"]
    assert client.completions.calls[0]["model"] == "fake-model"
    assert client.completions.calls[0]["messages"][0]["role"] == "system"
    # Workspace is cleaned up by default.
    assert not any((Path(cfg["paths"]["bench_root"]) / "work").glob("officeqa-UID0001-*"))

    summary = runner.write_summary(run_dir, cfg)
    assert summary["n_total"] == 1
    assert summary["n_scored"] == 1
    assert summary["n_passed"] == 1
    assert summary["accuracy"] == 100.0
    assert summary["accuracy_by_tolerance"]["0.01"] == 100.0
    assert (run_dir / "summary.csv").is_file()
    assert (run_dir / "summary.json").is_file()


def test_run_task_api_error_is_not_scored(tmp_path):
    corpus = tmp_path / "corpus"
    corpus.mkdir()
    (corpus / "doc.txt").write_text("unused", encoding="utf-8")
    questions = _write_questions(
        tmp_path / "q.csv",
        [{"uid": "UID0002", "question": "Q?", "answer": "1", "difficulty": "hard"}],
    )
    row = runner.load_questions(str(questions))[0]
    client = _FakeClient([RuntimeError("boom"), RuntimeError("boom")])
    cfg = _cfg(tmp_path, corpus_dir=corpus, questions_file=questions)
    rec = asyncio.run(runner.run_task(row, cfg, tmp_path / "run" / "UID0002", client))
    assert rec["status"] == "error"
    assert rec["score"] is None and rec["passed"] is None
    assert "api_error" in rec["error"]

    summary = runner.write_summary(tmp_path / "run", cfg)
    assert summary["n_total"] == 1
    assert summary["n_scored"] == 0
    assert summary["n_errors"] == 1
    assert summary["accuracy"] is None


def test_builtin_prompt_requests_final_answer_tag():
    assert "<FINAL_ANSWER>" in runner.DEFAULT_SYSTEM_PROMPT
    assert "corpus/" in runner.DEFAULT_SYSTEM_PROMPT


def test_cli_sample_uses_config(tmp_path):
    questions = _write_questions(
        tmp_path / "q.csv",
        [{"uid": "UID0001", "question": "What is 42?", "answer": "42", "difficulty": "hard"}],
    )
    corpus = tmp_path / "corpus"
    corpus.mkdir()
    cfg_file = tmp_path / "cfg.yaml"
    cfg_file.write_text(
        f"data:\n  subset: pro\n  questions_file: {questions}\n  corpus_dir: {corpus}\n"
        f"paths:\n  bench_root: {tmp_path / 'bench'}\n",
        encoding="utf-8",
    )
    assert bench.main(["sample", "--config", str(cfg_file), "--limit", "1"]) == 0


def test_cli_run_resume_and_model_mismatch(tmp_path, monkeypatch):
    import openai

    questions = _write_questions(
        tmp_path / "q.csv",
        [
            {"uid": "UID0001", "question": "Q1?", "answer": "1", "difficulty": "hard"},
            {"uid": "UID0002", "question": "Q2?", "answer": "2", "difficulty": "hard"},
        ],
    )
    corpus = tmp_path / "corpus"
    corpus.mkdir()
    cfg_file = tmp_path / "cfg.yaml"
    cfg_file.write_text(
        "data:\n  subset: pro\n"
        f"  questions_file: {questions}\n  corpus_dir: {corpus}\n"
        f"paths:\n  bench_root: {tmp_path / 'bench'}\n"
        "agent:\n  model: fake-model\n  base_url: http://127.0.0.1:1/v1\n"
        "  api_key_env: OFFICEQA_TEST_KEY\n  enabled_toolsets: [terminal, file]\n"
        "scoring:\n  tolerance: 0.0\n  report_tolerances: [0.0, 0.01]\n"
        "run:\n  workers: 1\n  max_retries: 1\n  task_timeout: 30\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("OFFICEQA_TEST_KEY", "test-key-not-real")

    class _FakeAsyncOpenAI:
        def __init__(self, **kwargs):
            self.kwargs = kwargs

        async def close(self):
            return None

    calls = []

    async def fake_run_task(row, cfg, out_dir, client):
        calls.append(row["uid"])
        out_dir.mkdir(parents=True, exist_ok=True)
        rec = {
            "uid": row["uid"],
            "status": "ok",
            "passed": True,
            "score": 1.0,
            "scores": {"0.0": 1.0, "0.01": 1.0},
            "difficulty": row["difficulty"],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1},
        }
        (out_dir / "result.json").write_text(json.dumps(rec), encoding="utf-8")
        return rec

    monkeypatch.setattr(openai, "AsyncOpenAI", _FakeAsyncOpenAI)
    monkeypatch.setattr(runner, "run_task", fake_run_task)

    assert bench.main(["run", "--config", str(cfg_file), "--name", "t1", "--limit", "1"]) == 0
    assert calls == ["UID0001"]
    run_dir = tmp_path / "bench" / "runs" / "t1"
    cfg_out = json.loads((run_dir / "config.json").read_text(encoding="utf-8"))
    assert [s["uid"] for s in cfg_out["selected"]] == ["UID0001"]
    assert cfg_out["agent"]["model"] == "fake-model"
    assert "test-key-not-real" not in (run_dir / "config.json").read_text(encoding="utf-8")
    summary = json.loads((run_dir / "summary.json").read_text(encoding="utf-8"))
    assert summary["accuracy"] == 100.0

    # Same run resumes: the already-ok task is skipped.
    assert bench.main(["run", "--config", str(cfg_file), "--name", "t1", "--limit", "1"]) == 0
    assert calls == ["UID0001"]

    # Switching models on the same run name is rejected unless --force.
    assert (
        bench.main(
            ["run", "--config", str(cfg_file), "--name", "t1", "--model", "other-model", "--limit", "1"]
        )
        == 2
    )
    assert bench.main(["summary", "--config", str(cfg_file), "--name", "t1"]) == 0
