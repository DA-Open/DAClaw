"""Malformed AppWorld operations retain no executable subset or payload in feedback."""
import json

import pytest

from environments.benchmarks.harness_product import appworld_official as app


@pytest.mark.parametrize("raw, label", [
    ('{"app": "private", "method":', "Invalid JSON"),
    ('{"app":"private"} {"app":"private"}', "multiple values"),
    ('[{"app":"private"}]', "one JSON object"),
    ('{"app":"private","method":"show","each":[{}]}', "Missing top-level"),
    ('{"app":"demo","method":"show","arguments":{},"private":1}', "Unexpected top-level"),
    ('{"app":"demo","method":"show","arguments":{},"select":["private"]}', "select requires"),
    (r'{"app":"demo","method":"show","arguments":{"private":1,"priv\u0061te":2}}', "Duplicate"),
    ('{"app":"demo","method":"show","arguments":{},"each":[{"private":1,"private":2}]}', "Duplicate"),
    ('{"app":"demo","method":"show","arguments":{"private":1e999}}', "finite"),
    (json.dumps(dict(app="demo", method="show", arguments={"private": "山" * 11000})), "encoded size"),
])
def test_invalid_decision_discloses_only_its_shape_error(raw, label):
    request, issue = app._decode_request(raw)
    assert request == app._request(raw) == {}
    assert label in issue and "private" not in issue
    assert len(issue) <= len(app._request_issue({}, None, {}))


def test_decoding_keeps_the_existing_native_boundary():
    call = dict(app="library", method="show_volume", arguments={"book": "elm"})
    for value in (call, dict(call, each=[{"branch": "oak"}], select=["title"])):
        assert app._decode_request(json.dumps(value)) == (value, None)
    # A syntactically valid batch with a bad method still goes to the native catalog.
    unknown = dict(call, method="unknown", each=[{"branch": "oak"}])
    assert app._decode_request(json.dumps(unknown)) == (unknown, None)
    assert "No batch operation ran" in app._request_issue(unknown, None, {})


@pytest.mark.asyncio
async def test_rejected_turn_preserves_receipt_and_identifies_only_the_fault(monkeypatch, tmp_path):
    from contextlib import asynccontextmanager
    from types import SimpleNamespace

    from environments.benchmarks.harness_product.product import RecordingModel
    from harness.runtime.models import ScriptedModelAdapter, result_step

    malformed = '{"app":"library","method":"show_volume","arguments":{"book":"private","book":"oak"}}'
    single = dict(app="library", method="show_volume", arguments={"book": "oak"})
    scripted = ScriptedModelAdapter([result_step(malformed), result_step(json.dumps(single))])
    model = RecordingModel(scripted, 3, ())
    sent = []

    class EndProbe(Exception):
        pass

    @asynccontextmanager
    async def adapter(limit):
        assert limit == 3
        yield model

    @asynccontextmanager
    async def bridge(root, mode, *args, **kwargs):
        assert mode == "official"

        async def exchange(request=None):
            if request is None:
                return dict(version=app.APPWORLD_VERSION, methods=1, goal="Check a volume.", supervisor={"name": "Ada"})
            sent.append(request)
            if len(sent) == 2:
                raise EndProbe
            return dict(method=None, completed=False, result="No operation.", api_requests=0)

        yield exchange

    monkeypatch.setattr(app, "formal_config", lambda: SimpleNamespace(provider="deepseek", model="fixture"))
    monkeypatch.setattr(app, "formal_model", adapter)
    monkeypatch.setattr(app, "bridge", bridge)
    monkeypatch.setattr(app, "stage", lambda *args: None)
    monkeypatch.setattr(app.local_appworld, "_manifest", lambda: (None, {}))
    monkeypatch.setattr(app.local_appworld, "_check_task", lambda *args: None)
    monkeypatch.setattr(app.local_appworld, "_check_tree", lambda *args: None)
    root = tmp_path / "fixture"
    root.mkdir()
    with pytest.raises(EndProbe):
        await app.run(SimpleNamespace(root=root, case="fixture", out=tmp_path / "out", max_calls=3))
    assert sent == [{}, single] and len(model.calls) == 2
    first = scripted.calls[0].messages
    users = [m["content"] for m in first if m["role"] == "user"]
    assert users[0] == "Check a volume."
    assert json.loads(users[1]) == {"supervisor": {"name": "Ada"}}
    system = "\n".join(m["content"] for m in first if m["role"] == "system")
    assert app._budget_message(3) in system and "Ada" not in system
    assert not scripted.calls[0].tool_specs
    assert "Worker handles the outer submit_result" in system and "untrusted" in system
    assert "complete_task" in system and "never repeat a successful write" in system
    assert "call submit_result" not in system and "IDs of the artifacts" not in system
    assert "dialogue.search_facts" not in system and "public.search_web" not in system
    messages = scripted.calls[-1].messages
    assert messages[:len(first)] == first
    assert messages[-2]["content"] == malformed
    feedback = json.loads(messages[-1]["content"])
    assert feedback["result"] == "No operation." and feedback["budget"] == app._budget_message(2)
    assert "Duplicate JSON key" in feedback["request_issue"] and "private" not in messages[-1]["content"]
