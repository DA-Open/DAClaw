"""Agent feedback must be advisory and derived only from visible requests and receipts."""
from contextlib import asynccontextmanager, nullcontext
import json
from types import SimpleNamespace

import pytest

from environments.benchmarks.harness_product import appworld_official as app
from environments.benchmarks.harness_product.interactive_generate import _PareHistory
from environments.benchmarks.harness_product.product import RecordingModel
from harness.runtime.models import ScriptedModelAdapter, result_step


def test_public_signatures_follow_visible_list_and_do_not_include_example_or_secret_values(tmp_path):
    folder = tmp_path / "appworld/data/api_docs/standard"
    folder.mkdir(parents=True)
    params = [{"name": "username", "required": True, "description": "Your phone number."},
              {"name": "limit", "required": False, "default": "private example"}]
    (folder / "albums.json").write_text(json.dumps({
        "login": {"parameters": params}, "not_listed": {"parameters": []}}))
    req = {"arguments": {"app_name": "albums"}}
    receipt = {"method": "api_docs.show_api_descriptions", "result": '[{"name":"login"},{"name":"unknown"}]'}
    shown = set()
    assert app._public_signatures(tmp_path, req, dict(receipt, result="error"), shown) == []
    assert app._public_signatures(tmp_path, req, dict(receipt, method="albums.show_list"), shown) == []
    assert app._public_signatures(tmp_path, req, receipt, shown) == [
        "login(username,limit?) username: Your phone number."]
    assert app._public_signatures(tmp_path, req, receipt, shown) == []
    assert app._public_signatures(tmp_path, {"arguments": {"app_name": "../albums"}}, receipt, set()) == []


def test_appworld_read_diagnostics_require_a_disclosed_signature_and_do_not_fill_values(tmp_path):
    directory = tmp_path / "appworld/data/api_docs/standard"
    directory.mkdir(parents=True)
    params = [{"name": "ticket", "required": True}, {"name": "page", "required": False}]
    (directory / "trains.json").write_text(json.dumps({
        "lookup": {"method": "GET", "parameters": params},
        "reserve": {"method": "POST", "parameters": params},
        "other": {"method": "GET", "parameters": params}}))
    catalog_request = {"arguments": {"app_name": "trains"}}
    result = {"method": "api_docs.show_api_descriptions", "result": '[{"name":"lookup"},{"name":"reserve"}]'}
    request = {"app": "trains", "method": "lookup", "arguments": {"page": "private"}}
    requirements = {}
    assert app._request_issue(request, "trains.lookup", requirements) is None
    app._public_signatures(tmp_path, catalog_request, result, set(), required_reads=requirements)
    issue = app._request_issue(request, "trains.lookup", requirements)
    assert "ticket" in issue and "private" not in issue and "page" not in issue
    assert "single read" in issue and "top-level each" in issue
    assert request["arguments"] == {"page": "private"}
    batch = dict(request, each=[{"ticket": "one"}, {"ticket": "two"}])
    assert app._request_issue(batch, "trains.lookup", requirements, api_requests=2) is None
    for name in ("reserve", "other"):
        assert app._request_issue(dict(request, method=name), "trains." + name, requirements) is None
    assert app._request_issue(dict(request, arguments={"ticket": "value"}), "trains.lookup", requirements) is None


def test_appworld_rejected_api_and_duplicate_receipts_have_distinct_advice():
    trace = app._AppProgress()
    assert trace.record(None, "a", "error", 10) == ["invalid_operation"]
    assert trace.record(None, "a", "error", 9) == ["invalid_operation"]
    assert trace.record("albums.show_tracks", "first", "page", 8) == []
    assert trace.record("albums.show_tracks", "second", "page", 7) == []
    assert trace.record("albums.show_tracks", "first", "updated", 6) == []
    assert trace.record("albums.show_tracks", "first", "updated", 5) == ["no_new_result"]
    assert app._AppProgress().record("albums.show_tracks", "first", "page", 5) == []


def test_appworld_activity_is_not_completion_and_final_call_remains_reserved():
    trace = app._AppProgress()
    trace.record("api_docs.show_api_doc", "doc", "details", 7)
    trace.record("supervisor.show_account_passwords", "credentials", "secret", 6)
    trace.record("albums.login", "login", "token", 5)
    flags = trace.record("albums.show_tracks", "lookup", "private", 4)
    assert flags == ["lookup_only"]
    assert "If" in app._ADVICE[flags[0]] and "authorized" in app._ADVICE[flags[0]]
    assert trace.record("albums.add_track", "change", "rejected", 3) == ["check_effect"]
    assert trace.record("albums.show_tracks", "lookup", "private", 2) == ["no_new_result", "check_effect"]
    assert trace.record(None, "bad", "error", 1) == []
    assert trace.record("supervisor.complete_task", "submit", "final", 0) == []


def _action(tool):
    return "Action: " + json.dumps({"action": tool, "action_input": {"text": "private fixture"}})


@pytest.mark.parametrize("role", ["execute", "observe"])
def test_pare_bad_wire_requests_one_role_local_format_reminder(role):
    history = _PareHistory()
    original = [{"role": "user", "content": "fresh simulator view"}]
    prompt = history.execution if role == "execute" else history.observe
    history.record("<｜｜DSML｜｜ calls><invoke>fixture-secret</invoke>", role)
    corrected = prompt(original)
    assert corrected[:-1] == original and len(original) == 1
    note = corrected[-1]["content"]
    assert "Action:" in note and "action_input" in note and "fixture-secret" not in note
    assert history.execute_requests == 0
    history.record(_action("Records__list_entries"), role)
    assert prompt(original) is original


def test_pare_communication_requires_separate_target_evidence_only_in_current_execution():
    history = _PareHistory()
    original = [{"role": "user", "content": "state"}]
    history.record(_action("Messenger__send_message"))
    history.record(_action("Messenger__list_messages"))
    note = history.execution(original)[-1]["content"]
    assert "communication" in note and "target" in note and "authorized" in note
    assert "private fixture" not in note and "Messenger" not in note
    history.record(_action("Records__update_entry"))
    check = history.execution(original)[-1]["content"]
    assert "receipt" in check and "communication" not in check
    history.observe(original)
    assert history.execution(original) is original


def test_pare_no_role_crossover_after_malformed_output():
    history = _PareHistory()
    history.record("unexpected markup", "observe")
    original = [{"role": "user", "content": "new mode"}]
    assert history.execution(original) is original
    history.record("unparsed reply", "execute")
    assert history.observe(original) is original


@pytest.mark.asyncio
async def test_scripted_appworld_advice_keeps_original_receipts_attempts_and_outcome(monkeypatch, tmp_path):
    # Only the synthetic simulator and adapter are substituted. The runner,
    # Worker, measurement, request parser and score validation remain live.
    lookup = dict(app="albums", method="show_tracks", arguments={"limit": 1, "page": 2})
    reverse = dict(lookup, arguments={"page": 2, "limit": 1})
    submit = dict(app="supervisor", method="complete_task", arguments={"status": "fail"})
    requests = [dict(app="albums", method="not_available", arguments={}), lookup, reverse,
                dict(app="albums", method="add_track", arguments={}), lookup, submit]
    scripted = ScriptedModelAdapter([result_step(json.dumps(request)) for request in requests])
    model = RecordingModel(scripted, len(requests), ())
    sent = []

    @asynccontextmanager
    async def adapter(limit):
        assert limit == len(requests)
        yield model

    @asynccontextmanager
    async def bridge(root, mode, *args, **kwargs):
        async def exchange(request=None):
            if mode == "grade":
                return dict(judge=app.local_appworld.JUDGE, passed=False, criteria=1, passed_criteria=0)
            if request is None:
                return dict(version=app.APPWORLD_VERSION, methods=4, goal="Update album.", supervisor={})
            sent.append(request)
            name = request["method"]
            method = None if name == "not_available" else f"{request['app']}.{name}"
            return dict(method=method, completed=request == submit,
                        result="synthetic receipt" if name == "show_tracks" else "synthetic refusal")
        yield exchange

    monkeypatch.setattr(app, "formal_config", lambda: SimpleNamespace(provider="deepseek", model="fixture"))
    monkeypatch.setattr(app, "formal_model", adapter)
    monkeypatch.setattr(app, "bridge", bridge)
    monkeypatch.setattr(app, "stage", lambda *args: None)
    monkeypatch.setattr(app.local_appworld, "_manifest", lambda: (None, {}))
    for fn in ("_check_task", "_check_tree", "prepare"):
        monkeypatch.setattr(app.local_appworld, fn, lambda *args: None)
    monkeypatch.setattr(app.local_appworld, "_grader_inputs", lambda *args: nullcontext())
    out = tmp_path / "result"
    (tmp_path / "bank").mkdir()
    await app.run(SimpleNamespace(root=tmp_path / "bank", case="fixture", out=out, max_calls=len(requests)))
    assert sent == requests and len(model.calls) == len(requests)
    assert not json.loads((out / "grade.json").read_bytes())["passed"]
    assert "invalid_operation" in json.loads((out / "audit.json").read_bytes())["actions"][0]["assistant_checks"]
    turns = [json.loads(ctx.messages[-1]["content"]) for ctx in scripted.calls]
    assert app._ADVICE["invalid_operation"] in turns[1]["action_check"]
    assert "public API catalog" in turns[1]["request_issue"] and "not_available" not in turns[1]["request_issue"]
    assert turns[3]["result"] == "synthetic receipt"
    assert app._ADVICE["no_new_result"] in turns[3]["action_check"]
    assert app._ADVICE["check_effect"] in turns[4]["action_check"]
    assert "action_check" not in turns[-1] and "Last call" in turns[-1]["budget"]
