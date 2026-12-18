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
