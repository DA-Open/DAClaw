"""The same chat cursor must follow search, page reads, synthesis and terminal answer."""
import asyncio

import pytest

from harness.contracts import TaskStatus
from harness.personal.web_page import PageSnapshot
from harness.runtime.models import ScriptedModelAdapter, result_step
from harness.tools.connectors import dialogue_evidence

from ..unit.test_repositories import repos
from .test_dialogue import clients, page, send
from .test_w4_http_ops import response_json
from .test_w6_s4b_memory import setup


@pytest.mark.asyncio
@pytest.mark.parametrize("weather", [False, True])
async def test_trace_updates_until_answer_without_leaking_page_body(repos, tmp_path, monkeypatch, weather):
    # Structured local answers do not wait for a model to synthesize a missing forecast.
    stages = ("searching", "reading", "complete") if weather else ("searching", "reading", "summarizing", "complete")
    gates = [(asyncio.Event(), asyncio.Event()) for _ in stages[:-1]]

    async def pause(index):
        started, resume = gates[index]
        started.set()
        await asyncio.wait_for(resume.wait(), 15)

    async def search(query):
        await pause(0)
        return {"provider": "fixture", "results": [
            {"url": "https://weather.example.org/now", "title": "天气预报", "snippet": "fixture"},
            {"url": "https://transit.example.net/out", "title": "交通通告", "snippet": "fixture"}]}

    async def read(url):
        await pause(1)
        if "transit." in url:
            raise ConnectionError("unreachable")
        return PageSnapshot(title="逐时预报", text="private-page-body-marker", digest="d" * 64)

    class Model(ScriptedModelAdapter):
        async def next_step(self, context, **kwargs):
            await pause(2)
            return result_step("已核对气象来源。")

    monkeypatch.setattr(dialogue_evidence, "search_web", search)
    monkeypatch.setattr(dialogue_evidence, "read_public_page", read)
    system = setup(tmp_path, repos, Model())
    async with system.lifespan(), clients(system) as (api, other, _):
        cid = (await response_json(api.post("/conversations", json={})))["id"]
        question = "今天北京天气适合出门吗" if weather else "今天北京交通有何变化"
        await response_json(send(api, cid, question, "weather"))
        cursor = (await page(api, cid))["after"]
        worker = asyncio.create_task(system.worker().run_once())
        try:
            for index, phase in enumerate(stages):
                if index < len(gates):
                    await asyncio.wait_for(gates[index][0].wait(), 10)
                else:
                    assert (await worker).status == TaskStatus.SUCCEEDED
                current = await page(api, cid, after=cursor)
                cursor = current["after"]
                answer = current["items"][-1]
                trace = answer["search_trace"]
                assert trace["phase"] == phase and trace["queries"]
                assert "private-page-body-marker" not in str(current)
                assert "call_dara" not in str(current)
                if index < len(gates):
                    assert not answer.get("text")
                    gates[index][1].set()
                else:
                    assert {s["status"] for s in trace["sources"]} == {"read", "failed"}
                    if weather:
                        assert "未核实到当日有效" in answer["text"]
                    else:
                        assert answer["text"] == "已核对气象来源。"
            assert not (await page(api, cid, after=cursor))["items"]
            assert (await other.get(f"/conversations/{cid}/messages")).status_code == 404
        finally:
            for _, resume in gates:
                resume.set()
            await worker


@pytest.mark.asyncio
async def test_public_index_keeps_subject_before_generic_search_facets(monkeypatch):
    from harness.personal import web_search

    monkeypatch.delenv("TAVILY_API_KEY", raising=False)
    seen = []

    async def index(target, **_):
        seen.append(target.params["q"])
        return [{"url": "https://expo.example.org/open", "title": "上海展会开放时间", "snippet": "展会预约"},
                {"url": "https://museum.example.org/hours", "title": "故宫开放时间", "snippet": "本馆安排"}]

    monkeypatch.setattr(web_search, "_request", index)
    monkeypatch.setattr(web_search, "_next_request", 0)
    result = await web_search.search_web("北京故宫开放时间和门票预约有什么建议 官网 开放时间 预约门票")
    assert seen == [result["executed_query"]] == ["故宫开放时间"]
    assert [x["title"] for x in result["results"]] == ["故宫开放时间"]
