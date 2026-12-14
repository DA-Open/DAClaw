"""Cross-topic feedback, actual Worker inputs, and re-reading stable public pages."""
import pytest

from harness.dialogue_web import live_public, permits_public_body
from harness.personal.recommendations import ADVICE_POLICY
from harness.runtime.models import ScriptedModelAdapter, result_step
from harness.personal.web_page import PageSnapshot
from harness.personal.web_search import _index_terms, _relevant
from harness.tools.connectors import dialogue_evidence
from .test_dialogue import send
from ..unit.test_repositories import repos
from .test_dialogue import clients
from .test_dialogue_preference_selection import _ask, _preference, _refs, _ref
from .test_scheduled_tasks import BASE, NOW, ApiPilot, Clock, LoopbackFeishu, TestAdapter, TestPage, configure, inputs, run_list
from .test_w4_http_ops import backend, response_json  # noqa: F401
from .test_w6_s4b_memory import setup


def test_general_public_request_does_not_override_privacy():
    for question in ("今天科技展览几点开始", "本周机场快线班次", "Zotero 和 Mendeley 怎么选", "今年补贴申报截止日期"):
        assert live_public(question)
    for text in ("不要联网，今天科技展览几点开始", "今天我的公司内部展览几点开始"):
        assert not permits_public_body({"mode": "text", "text": text})


def test_index_keeps_object_after_question_word_and_handles_comparisons():
    query, subject = _index_terms("2026-12-14 上海有哪些展览 官方资料")
    assert "展览" in query and "上海" in query
    assert not _relevant({"title": "上海官网", "url": "https://example.org", "snippet": "公司简介"}, subject)
    assert "releases" not in _index_terms("Zotero 和 Mendeley 怎么选 官方资料")[0]


@pytest.mark.asyncio
async def test_advice_feedback_reaches_worker_but_not_public_query(repos, tmp_path, monkeypatch):
    model = ScriptedModelAdapter()
    system = setup(tmp_path, repos, model)
    queries = []
    url = "https://example.org/exhibit"

    async def search(query):
        queries.append(query)
        return {"provider": "test", "results": [{"url": url, "title": "设计展览", "snippet": "东门开放"}]}

    async def read(link):
        assert link == url
        return PageSnapshot("设计展览", "原计划开放。" + "无关资料。" * 1100 + "最新通知：东门临时关闭，仅南门开放。", "test")

    monkeypatch.setattr(dialogue_evidence, "search_web", search)
    monkeypatch.setattr(dialogue_evidence, "read_public_page", read)
    async with system.lifespan(), clients(system) as (api, _, __):
        cid = (await response_json(api.post("/conversations", json={})))["id"]
        model._script.extend([result_step("可以考虑参观。"), result_step("已收到。")])
        original = await response_json(send(api, cid, "给我一个休闲建议", "proposal"))
        await system.worker().run_once()
        text = "以后推荐展览优先考虑地铁直达"
        await response_json(send(api, cid, text, "feedback", reply_to=original["reply_id"]))
        await system.worker().run_once()
        candidates = (await response_json(api.get("/me/memory?include_text=true")))["candidates"]
        assert len(candidates) == 1 and candidates[0]["text"] == text
        approved = await response_json(api.post("/memories/" + candidates[0]["id"] + "/confirm"))
        assert "advice.context" in approved["tags"]
        ctx = await _ask(system, model, api, "今天上海有哪些设计展览", "exhibit")
        assert _ref(approved) in _refs(ctx) and "东门临时关闭" in str(ctx.messages)
        assert len(queries) == 2 and all("展览" in q and "地铁" not in q for q in queries)
        assert ADVICE_POLICY in ctx.messages[1]["content"]


@pytest.mark.asyncio
async def test_worker_advice_is_scoped_and_optional(repos, tmp_path):
    model = ScriptedModelAdapter()
    system = setup(tmp_path, repos, model)
    async with system.lifespan(), clients(system) as (api, peer, _):
        text = "以后推荐展览优先考虑地铁直达"
        pref = await _preference(api, text, text, tags=["advice.context"])
        query = "如何安排展览参观路线"
        ctx = await _ask(system, model, api, query, "visit")
        assert _ref(pref) in _refs(ctx) and ADVICE_POLICY in ctx.messages[1]["content"]
        for question, key in (("帮我比较两种整理文献的方法", "methods"), ("只要展览名称", "facts"),
                              ("不用记忆，如何安排展览参观路线", "optout")):
            assert _ref(pref) not in _refs(await _ask(system, model, api, question, key))
        await response_json(api.post("/memories/" + pref["id"] + "/forget"))
        assert _ref(pref) not in _refs(await _ask(system, model, api, query, "withdrawn"))


@pytest.mark.asyncio
async def test_scheduled_briefing_reads_original_and_withdraws_advice(backend, tmp_path):
    clock, page, model = Clock(NOW), TestPage(), TestAdapter()
    with LoopbackFeishu().serve() as peer:
        pilot = ApiPilot(tmp_path, peer, backend, runtime_clock=clock)
        configure(pilot)
        await pilot.reset_database()
        async with pilot.running(schedule=False) as api:
            runner = inputs(pilot, page, model)
            assert (await response_json(api.get(BASE)))["contextual_briefing"] == 1
            topic, text = "设计展览", "以后推荐展览优先考虑地铁直达"
            memory = await _preference(api, text, text, tags=["advice.context"])
            await _preference(api, "文献整理", "优先本地文献工具", tags=["advice.context"])
            spec = {"kind": "web_search", "instruction": "每日查设计展览", "name": "设计展览简报",
                    "schedule": {"kind": "daily", "local_time": "08:11", "timezone": "Asia/Shanghai"},
                    "source": {"query": topic, "briefing": True}, "delivery": {"web": True}, "use_preferences": True}
            headers = {"Idempotency-Key": "exhibition-review"}
            task = await response_json(api.post(BASE, json=spec, headers=headers))
            replay = await response_json(api.post(BASE, json=spec, headers=headers))
            assert task["id"] == replay["id"]
            queries = []

            async def search(query, *, limit):
                queries.append(query)
                return {"provider": "test", "results": [
                    {"url": f"https://example.org/{i}", "title": "设计展览", "snippet": "常设展览"} for i in (1, 2)]}

            runner.web_search = search
            page.text = "设计展览首日，东门连接地铁站。"
            model.result = {"findings": [{"source": 1, "quote": page.text}, {"source": 2, "quote": page.text}],
                            "suggestion": "可从东门入场", "reason": "方便乘坐地铁"}
            clock.advance(61)
            await runner.tick()
            latest = (await run_list(api, task["id"]))["items"][0]
            assert page.text in latest["summary"] and "可从东门" in latest["summary"]
            assert len(latest["sources"]) == 2 and "_advice" not in str(latest)
            assert model.calls[0][1]["preferences"] == [text]
            await response_json(api.patch(BASE + "/" + task["id"], json={"use_preferences": False}))
            stripped = (await run_list(api, task["id"]))["items"][0]
            assert "可从东门" not in stripped["summary"] and page.text in stripped["summary"]
            await response_json(api.patch(BASE + "/" + task["id"], json={"use_preferences": True}))
            await response_json(api.post("/memories/" + memory["id"] + "/forget"))
            latest = (await run_list(api, task["id"]))["items"][0]
            assert "可从东门" not in latest["summary"] and page.text in latest["summary"]
            clock.advance(86400)
            page.text = "东门维修，设计展览改由南门入场。"
            model.result = {"findings": [{"source": 1, "quote": page.text}]}
            await runner.tick()
            latest = (await run_list(api, task["id"]))["items"][0]
            assert page.text in latest["summary"] and model.calls[-1][1]["preferences"] == []
            clock.advance(86400)
            model.result["findings"][0]["quote"] = "凭空捏造的一条通知。"
            await runner.tick()
            latest = (await run_list(api, task["id"]))["items"][0]
            assert latest["status"] == "no_results" and not latest["message_id"]
            clock.advance(86400 + 7200)
            await runner.tick()
            expired = (await run_list(api, task["id"]))["items"][0]
            assert expired["status"] == "skipped" and not expired["message_id"]
            assert queries == [topic] * 3 and len(page.calls) == 6 and len(model.calls) == 3
