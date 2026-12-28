"""The offline preview adapter uses real upload, transformation and query tools."""

from io import BytesIO
import json
import re

import pytest
from openpyxl import Workbook

from harness.contracts import TaskStatus
from scripts.harness.local_table_overview import LocalTableOverview
from ..fakes import ACTOR
from ..unit.test_repositories import repos
from .test_dialogue import clients
from .test_w4_http_ops import response_json
from .test_w6_s4b_memory import setup

pytestmark = pytest.mark.asyncio


def _input(file_type):
    if file_type == "csv":
        return b"region'code,amount\nnorth,12.25\nwest,\nsouth,18.25\n"
    workbook = Workbook()
    sheet = workbook.active
    for row in (("region'code", "amount_2025"), ("north", 100.25), ("west", None), ("south", 4.5), ("east", None)):
        sheet.append(row)
    buffer = BytesIO()
    workbook.save(buffer)
    return buffer.getvalue()


@pytest.mark.parametrize(("file_type", "row_count", "gaps", "total"), [
    ("csv", 3, 1, "30.5"),
    ("xlsx", 4, 2, "104.75"),
])
async def test_preview_overview_tracks_uploaded_data(repos, tmp_path, file_type, row_count, gaps, total):
    model = LocalTableOverview(ACTOR.scope_id)
    system = setup(tmp_path, repos, model)
    model.bind(system)
    async with system.lifespan(), clients(system) as (api, peer, _):
        cid = (await response_json(api.post("/conversations", json={"title": "Profile a new file"})))["id"]
        attachment = await response_json(api.post(f"/conversations/{cid}/attachments",
            headers={"Idempotency-Key": "overview-file", "Content-Type": "application/octet-stream"},
            params={"filename": f"orders.{file_type}"}, content=_input(file_type)))
        start = f"/conversations/{cid}/data-workflows"
        run = await response_json(api.post(start, headers={"Idempotency-Key": "local-overview"}, json={
            "transform": "整理这张表", "analysis": "分析一下", "attachment_ids": [attachment["id"]],
        }))
        transformed = await system.worker().run_once()
        assert transformed.task_id == run["transform_task_id"] and transformed.status == TaskStatus.SUCCEEDED, transformed.error
        await system.dialogue.workflows.advance_ready()
        analysed = await system.worker().run_once()
        assert analysed and analysed.status == TaskStatus.SUCCEEDED, analysed and analysed.error
        route = start + "/" + run["id"]
        outcome = await response_json(api.get(route))
        assert outcome["phase"] == "succeeded"
        assert (await peer.get(route)).status_code == 404
        timeline = await response_json(api.get(f"/conversations/{cid}/messages"))
        reply = next(message for message in timeline["items"] if message.get("task_id") == analysed.task_id)
        assert f"读到 {row_count} 行" in reply["text"]
        assert f"合计 {gaps} 个缺失单元格" in reply["text"]
        assert f"合计 {total}，" in reply["text"]
        assert "<!--" not in reply["text"] and "## Question" not in reply["text"]
        if file_type == "csv":
            assert "字段「amount」合计" in reply["text"]
        else:
            assert "首个可汇总的数值字段合计" in reply["text"]
        assert "这是当前表的固定本机统计" in reply["text"]
        artifacts = await response_json(api.get(f"/conversations/{cid}/messages/{reply['id']}/artifacts"))
        assert {entry["kind"] for entry in artifacts["items"]} == {"result", "chart", "report"}
        report = next(entry for entry in artifacts["items"] if entry["kind"] == "report")
        report_html = (await api.get(report["url"])).text
        assert "amount" in report_html and total in report_html
        if file_type == "csv":
            follow = await response_json(api.post(f"/conversations/{cid}/messages",
                headers={"Idempotency-Key": "read-old-overview"}, json={"text": "上轮使用了多少条记录？"}))
            assert "workflow_id" not in follow
            verified = await system.worker().run_once()
            assert verified.task_id == follow["task_id"] and verified.status == TaskStatus.SUCCEEDED, verified.error
            assert await system.worker().run_once() is None
            timeline = await response_json(api.get(f"/conversations/{cid}/messages"))
            reread = next(message for message in timeline["items"] if message.get("task_id") == verified.task_id)
            assert reread["text"] == "上轮报告记录了 3 行数据。"


async def test_local_overview_reports_unsupported_join_without_publishing_a_partial_result(repos, tmp_path):
    model = LocalTableOverview(ACTOR.scope_id)
    system = setup(tmp_path, repos, model)
    model.bind(system)
    async with system.lifespan(), clients(system) as (api, _, _other):
        cid = (await response_json(api.post("/conversations", json={"title": "两表关联"})))["id"]
        attachment_ids = []
        for filename, content in (("orders.csv", b"customer_id,amount\na,20\nb,10\n"),
                                  ("customers.csv", b"id,segment\na,retail\nb,other\n")):
            file = await response_json(api.post(f"/conversations/{cid}/attachments", params={"filename": filename},
                                                headers={"Idempotency-Key": filename}, content=content))
            attachment_ids.append(file["id"])
        base = f"/conversations/{cid}/data-workflows"
        assert (await response_json(api.get("/dialogue/skills")))["max_table_inputs"] == 1
        response = await api.post(base, headers={"Idempotency-Key": "two-table-overview"}, json={
            "transform": "关联客户与订单表", "analysis": "按客户类型统计金额", "attachment_ids": attachment_ids,
        })
        assert response.status_code == 400 and "每次处理一张表" in response.text
        assert await system.worker().run_once() is None
        assert (await response_json(api.get(f"/conversations/{cid}/messages")))["items"] == []


@pytest.mark.parametrize(("goal", "source", "comparative_chart", "expected"), [
    ("按月看 amount 趋势图", b"date,region,amount\n2025-01-02,North,19\n2025-01-15,South,3\n"
                                     b"2025-02-10,North,25\n2025-02-13,South,27\n2025-03-01,North,22\n",
     ("2025-02-01", 52, "line"), "字段「amount」合计 96"),
    ("按 region 看记录数分布", b"region,customer_id\nEast,101\nEast,102\nWest,103\n", ("East", 2, "bar"), "读到 3 行"),
    ("画 quantity 的趋势图", b"quantity\n7\n11\n", None, "没有足够可靠、可比较的分组或日期"),
    pytest.param("概览表格", b"amount,password\n7,hidden-source\n11,hidden-source\n",
                 None, "已检查 1 个字段", id="one-visible-field"),
    pytest.param("概览表格", b"password\nhidden-source\n", None, "读到 1 行、1 个字段", id="no-visible-fields"),
    ("比较各门店的净销售额，生成报告",
     "日期," + ",".join(f"元数据{i}" for i in range(13)) + ",门店,数量,销售额,净销售额\n"
     "2025-01-01," + ",".join("甲" for _ in range(13)) + ",东区,4,40,11\n"
     "2025-02-01," + ",".join("甲" for _ in range(13)) + ",南区,8,80,19\n"
     "2025-02-10," + ",".join("甲" for _ in range(13)) + ",东区,2,20,17\n",
     ("东区", 28, "bar"), "字段「净销售额」合计 47"),
    pytest.param("按门店比较净销售额", b"date,region,store_name,net_sales\n2025-01-02,North,East,11\n"
                 b"2025-02-03,South,West,12\n2025-02-15,North,East,17\n",
                 ("East", 28, "bar"), "字段「net sales」合计 40", id="cross-language-store"),
    pytest.param("按门店比较净销售额", b"date,region,net_sales\n2025-01-02,North,11\n2025-02-03,South,12\n",
                 None, "没有足够可靠、可比较的分组或日期", id="missing-explicit-store"),
    pytest.param("各门店数据按月看净销售额", b"date,store_name,net_sales\n2025-01-02,East,11\n"
                 b"2025-02-03,West,12\n2025-02-15,East,17\n",
                 ("2025-02-01", 29, "line"), "字段「net sales」合计 40", id="explicit-month-over-store"),
    ("قارن صافي المبيعات حسب المتجر", "التاريخ,المتجر,كمية,صافي المبيعات\na,الشرق,3,11\nb,الغرب,7,17\n",
     ("الغرب", 17, "bar"), "字段「صافي المبيعات」合计 28"),
    ("分析一下", b"category,quantity\nNorth,8\nSouth,8\n", None, "字段「quantity」合计 16"),
    ("按门店比较净销售额和数量", "门店,数量,净销售额\n东区,4,40\n南区,8,80\n",
     None, "本机概览一次比较一个指标。"),
    ("比较各门店的净销售额，生成报告", "门店,数量,销售额\n东区,4,40\n南区,8,80\n",
     None, "当前表中没有核对到所问指标"),
])
async def test_local_report_charts_only_comparable_verified_data(repos, tmp_path, goal, source, comparative_chart, expected):
    model = LocalTableOverview(ACTOR.scope_id)
    system = setup(tmp_path, repos, model)
    model.bind(system)
    async with system.lifespan(), clients(system) as (api, _, _):
        cid = (await response_json(api.post("/conversations", json={"title": "合成图表核验"})))["id"]
        file = await response_json(api.post(f"/conversations/{cid}/attachments",
            headers={"Idempotency-Key": "chart-fixture", "Content-Type": "application/octet-stream"},
            params={"filename": "synthetic.csv"}, content=source.encode("utf-8") if isinstance(source, str) else source))
        run = await response_json(api.post(f"/conversations/{cid}/data-workflows",
            headers={"Idempotency-Key": "chart-scenario"}, json={
                "transform": "保持原字段整理", "analysis": goal, "attachment_ids": [file["id"]],
            }))
        assert (await system.worker().run_once()).status == TaskStatus.SUCCEEDED
        await system.dialogue.workflows.advance_ready()
        finished = await system.worker().run_once()
        assert finished.status == TaskStatus.SUCCEEDED, finished.error
        flow = await response_json(api.get(f"/conversations/{cid}/data-workflows/{run['id']}"))
        assert flow["phase"] == "succeeded"
        timeline = await response_json(api.get(f"/conversations/{cid}/messages"))
        reply = next(item for item in timeline["items"] if item.get("task_id") == finished.task_id)
        props = await response_json(api.get(f"/conversations/{cid}/messages/{reply['id']}/artifacts"))
        visible = {item["kind"]: item for item in props["items"]}
        html = (await api.get(visible["report"]["url"])).text
        assert '<html lang="zh-CN"' in html
        assert "字段统计" in html and "计算依据 · 源查询" in html
        assert re.search(r'<details class="sql-block">', html)
        assert not re.search(r'<details[^>]*\bopen(?:=|\s|>)', html)
        assert "字段非空与缺失分布" not in html
        assert expected in reply["text"]
        if isinstance(source, bytes) and b"hidden-source" in source:
            assert "hidden-source" not in reply["text"] + html
            if b"amount" in source:
                assert "读到 2 行、2 个字段" in reply["text"]
            else:
                assert "已检查" not in reply["text"]
        if "净销售额" in goal:
            assert "「数量」合计" not in reply["text"] and "「销售额」合计" not in reply["text"]
        if comparative_chart:
            assert "chart" in visible
            label, value, chart_type = comparative_chart
            observation = f"{label} · {value}"
            assert observation in reply["text"]
            assert 0 <= html.index("主要结论") < html.index('class="chart"')
            assert observation in html[:html.index('class="chart"')]
            if isinstance(source, str) and "门店,数量,销售额,净销售额" in source:
                assert "<th>门店</th>" in html and "<th>净销售额合计</th>" in html
                assert "<th>category</th>" not in html and "<th>total_value</th>" not in html
            if isinstance(source, bytes) and b"store_name" in source and chart_type == "bar":
                assert "West · 12" in reply["text"] and "West · 12" in html
                assert "<th>store_name</th>" in html and "<th>net_sales合计</th>" in html
            chart = (await api.get(visible["chart"]["url"])).text
            assert "<script>" in chart and "ch.setOption(" in chart
            assert re.search(r'<details class="sql-block">', chart)
            assert not re.search(r'<details[^>]*\bopen(?:=|\s|>)', chart)
            option, _ = json.JSONDecoder().raw_decode(chart.rpartition("ch.setOption(")[2])
            assert label in option["xAxis"]["data"]
            entry = option["xAxis"]["data"].index(label)
            assert option["series"][0]["type"] == chart_type and option["series"][0]["data"][entry] == value
            if isinstance(source, bytes) and b"store_name" in source and chart_type == "bar":
                assert option["xAxis"]["data"] == ["East", "West"]
                assert option["series"][0]["data"] == [28, 12]
        else:
            assert "chart" not in visible
