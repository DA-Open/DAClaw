"""Regression checks for the offline Gaia2-CLI proof boundary."""

from hashlib import sha256
import sys
from types import SimpleNamespace
from zipfile import ZipFile

import pytest

from environments.benchmarks.harness_product import gaia2_native as native
from environments.benchmarks.harness_product import gaia2_native_data as data
from environments.benchmarks.harness_product import gaia2_native_worker as worker


@pytest.mark.parametrize(("status", "native_result", "executed", "fallbacks", "score"), [
    ("complete", {"success": True}, True, 0, True),
    ("stopped", {"success": False}, True, 0, False),
    ("complete", {"success": True}, True, 1, None),
    ("complete", {"success": True, "inconclusive": True}, True, 0, None),
    ("running", {"success": True}, True, 0, None),
    ("complete", {"success": True}, False, 0, None),
    ("complete", {}, True, 0, None),
])
def test_only_complete_native_judgments_are_scored(status, native_result, executed, fallbacks, score):
    receipt = worker._score({"status": status, "judgment": native_result}, executed, fallbacks)
    assert receipt["graded"] is (score is not None)
    assert receipt["passed"] is score
    assert receipt["soft_checks_without_model"] == fallbacks


def test_fallback_observer_retains_original_decisions():
    verdicts = iter([(True, "", ""), (True, "no LLM, hard-only", ""), (None, "inconclusive", "")])
    comparer = SimpleNamespace(soft_compare=lambda: next(verdicts))
    observed = worker._observe_soft_fallback(comparer)
    assert comparer.soft_compare() == (True, "", "")
    assert comparer.soft_compare() == (True, "no LLM, hard-only", "")
    assert comparer.soft_compare() == (None, "inconclusive", "")
    assert len(observed) == 1


def test_live_cli_types_and_option_injection_are_bounded():
    fields = [{"name": "title", "required": True, "type": "text"},
              {"name": "attendees", "required": False, "type": "text"}]
    app = worker.command_line("calendar", "add-event", fields,
                              {"title": "--dry-run; echo no", "attendees": ["Ada"]})
    assert app == ["calendar", "add-event", "--title=--dry-run; echo no", '--attendees=["Ada"]']
    with pytest.raises(ValueError):
        worker.command_line("calendar", "add-event", fields, {"title": "meeting", "oracle": True})
    with pytest.raises(ValueError):
        worker.command_line("../calendar", "add-event", fields, {"title": "meeting"})


def test_missing_files_only_gate_controls_using_cloud_drive(tmp_path, monkeypatch):
    monkeypatch.setattr(worker, "_BACKING", tmp_path)
    scenario = {"apps": [{"name": "Drive", "class_name": "CloudDriveApp", "app_state": {
        "files": {"root": {"children": [{"real_path": "no-official-copy.xlsx"}]}},
    }}], "events": [{"event_type": "AGENT", "action": {"app": "Drive", "function": "read"}}]}
    args = scenario, {"Drive": "CloudDriveApp"}, {"CloudDriveApp": "cloud-drive"}
    with pytest.raises(ValueError, match="backing files"):
        worker._check_backing(*args, "oracle")
    negative = worker._check_backing(*args, "reply-only")
    assert negative["filesystem_backing_missing"] == 1 and not negative["cloud_drive_used_by_control"]
    scenario["events"][0]["event_type"] = "ENV"
    with pytest.raises(ValueError, match="backing files"):
        worker._check_backing(*args, "reply-only")


def test_pinned_upstream_tree_rejects_forked_or_extra_code(tmp_path, monkeypatch):
    stem = "meta-agents-research-environments-" + data.SOURCE_COMMIT
    source = tmp_path / "gaia2" / stem / "gaia2-cli"
    relative = "cli/gaia2_cli/probe.py"
    module = source / relative
    module.parent.mkdir(parents=True)
    module.write_bytes(b"pass\n")
    archive = tmp_path / "gaia2.zip"
    with ZipFile(archive, "w") as bundle:
        bundle.writestr(f"{stem}/gaia2-cli/{relative}", module.read_bytes())
    monkeypatch.setattr(data, "_SOURCE_SHA", sha256(archive.read_bytes()).hexdigest())
    assert data.source_path(tmp_path) == source.resolve()
    module.with_name("untracked.py").write_bytes(b"pass\n")
    with pytest.raises(ValueError, match="pinned"):
        data.source_path(tmp_path)


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux bubblewrap path handling")
def test_isolated_spawn_retains_runtime_paths_and_omits_credentials(tmp_path, monkeypatch):
    python_home = tmp_path / "python-base"
    alias = tmp_path / "python-alias"
    venv = tmp_path / "venv"
    (python_home / "bin").mkdir(parents=True)
    alias.symlink_to(python_home, target_is_directory=True)
    (venv / "bin").mkdir(parents=True)
    (venv / "bin" / "gaia2-init").touch()
    (venv / "bin" / "python").symlink_to(alias / "bin" / "python3.12")
    monkeypatch.setattr(native.sys, "prefix", str(venv))
    monkeypatch.setattr(native.sys, "base_prefix", str(python_home))
    monkeypatch.setenv("OPENAI_API_KEY", "test-token-not-for-subprocess")
    args = native._sandbox(tmp_path / "data", tmp_path / "source", tmp_path / "clock", None)
    assert "--unshare-all" in args and "--clearenv" in args
    assert "OPENAI_API_KEY" not in args and "test-token-not-for-subprocess" not in args
    index = args.index(str(alias))
    assert args[index - 2:index] == ["--ro-bind", str(python_home)]
    assert args[-2] == str(venv / "bin" / "python")


def test_private_judge_is_unavailable_until_turn_submission(monkeypatch):
    from io import BytesIO

    emitted = []
    judge = worker._TurnJudge(emitted.append)
    assert judge([])[0] is None and judge.failed and not emitted
    judge = worker._TurnJudge(emitted.append)
    judge.enabled = True
    monkeypatch.setattr(worker.sys, "stdin", SimpleNamespace(buffer=BytesIO(
        b'{"judge_reply":"[[False]]"}\n{"name":"finish"}\n')))
    assert judge(["private"])[0] == "[[False]]"
    assert not judge.failed and emitted == [{"judge_request": ["private"]}]
    assert judge([])[0] is None and judge.failed


@pytest.mark.asyncio
async def test_gaia_judge_protocol_never_returns_criteria_to_agent(monkeypatch):
    from unittest.mock import AsyncMock, Mock
    from environments.benchmarks.harness_product import gaia2_native_product as gaia

    prompt = b'{"judge_request":[{"role":"user","content":"private"}]}\n'
    response = b'{"final":{"passed":false}}\n'
    stream = AsyncMock(side_effect=[prompt, prompt, response])
    process = SimpleNamespace(stdout=SimpleNamespace(readline=stream),
                              stdin=SimpleNamespace(write=Mock(), drain=AsyncMock()))
    judge = AsyncMock(return_value="[[False]]")
    monkeypatch.setattr(gaia, "_judge_reply", judge)
    with pytest.raises(ConnectionError):
        await gaia._receive(process)
    judge.assert_not_awaited()
    result = await gaia._receive(process, judge_summary={})
    assert result == {"final": {"passed": False}}
    judge.assert_awaited_once()
    process.stdin.write.assert_called_once_with(b'{"judge_reply": "[[False]]"}\n')


def test_contacts_offset_window_is_not_a_complete_collection():
    rows = [{"contact_id": "c1"}, {"contact_id": "c2"}]
    window = {"contacts": rows, "metadata": {"range": [2, 4], "total": 5}}
    assert worker._contact_window("contacts.get-contacts", {"offset": 2}, window) == (
        rows, {"range": [2, 4], "total": 5, "next_offset": 4})
    assert worker._contact_window("contacts.get-contacts", {}, window) is None
    assert worker._contact_window("other.get-contacts", {"offset": 2}, window) is None
    window["metadata"]["total"] = 4
    assert worker._contact_window("contacts.get-contacts", {"offset": 2}, window)[1]["next_offset"] is None
    window["metadata"]["range"] = [2, 3]
    assert worker._contact_window("contacts.get-contacts", {"offset": 2}, window) is None


def test_multiturn_judge_returns_the_pipe_before_the_next_action(monkeypatch):
    from io import BytesIO
    import json
    from threading import Thread
    from queue import Queue

    wire = BytesIO(b'{"judge_reply":"one"}\n{"name":"wait","arguments":{}}\n{"judge_reply":"two"}\n')
    monkeypatch.setattr(worker.sys, "stdin", SimpleNamespace(buffer=wire))
    requests = Queue()
    private = []
    judge = worker._TurnJudge(private.append)

    def evaluate(index, events):
        reply, _ = native_judge._llm_checkers([f"private-{index}"])
        return SimpleNamespace(success=reply == events[0], inconclusive=False)

    native_judge = SimpleNamespace(judge_turn=evaluate)
    processor = SimpleNamespace(_judge=native_judge, nb_turns=2)
    judge.attach(processor, SimpleNamespace(build_llm_checkers=lambda fn: fn))
    channel = SimpleNamespace(send_response=requests.put)

    def daemon():
        for index in range(2):
            native_judge.judge_turn(index, [requests.get(timeout=5)])

    thread = Thread(target=daemon, daemon=True)
    thread.start()
    judge.submit(channel, thread, "one")
    assert thread.is_alive() and not judge.enabled
    assert judge.verdicts == [True] and not judge.failed
    assert json.loads(wire.readline())["name"] == "wait"
    judge.submit(channel, thread, "two")
    assert not thread.is_alive() and not judge.enabled
    assert judge.verdicts == [True, True] and judge.calls == 2 and not judge.failed
    assert private == [{"judge_request": ["private-0"]}, {"judge_request": ["private-1"]}]


def test_turn_judge_rejects_reordered_or_over_budget_checks():
    native_judge = SimpleNamespace(judge_turn=lambda *_: pytest.fail("unexpected native call"))
    judge = worker._TurnJudge(lambda *_: pytest.fail("unexpected private request"))
    judge.attach(SimpleNamespace(_judge=native_judge, nb_turns=2),
                 SimpleNamespace(build_llm_checkers=lambda fn: fn))
    judge.enabled = True
    with pytest.raises(worker._Unavailable, match="sequence"):
        native_judge.judge_turn(1, [])
    assert judge.failed and not judge.verdicts and judge.completed.is_set() and not judge.enabled
    judge = worker._TurnJudge(lambda *_: pytest.fail("unexpected private request"))
    judge.enabled, judge.calls = True, 8
    assert judge([]) == (None, {}) and judge.failed and judge.calls == 8
