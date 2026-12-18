"""City intent through dialogue HTTP, Worker and isolated provider boundaries."""

import asyncio
from datetime import UTC, datetime
from urllib.parse import parse_qs, urlsplit

import pytest

from harness.personal import recommendations, weather, web_search
from harness.runtime.models import ScriptedModelAdapter, result_step, tool_step

from ..fakes import Clock
from ..unit.test_repositories import repos
from .test_dialogue import clients
from .test_dialogue_local_public import _answer
from .test_dialogue_personal import new
from .test_dialogue_preference_selection import _preference
from .test_w6_s4b_memory import setup


pytestmark = pytest.mark.asyncio


@pytest.fixture
def outbound(monkeypatch):
    calls = []

    async def geocode(url):
        calls.append(("geo", parse_qs(urlsplit(url).query)["name"][0]))
        return {"results": []}

    async def search(target, *, tavily_key, query, limit):
        assert not tavily_key
        calls.append(("web", target.params["q"]))
        return []

    monkeypatch.setattr(weather, "_json", geocode)
    monkeypatch.setattr(web_search, "_request", search)
    monkeypatch.setattr(web_search, "_next_request", 0)
    monkeypatch.setattr(web_search, "_LOCK", asyncio.Lock())
    monkeypatch.delenv("TAVILY_API_KEY", raising=False)
    return calls


def session(tmp_path, repos, model=None):
    clock = Clock(datetime(2026, 11, 13, 3, tzinfo=UTC))
    return setup(tmp_path, repos, model or ScriptedModelAdapter(), clock=clock)


@pytest.mark.parametrize("message", [
    "不要使用记忆，今天天气如何？",
    "不要读取记忆，今天天气如何？",
    "不要从记忆中读取我的默认城市，今天天气如何？",
    "不要用之前的记忆，今天天气如何？",
    "这次不允许使用记忆，今天天气如何？",
    "不要根据记忆回答，今天天气如何？",
    "不用记忆，今天天气如何？",
    "今天天气如何？别读取或使用我的长期记忆。",
    "不要翻以前记下的默认地点，今天的天气呢？",
    "请别再参考我的长期偏好，今天天气如何？",
    "禁止调用记忆今天天气如何？",
    "不用记忆只看今天的天气",
    "不用记忆。\n今天天气如何？",
    "Without my memory, what is today's weather?",
    "Don't read memory. What's the weather today?",
    "Never refer to my saved memories. What is the weather today?",
    "Do not use any personal preferences. What is the weather today?",
])
async def test_memory_refusal_never_reads_or_sends_default_city(repos, tmp_path, monkeypatch, outbound, message):
    looked_up = []
    default = recommendations.default_city

    async def track(dialogue, actor):
        looked_up.append(True)
        return await default(dialogue, actor)

    monkeypatch.setattr(recommendations, "default_city", track)
    model = ScriptedModelAdapter([result_step("普通对话。")])
    system = session(tmp_path, repos, model)
    async with system.lifespan(), clients(system) as (api, _, __):
        await _preference(api, "常用天气城市", "上海", tags=["weather.city"])
        cid = await new(api)
        reply, _, _ = await _answer(system, api, cid, message, "no-default", skills=["web_search"])
        assert (looked_up, outbound) == ([], [])
        assert "哪个城市" in reply
        assert not model.calls


async def test_normal_weather_request_can_use_consented_default(repos, tmp_path, outbound):
    system = session(tmp_path, repos)
    async with system.lifespan(), clients(system) as (api, _, __):
        await _preference(api, "常用天气城市", "上海", tags=["weather.city"])
        await _answer(system, api, await new(api), "今天天气如何？", "ordinary", skills=["web_search"])
        assert outbound and all("上海" in value for _, value in outbound)


@pytest.mark.parametrize("message,city", [
    ("不要使用我的记忆，今天常州天气如何？", "常州"),
    ("不要根据记忆回答，今天北京天气如何？", "北京"),
    ("不参考个人偏好，今天都匀市天气如何？", "都匀"),
    ("Without my memory, how is the weather in London today?", "伦敦"),
])
async def test_memory_refusal_still_queries_an_explicit_city(repos, tmp_path, outbound, message, city):
    system = session(tmp_path, repos, ScriptedModelAdapter([result_step("普通对话。")]))
    async with system.lifespan(), clients(system) as (api, _, __):
        await _preference(api, "常用天气城市", "上海", tags=["weather.city"])
        await _answer(system, api, await new(api), message, "explicit")
        assert outbound and all(city in value for _, value in outbound)
        assert all("上海" not in value and "记忆" not in value and "memory" not in value for _, value in outbound)


@pytest.mark.parametrize("message", ["谢谢", "多谢啦", "王小明", "Alex Jones"])
async def test_weather_reply_needs_location_evidence(repos, tmp_path, outbound, message):
    def rejected(context):
        assert any("请先在当前消息中提出搜索" in row["content"] for row in context.messages if row["role"] == "tool")
        return result_step("收到。")

    model = ScriptedModelAdapter([tool_step(("public.search_web", {"query": message})), rejected])
    system = session(tmp_path, repos, model)
    async with system.lifespan(), clients(system) as (api, _, __):
        cid = await new(api)
        await _answer(system, api, cid, "今天北京天气如何？", "beijing")
        assert ("geo", "北京") in outbound
        outbound.clear()
        await _answer(system, api, cid, message, "bare-reply")
        assert not outbound


async def test_city_switch_time_followup_and_explicit_clarification(repos, tmp_path, outbound):
    system = session(tmp_path, repos, ScriptedModelAdapter([result_step("不客气。")]))
    async with system.lifespan(), clients(system) as (api, _, __):
        cid = await new(api)
        first, _, _ = await _answer(system, api, cid, "今天天气如何？", "ask")
        assert "哪个城市" in first and not outbound
        await _answer(system, api, cid, "上海", "clarified")
        assert ("geo", "上海") in outbound
        outbound.clear()
        await _answer(system, api, cid, "换成北京", "switch")
        assert ("geo", "北京") in outbound and all("上海" not in value for _, value in outbound)
        outbound.clear()
        await _answer(system, api, cid, "谢谢你", "thanks")
        assert not outbound
        reply, _, _ = await _answer(system, api, cid, "不用记忆，明天呢", "tomorrow")
        assert ("geo", "北京") in outbound and "2026-11-14" in reply
        outbound.clear()
        reply, _, _ = await _answer(system, api, cid, "改查王小明", "uncertain")
        assert "哪个城市" in reply and not outbound
