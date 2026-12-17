"""The same chat cursor must follow search, page reads, synthesis and terminal answer."""
import asyncio

import pytest

from harness.contracts import TaskStatus
from harness.personal.web_page import PageSnapshot
from harness.personal.web_search import report_web_request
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
        await report_web_request(query)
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
@pytest.mark.parametrize(("tavily", "fail_first"), [(False, False), (True, False), (False, True)])
async def test_running_keywords_follow_each_provider_request(repos, tmp_path, monkeypatch, tavily, fail_first):
    from harness.personal import web_search

    if tavily:
        monkeypatch.setenv("TAVILY_API_KEY", "test-fixture")
    else:
        monkeypatch.delenv("TAVILY_API_KEY", raising=False)
    seen = []
    gates = [(asyncio.Event(), asyncio.Event()) for _ in range(2)]

    async def request(target, *, query, **_):
        started, resume = gates[len(seen)]
        seen.append(query if tavily else target.params["q"])
        started.set()
        await asyncio.wait_for(resume.wait(), 10)
        if fail_first and len(seen) == 1:
            raise ConnectionError("first lookup unavailable")
        return []

    monkeypatch.setattr(web_search, "_request", request)
    monkeypatch.setattr(web_search, "_next_request", 0)
    system = setup(tmp_path, repos, ScriptedModelAdapter([result_step("暂无核实到的来源。")]))
    async with system.lifespan(), clients(system) as (api, other, _):
        cid = (await response_json(api.post("/conversations", json={})))["id"]
        await response_json(send(api, cid, "北京故宫开放时间和门票预约有什么建议？", "hours"))
        cursor = (await page(api, cid))["after"]
        worker = asyncio.create_task(system.worker().run_once())
        try:
            for started, resume in gates:
                await asyncio.wait_for(started.wait(), 10)
                current = await page(api, cid, after=cursor)
                trace = current["items"][-1]["search_trace"]
                assert trace["phase"] == "searching"
                assert trace["queries"] == seen
                cursor = current["after"]
                assert not (await page(api, cid, after=cursor))["items"]
                assert (await other.get(f"/conversations/{cid}/messages")).status_code == 404
                resume.set()
        finally:
            for _, resume in gates:
                resume.set()
            await worker
        if not tavily:
            assert seen[0] == "故宫开放时间"
        assert len(seen) == 2
        final = (await page(api, cid, after=cursor))["items"][-1]["search_trace"]
        confirmed = seen[1:] if fail_first else seen
        assert final["queries"] == confirmed and final["phase"] == "complete"
        reloaded = await page(api, cid)
        assert reloaded["items"][-1]["search_trace"] == final
        assert not (await page(api, cid, after=reloaded["after"]))["items"]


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



@pytest.mark.asyncio
@pytest.mark.parametrize("publishers", [1, 3])
async def test_affiliation_followup_keeps_both_terms_and_replaces_unreadable_sources(
        repos, tmp_path, monkeypatch, publishers):
    queries, reads = [], []

    async def search(query):
        queries.append(query)
        return {"provider": "fixture", "results": [
            {"url": "https://irrelevant.example.org/about", "title": "官方说明", "snippet": "机械公司"},
            *[{"url": f"https://publisher{i % publishers}.example/story/{i}", "title": "NovaLabs interview with Riley",
               "snippet": "Profile"} for i in range(3)],
        ] if len(queries) == 1 else [
            {"url": f"https://publisher{3 % publishers}.example/story/3", "title": "Riley", "snippet": "Interview at NovaLabs"}]}

    async def read(url):
        reads.append(url)
        if len(reads) <= publishers:
            raise ConnectionError("document unavailable")
        return PageSnapshot(title="Riley at NovaLabs", text="verified-interview-marker", digest="a" * 64)

    def answer(ctx):
        assert "verified-interview-marker" in str(ctx.messages)
        assert "机械公司" not in str(ctx.messages)
        return result_step("找到了对应的访谈。")

    monkeypatch.setattr(dialogue_evidence, "search_web", search)
    monkeypatch.setattr(dialogue_evidence, "read_public_page", read)
    model = ScriptedModelAdapter()
    model._script.extend([result_step("哪家机构？"), answer])
    system = setup(tmp_path, repos, model)
    async with system.lifespan(), clients(system) as (api, _, __):
        cid = (await response_json(api.post("/conversations", json={})))["id"]
        for i, text in enumerate(("Riley是谁", "NovaLabs的Riley")):
            await response_json(send(api, cid, text, f"identity-{i}"))
            assert (await system.worker().run_once()).status == TaskStatus.SUCCEEDED
        trace = (await page(api, cid))["items"][-1]["search_trace"]
        assert queries == ["NovaLabs Riley", "NovaLabs Riley interview"]
        assert len(set(reads)) == len(reads) == min(4, publishers + 2)
        assert [s["status"] for s in trace["sources"]].count("read") == len(reads) - publishers
        assert [s["status"] for s in trace["sources"]].count("failed") == publishers


def test_refinement_does_not_turn_generic_words_into_evidence():
    from harness.personal.web_search import _index_terms, _relevant
    terms, subject = _index_terms("墨雨音乐节 原始资料 官方说明")
    assert "墨雨音乐节" in terms and subject == "墨雨音乐节"
    assert not _relevant({"url": "https://example.org/", "title": "官方说明", "snippet": "机械公司"}, subject)
