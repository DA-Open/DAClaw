from io import StringIO
import json
import sqlite3

import pytest

from environments.benchmarks.harness_product import personal_live
from environments.benchmarks.harness_product.personal_live_native import _readonly_sql, _request
from harness.runtime.models import ScriptedModelAdapter, result_step


@pytest.mark.asyncio
async def test_role_local_text_keeps_native_action_without_adding_tools():
    def reply(context):
        assert context.task_id == "proactive-observe"
        assert context.tool_specs == []
        assert [row["content"] for row in context.messages] == ["Policy", "Current observable event"]
        return result_step('Action: {"action":"wait","action_input":{}}')

    decide = personal_live.dara_text(ScriptedModelAdapter([reply]))
    view = {"role": "observe", "messages": [
        {"role": "system", "content": "Policy"},
        {"role": "user", "content": "Current observable event"},
    ]}
    assert await decide(view) == 'Action: {"action":"wait","action_input":{}}'
    with pytest.raises(ValueError, match="unexpected message"):
        await decide({"role": "execute", "messages": [{"role": "tool", "content": "unsupported"}]})


def test_pare_native_request_exposes_only_role_messages_and_applies_stops(monkeypatch):
    monkeypatch.setattr("sys.stdin", StringIO(json.dumps({"text": "Action: {}<end_action>ignored"}) + "\n"))
    wire = StringIO()
    result = _request(wire, "execute", [
        {"role": "user", "content": "Approved", "private_oracle": "hidden"},
        {"role": "tool-call", "content": "Call app tool"},
        {"role": "tool-response", "content": "Tool result"},
    ], stops=["<end_action>"])
    assert result == "Action: {}"
    assert json.loads(wire.getvalue())["messages"] == [
        {"role": "user", "content": "Approved"},
        {"role": "assistant", "content": "Call app tool"},
        {"role": "user", "content": "Tool result"},
    ]
    with pytest.raises(ValueError, match="non-text"):
        _request(wire, "execute", [{"role": "user", "content": "Image", "attachments": [object()]}])


def test_halo_inspection_database_can_read_but_cannot_modify():
    with sqlite3.connect(":memory:") as connection:
        connection.execute("CREATE TABLE local_record (datum TEXT)")
        connection.execute("INSERT INTO local_record VALUES ('before')")
        connection.commit()
        connection.set_authorizer(_readonly_sql)
        assert connection.execute("SELECT datum FROM local_record").fetchone() == ("before",)
        assert connection.execute("PRAGMA table_info(local_record)").fetchone()[1] == "datum"
        with pytest.raises(sqlite3.DatabaseError, match="not authorized"):
            connection.execute("UPDATE local_record SET datum = 'changed'")
        assert connection.execute("SELECT datum FROM local_record").fetchone() == ("before",)


@pytest.mark.asyncio
async def test_requires_separate_role_callbacks_before_start(tmp_path):
    with pytest.raises(ValueError, match="invalid proactive"):
        await personal_live.run_live("pare", tmp_path, tmp_path / "output", case="some-case",
                                     callbacks={"observe": lambda _view: None})
    assert not (tmp_path / "output").exists()
