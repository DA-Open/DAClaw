"""Non-tabular XLSX views through the same tool and re-read path as analysis."""
from hashlib import sha256
from io import BytesIO
from pathlib import PurePosixPath
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from openpyxl import Workbook

from harness.contracts import ActionStatus, AgentRole, ToolStatus
from harness.runtime.models import ScriptedModelAdapter, tool_step
from harness.runtime.models.base import tool_schema
from harness.storage.memory import InMemoryRepositories
from harness.tools import parse_executor as parser, workbook
from harness.tools.connectors.data import ReadonlySource, open_readonly, register_source, run_readonly

from ..unit.test_data_connector import call, session
from .test_data_analysis_end_to_end import query_refs, tool_texts
from .test_dialogue import clients, response_json, send, setup
from .test_dialogue_attachments import pilot_paths
from .test_short_source_names import replay_lease
from .test_w5_da1_analysis import annotated, outlet, query_rows
from .test_w6_s4b_memory import result, write


def _book(layout):
    book = Workbook()
    sheet = book.active
    sheet.title = "Stock"
    if layout == "title":
        sheet["A1"] = "Stock records"
        sheet.merge_cells("A1:C1")
        sheet.append(["Location", "Item", "Units"])
    elif layout == "gap":
        sheet.append(["Part", None, "Units"])
        sheet["AA2"] = "far"
    else:
        sheet.append(["Part", "Units", "UNITS"])
        sheet["B4"] = 241
    sheet["A4"], sheet["C4"], sheet["D4"] = "001", 17, "=C4*2"
    sheet["C5"] = 8
    return book


@pytest.mark.asyncio
async def test_sparse_grid_hints_bound_real_cells_not_formula_only_or_styled_tail(tmp_path):
    _, _, connect, _ = session(tmp_path)
    book = Workbook()
    sheet = book.active
    for row in (12, 15, 19, 22, 40):
        sheet[f"F{row}"], sheet[f"AA{row}"] = "caption", row
    sheet["AC65"] = "=AA40"
    sheet["A70"].number_format = "0.00"
    path = tmp_path / "offset.xlsx"
    book.save(path)
    result = await connect.execute(call("data.connect", path=str(path), name="offset", xlsx_grid=True))
    assert result.status is ToolStatus.SUCCEEDED, result.summary
    assert "F12:AA12, F15:AA15, F19:AA19, F40:AA40" in result.summary
    assert "F22:AA22" not in result.summary and "AC65:AC65" not in result.summary
    assert "AC65: =AA40" in result.summary


@pytest.mark.asyncio
@pytest.mark.parametrize("layout", ["title", "gap", "duplicate"])
async def test_grid_keeps_coordinates_and_replays(tmp_path, layout):
    _, _, connect, reader = session(tmp_path)
    path = tmp_path / "matrix.xlsx"
    _book(layout).save(path)
    before = sha256(path.read_bytes()).digest()
    args = {"path": str(path), "name": "stock"}
    failed = await connect.execute(call("data.connect", **args))
    assert failed.status is ToolStatus.FAILED and "xlsx_grid=true" in failed.error.message
    action = call("data.connect", **args, xlsx_grid=True)
    connected = await connect.execute(action)
    assert connected.status is ToolStatus.SUCCEEDED, connected.summary
    assert "without cached values are NULL" in connected.summary
    assert connected.data["table"] == "stock"
    lease = replay_lease(action)
    saved = connect.registered_sources(lease)
    assert saved[0].tables == {"grid:Stock": "stock"}
    extra = {"title": "A='Stock records'", "gap": "B IS NULL AND C='Units'",
             "duplicate": "B='Units' AND C='UNITS'"}[layout]
    sql = (f"SELECT count(*), count_if(_row=1 AND {extra}), count_if(_row=3 AND A IS NULL AND C IS NULL), "
           "count_if(_row=4 AND A='001' AND D IS NULL), sum(try_cast(C AS INT)) FROM stock")
    query = call("data.query", sql=sql)
    assert "| 5 | 1 | 1 | 1 | 25 |" in (await reader.execute(query)).summary
    connect.close()
    assert await connect.restore(lease, query, list(saved)) is None
    assert "| 5 | 1 | 1 | 1 | 25 |" in (await reader.execute(query)).summary
    if layout == "gap":
        far = await reader.execute(call("data.query", sql="SELECT AA FROM stock WHERE _row=2"))
        assert "| far |" in far.summary
    assert before == sha256(path.read_bytes()).digest()


@pytest.mark.asyncio
@pytest.mark.parametrize("layout", ["title", "gap", "duplicate"])
async def test_dialogue_grid_retry_and_verified_report(tmp_path, layout):
    model, repos = ScriptedModelAdapter(), InMemoryRepositories()
    system = setup(tmp_path, repos, model, enabled=False, paths=pilot_paths(tmp_path))
    async with system.lifespan(), clients(system) as (api, _, _):
        pid = (await response_json(api.post("/projects", json={"name": "库存"})))["id"]
        cid = (await response_json(api.post("/conversations", json={"project_id": pid})))["id"]
        buf = BytesIO()
        _book(layout).save(buf)
        row = await response_json(api.post(f"/foreground/projects/{pid}/uploads",
            params={"filename": "inventory.xlsx"}, headers={"Idempotency-Key": "stock"}, content=buf.getvalue()))
        path = (await response_json(api.get(f"/projects/{pid}/sources")))["items"][0]["path"]
        args = {"path": path, "name": "stock"}

        def inspect(ctx):
            schema = tool_schema(next(spec for spec in ctx.tool_specs if spec.name == "data.connect"))
            assert schema["properties"]["xlsx_grid"]["type"] == "boolean"
            assert "xlsx_grid=true" in tool_texts(ctx)[-1]
            return tool_step(("data.profile", {"path": path}))

        def retry(ctx):
            assert "Stock" in tool_texts(ctx)[-1]
            return tool_step(("data.connect", args | {"xlsx_grid": True}))

        def query(ctx):
            text = tool_texts(ctx)[-1]
            assert "Grid: _row" in text and "stock" in text
            return tool_step(("data.query", {"sql": "SELECT '2035-04' AS period, "
                              "sum(try_cast(C AS INT)) AS units FROM stock WHERE _row>=4"}))

        def deliver(ctx):
            ref = query_refs(ctx)[-1]
            assert query_rows(ctx, ref) == [["2035-04", "25"]]
            return write("合计 " + annotated("25", outlet("units", ref, "units", 0, "2035-04")) + " 件")

        model._script.extend([tool_step(("data.connect", args)), inspect, retry, query, deliver, result])
        sent = await response_json(send(api, cid, "统计 2035 年 4 月库存表 C 列中的数量合计多少件？", "grid",
                                        mode="analysis", source_ids=[row["source_id"]]))
        task = await system.worker().run_once()
        assert task.status == "succeeded", task.error
        verdict = (await repos.verifications.list_for_task(task.task_id))[-1]
        assert any(c.id == "report_numbers" and c.status == "passed" for c in verdict.checks)
        replies = (await response_json(api.get(f"/conversations/{cid}/messages")))["items"]
        assert "合计 25 件" in next(r for r in replies if r["id"] == sent["reply_id"])["text"]


def test_grid_opt_in_preserves_standard_types_hidden_sheets_and_aliases(tmp_path):
    path = tmp_path / "mix.xlsx"
    book = Workbook()
    book.active.title = "Main"
    book.active.append(["key", "balance"])
    book.active.append(["A", 53])
    for title in ("Detail A", "Detail-A"):
        sheet = book.create_sheet(title)
        sheet.append(["q", "q"])
        sheet.append([4, 7])
    for state in ("hidden", "veryHidden"):
        sheet = book.create_sheet("private-" + state)
        sheet.sheet_state = state
        sheet["A1"] = "private"
    book.save(path)
    old = register_source(path, "xlsx", "book", [], None)
    assert old["tables"] == {"sheet:Main": "book"}
    assert "xlsx_grid=true" in old["worksheets"][1]["reason"]
    new = register_source(path, "xlsx_grid", "book", [], None)
    assert new["columns"] == old["columns"] and new["kind"] == "xlsx"
    assert "private" not in repr(new)
    tables = new["tables"]
    assert set(tables) == {"sheet:Main", "grid:Detail A", "grid:Detail-A"}
    assert len(set(tables.values())) == 3
    source = ReadonlySource(path, "xlsx", "book", tables)
    with open_readonly([source]) as con:
        sql = f"SELECT balance - (SELECT CAST(B AS INT) FROM {tables['grid:Detail A']} WHERE _row=2) FROM book"
        assert run_readonly(con, sql).rows == [(46,)]
    book["Detail A"].sheet_state = "hidden"
    book.save(path)
    with pytest.raises(ValueError, match="unavailable"), open_readonly([source]):
        pytest.fail("reopened a hidden sheet")


def test_sparse_grid_cannot_bypass_cell_dimension_or_archive_limits(tmp_path, monkeypatch):
    path = tmp_path / "oversize.xlsx"
    book = _book("gap")
    book.active["A20000"] = 1
    book.save(path)
    with pytest.raises(ValueError, match="grid cell limit"):
        register_source(path, "xlsx_grid", "w", [], None)
    book.active.cell(row=1, column=257, value="too wide")
    book.save(path)
    with pytest.raises(ValueError, match="supported dimensions"):
        register_source(path, "xlsx_grid", "w", [], None)
    monkeypatch.setattr(workbook, "_MAX_EXPANDED_BYTES", 100)
    with pytest.raises(ValueError, match="expanded size limit"):
        register_source(path, "xlsx_grid", "w", [], None)


@pytest.mark.asyncio
async def test_grid_option_requires_boolean_and_xlsx(tmp_path):
    csv, _, connect, _ = session(tmp_path)
    path = tmp_path / "grid.xlsx"
    _book("duplicate").save(path)
    for target, value in ((path, 1), (path, "true"), (path, None), (csv, True)):
        failed = await connect.execute(call("data.connect", path=str(target), xlsx_grid=value))
        assert failed.status is ToolStatus.FAILED and "xlsx_grid" in failed.error.message


@pytest.mark.asyncio
async def test_parser_checks_registered_grid_choice(monkeypatch):
    # The parser runs on Linux and requires canonical /data paths, even on a Windows test host.
    class DeployedPath(PurePosixPath):
        def resolve(self):
            return self

    monkeypatch.setattr(parser, "Path", DeployedPath)
    path = "/data/upload.xlsx"
    action = SimpleNamespace(id="act", tool="data.connect", read_only=True, status=ActionStatus.RUNNING, args_ref="a")
    task = SimpleNamespace(id="t", scope_id="s", agent_role=AgentRole.MAIN, agent_profile_ref="main@1",
                           capability_ref="data_analysis@5")
    service = parser.Parser.__new__(parser.Parser)
    service.config = SimpleNamespace(policy_file=None)
    service.repos = SimpleNamespace(actions=SimpleNamespace(list_for_task=AsyncMock(return_value=[action])),
                                    subscriptions=None)
    service._live_task = AsyncMock(return_value=task)
    service._catalog = AsyncMock(return_value={})
    service._json = AsyncMock(return_value={"path": path, "xlsx_grid": True})
    service.agents = SimpleNamespace(resolve_ref=lambda _: SimpleNamespace(tool_policy_ref="policy"))
    decision = SimpleNamespace(allowed=True)
    monkeypatch.setattr(parser, "load_policy_file", lambda _: {})
    monkeypatch.setattr(parser, "user_grants", lambda _: {})
    monkeypatch.setattr(parser, "WhitelistPolicy", lambda **_: SimpleNamespace(
        check_tool=lambda *args, **kwargs: decision, check_path=lambda *args, **kwargs: decision))
    monkeypatch.setattr(parser, "ProactiveController", lambda *args, **kwargs: SimpleNamespace(transform_status=None))
    payload = parser.Connect(path=path, name="book", kind="xlsx_grid", registration=None, catalog=[],
                             isolate_network=True).model_dump()
    req = parser.Request(operation="connect", scope_id="s", task_id="t", attempt_id="a", action_id="act",
                         payload=payload)
    assert await service.authorize(req) == {path: None}
    service._json.return_value = {"path": "/data/other.xlsx", "xlsx_grid": True}
    with pytest.raises(ValueError, match="parser source differs"):
        await service.authorize(req)
    service._json.return_value = {"path": path}
    with pytest.raises(ValueError, match="worksheet layout"):
        await service.authorize(req)
