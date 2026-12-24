from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from harness.contracts import ActionStatus, AgentRole
from harness.results.checkers.analysis_stack import StackSource, resolve_stack
from harness.tools import parse_executor as parser


@pytest.mark.asyncio
@pytest.mark.parametrize(("case", "error"), [
    ("valid", None),
    ("science", None),
    ("different_science", "science differs"),
    ("wrong_capability", "versioned analysis authority"),
    ("unexpected_full_csv", "differs from the registered action"),
    ("no_locked_version", "registered locked input versions"),
    ("unregistered_path", "registered locked input versions"),
    ("different_sql", "statement differs from the registered action"),
])
async def test_parser_daemon_checks_query_extensions_against_registered_authority(monkeypatch, case, error):
    paths = ["/data/early.csv", "/data/late.csv"]
    known = dict(zip(paths, ["a" * 64, "b" * 64]))
    goal = "逐行追加 early 和 late 的表。输出 station、quantity。"
    shape = resolve_stack(goal, [StackSource(alias, alias + ".csv", ("station", "quantity"))
                                 for alias in ("early", "late")])
    sql = "SELECT * FROM early UNION ALL SELECT * FROM late"
    validated = parser.Query(sources=[
        {"path": path, "kind": "csv", "primary": alias, "tables": None}
        for path, alias in zip(paths, ("early", "late"))
    ], statements=[sql], preview=2, rows=None, digests=known, isolate_network=True, full_csv=True,
        quality_review=True, stack_schema=shape).model_dump(mode="json")
    assert validated["stack_schema"]["stack"]["inputs"][0]["table"] == "early"

    action = SimpleNamespace(id="query", tool="data.query", read_only=True, status=ActionStatus.RUNNING, args_ref="args")
    task = SimpleNamespace(id="task", scope_id="scope", agent_role=AgentRole.MAIN, agent_profile_ref="main@1",
                           capability_ref="data_analysis@5")
    service = parser.Parser.__new__(parser.Parser)
    service.config = SimpleNamespace(policy_file=None)
    service.repos = SimpleNamespace(actions=SimpleNamespace(list_for_task=AsyncMock(return_value=[action])),
                                    subscriptions=None)
    service._live_task = AsyncMock(return_value=task)
    service._catalog = AsyncMock(return_value=known)
    service._json = AsyncMock(return_value={"sql": sql, "full_csv": case != "unexpected_full_csv"})
    service.agents = SimpleNamespace(resolve_ref=lambda _: SimpleNamespace(tool_policy_ref="policy"))
    decision = SimpleNamespace(allowed=True)
    monkeypatch.setattr(parser, "load_policy_file", lambda _: {})
    monkeypatch.setattr(parser, "user_grants", lambda _: {})
    monkeypatch.setattr(parser, "WhitelistPolicy", lambda **_: SimpleNamespace(
        check_tool=lambda *args, **kwargs: decision, check_path=lambda *args, **kwargs: decision))
    monkeypatch.setattr(parser, "ProactiveController", lambda *args, **kwargs: SimpleNamespace(transform_status=None))

    if case in {"science", "different_science", "wrong_capability"}:
        validated["science"] = {"method": "describe", "features": ["quantity"]}
        service._json.return_value["science"] = validated["science"]
        if case == "different_science":
            validated["science"] = {"method": "describe", "features": ["station"]}
        if case == "wrong_capability":
            task.capability_ref = "data_analysis@2"
    elif case == "no_locked_version":
        validated["digests"] = {}
    elif case == "unregistered_path":
        service._catalog.return_value = {paths[0]: known[paths[0]]}
    elif case == "different_sql":
        validated["statements"] = ["SELECT 0"]
    request = parser.Request(operation="query", scope_id=task.scope_id, task_id=task.id,
                             attempt_id="attempt", action_id=action.id, payload=validated)
    if error:
        with pytest.raises(ValueError, match=error):
            await service.authorize(request)
    else:
        assert await service.authorize(request) == known
