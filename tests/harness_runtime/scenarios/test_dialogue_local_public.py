"""P1/P2 through the real dialogue HTTP, Worker, Gateway and stored reply."""
from datetime import UTC, datetime

import pytest

from harness.contracts import TaskStatus, ToolResult
from harness.personal import recommendations
from harness.personal.web_page import PageSnapshot
from harness.runtime.models import ScriptedModelAdapter, result_step
from harness.tools.connectors import dialogue_evidence

from ..fakes import ACTOR, Clock
from ..unit.test_repositories import repos
from .test_dialogue import clients, page, send
from .test_w4_http_ops import response_json
from .test_w6_s4b_memory import setup

pytestmark = pytest.mark.asyncio


async def _answer(system, api, cid, question, key, **options):
    accepted = await response_json(send(api, cid, question, key, **options))
    run = await system.worker().run_once()
    assert run.status is TaskStatus.SUCCEEDED, run.error
    messages = (await page(api, cid, around=accepted["reply_id"]))["items"]
    return messages[-1]["text"], accepted["task_id"], accepted["reply_id"]


def _hit(url, title):
    return {"url": url, "title": title, "snippet": "没有可用于核对的时间"}


async def test_library_clarifies_same_branch_actual_hours_and_late_exception(repos, tmp_path, monkeypatch):
    clock = Clock(datetime(2026, 11, 13, 2, tzinfo=UTC))
    schedule = "https://library.sh.cn/regular-hours"
    closed = "https://library.sh.cn/temporary-closure"
    mistaken = "https://library.other.edu.cn/library-hours"
    searched, read = [], []
    snapshots = {
        schedule: PageSnapshot("上海图书馆开放时间", """
发布时间 2025-01-01
西馆
周一至周日 07:00–18:00
上海图书馆 东馆
开放时间 周一至周日 09:00–12:00、13:30–20:00，19:30 停止入馆
自习室 开放时间 08:00–21:00
""", "old-table-still-in-force"),
        closed: PageSnapshot("上海图书馆东馆临时公告",
                             ("公告归档和导航段落\n" * 500) + "\n2026-11-14 东馆临时闭馆一天（设备维护）",
                             "late-announcement"),
        mistaken: PageSnapshot("另一城市的图书馆", "西馆 08:00–19:00", "foreign-branch"),
    }

    async def search(query):
        searched.append(query)
        return {"provider": "fixture", "results": [
            _hit(mistaken, "其他分馆介绍"), _hit(schedule, "上海图书馆开放时间"),
            _hit(closed, "上海图书馆东馆临时公告"),
        ]}

    async def read_page(url):
        read.append(url)
        return snapshots[url]

    monkeypatch.setattr(dialogue_evidence, "search_web", search)
    monkeypatch.setattr(dialogue_evidence, "read_public_page", read_page)
    model = ScriptedModelAdapter()
    system = setup(tmp_path, repos, model, clock=clock)
    async with system.lifespan(), clients(system) as (api, _, __):
        cid = (await response_json(api.get("/conversations/dara")))["id"]
        first, _, _ = await _answer(system, api, cid, "图书馆几点开门", "clarify")
        assert "馆名" in first and not searched
        second, _, reply_id = await _answer(system, api, cid, "上海图书馆东馆", "identify")
        assert "09:00–12:00" in second and "13:30–20:00" in second and "19:30" in second
        assert schedule in second and "21:00" not in second and "07:00" not in second
        third, task_id, _ = await _answer(system, api, cid, "明天能去吗", "closure", reply_to=reply_id)
        assert "2026-11-14" in third and "闭馆" in third and "设备维护" in third and closed in third
        assert "09:00" not in third and "东馆" in third
        assert all("上海图书馆" in query and "东馆" in query for query in searched)
        receipt_actions = await repos.actions.list_for_task(task_id)
        verified = [ToolResult.model_validate_json((await system.artifacts.read(row.result_ref, ACTOR)).content)
                    for row in receipt_actions if row.tool == "public.read_page" and row.status.value == "succeeded"]
        receipt, = [result for result in verified if result.data["url"] == closed]
        assert receipt.data["truncated"] and "设备维护" in receipt.data["text"]
        assert not model.calls


async def test_advice_cannot_overwrite_checked_hours_or_claim_availability(repos, tmp_path, monkeypatch):
    clock = Clock(datetime(2026, 11, 13, 2, tzinfo=UTC))
    url = "https://library.sh.cn/regular-hours"
    queries = []

    async def search(query):
        queries.append(query)
        return {"provider": "fixture", "results": [_hit(url, "上海图书馆开放时间")]}

    async def read(link):
        return PageSnapshot("上海图书馆开放时间", "上海图书馆 东馆\n开放时间 周一至周日 09:00–20:00", "regular")

    monkeypatch.setattr(dialogue_evidence, "search_web", search)
    monkeypatch.setattr(dialogue_evidence, "read_public_page", read)
    model = ScriptedModelAdapter([
        result_step('{"title":"工程书","author":"作者甲","reason":"包含检索评测实践。"}'),
        result_step('{"title":"另一册","author":"作者乙","reason":"今天可借，18:00 关门。"}'),
    ])
    system = setup(tmp_path, repos, model, clock=clock)
    async with system.lifespan(), clients(system) as (api, _, __):
        cid = (await response_json(api.get("/conversations/dara")))["id"]
        memory = await response_json(api.post("/memories", json={"kind": "preference", "summary": "研究方向",
            "tags": ["advice.books"], "text": "Agent 检索工程实践"}))
        question = "今天上海图书馆东馆几点开门"
        for key, query in (("first", question), ("only", question + "，只告诉我几点"), ("invalid", question)):
            answer, _, _ = await _answer(system, api, cid, query, key)
            assert "09:00–20:00" in answer and "18:00" not in answer
            if key == "first":
                assert "工程书" in answer and "可借状态未核实" in answer
            else:
                assert "阅读建议" not in answer
        await response_json(api.post("/memories/" + memory["id"] + "/forget"))
        answer, _, _ = await _answer(system, api, cid, question, "forgot")
        assert "阅读建议" not in answer and "09:00–20:00" in answer
        assert len(model.calls) == 2 and all("Agent" not in q and "工程" not in q for q in queries)


async def test_conflicting_library_hours_get_one_targeted_recheck(repos, tmp_path, monkeypatch):
    clock = Clock(datetime(2026, 11, 13, 2, tzinfo=UTC))
    a, b = "https://library.sh.cn/a", "https://library.sh.cn/b"
    follow = "https://library.sh.cn/dynamic"
    submitted = []
    fetched = []

    async def search(query):
        submitted.append(query)
        hits = [_hit(follow, "临时调整")] if "临时调整" in query else [_hit(a, "常设表一"), _hit(b, "常设表二")]
        return {"provider": "fixture", "results": hits}

    async def read(url):
        fetched.append(url)
        if url == follow:
            raise ConnectionError("dynamic page has no readable body")
        return PageSnapshot("上海图书馆东馆 开放时间",
                            f"东馆 开放时间 周五 {'09:00–18:00' if url == a else '10:00–18:00'}", "conflicting")

    monkeypatch.setattr(dialogue_evidence, "search_web", search)
    monkeypatch.setattr(dialogue_evidence, "read_public_page", read)
    system = setup(tmp_path, repos, ScriptedModelAdapter(), clock=clock)
    async with system.lifespan(), clients(system) as (api, _, __):
        cid = (await response_json(api.get("/conversations/dara")))["id"]
        reply, tid, _ = await _answer(system, api, cid, "上海图书馆东馆今天几点开", "conflict")
        assert "冲突" in reply and "未核实" in reply and "09:00" not in reply and "10:00" not in reply
        assert len(submitted) == 3 and "临时调整" in submitted[-1]
        assert fetched == [a, b, follow]
        assert {a.logical_key for a in await repos.actions.list_for_task(tid)} == {
            "step-0.0", "step-0.1", "step-0.2", "step-0.4", "step-0.5",
        }


async def test_weather_city_local_day_hourly_conditions_and_privacy(repos, tmp_path, monkeypatch):
    clock = Clock(datetime(2026, 11, 13, 18, 5, tzinfo=UTC))  # 已是北京时间 14 日
    default = "嘉兴"
    default_calls, queries, pages = [], [], []

    async def default_city(dialogue, actor):
        default_calls.append(actor.actor_id)
        return default

    async def search(query):
        queries.append(query)
        if query.endswith("天气 气象台 逐小时预报"):
            day, city, *_ = query.split()
            return {"provider": "Open-Meteo", "results": [{
                "url": "https://api.open-meteo.com/v1/forecast", "title": f"{city} {day} 逐小时预报",
                "date": day, "date_kind": "forecast_day", "observed_at": clock().isoformat(),
                "snippet": f"{city} {day} 当地预报\n12–21°C，最大小时降水概率 55%。\n当地小时 " +
                           "16时 18°C/10%/11，17时 17°C/15%/12，18时 16°C/40%/20",
            }]}
        return {"provider": "fixture", "results": []}

    async def unexpected(url):
        pages.append(url)
        pytest.fail("structured forecast should not be fetched as HTML")

    monkeypatch.setattr(recommendations, "default_city", default_city)
    monkeypatch.setattr(dialogue_evidence, "search_web", search)
    monkeypatch.setattr(dialogue_evidence, "read_public_page", unexpected)
    model = ScriptedModelAdapter([result_step("本轮不联网。")])
    system = setup(tmp_path, repos, model, clock=clock)
    async with system.lifespan(), clients(system) as (api, _, __):
        cid = (await response_json(api.get("/conversations/dara")))["id"]
        local, _, _ = await _answer(system, api, cid, "今日天气", "default")
        assert "按你设置的嘉兴" in local and "2026-11-14" in local and "你现在在" not in local
        assert len(default_calls) >= 1 and queries[0].startswith("2026-11-14 嘉兴 天气")
        old = len(default_calls)
        explicit, _, _ = await _answer(system, api, cid, "我在北京，今天天气怎么样", "explicit")
        assert "北京" in explicit and "嘉兴" not in explicit and len(default_calls) == old
        assert queries[-2].startswith("2026-11-14 北京 天气") and all("我在" not in q for q in queries)
        london, _, _ = await _answer(system, api, cid, "伦敦今天下午适合打球吗", "london")
        assert "2026-11-13" in london and "Europe/London" in london and "适合打球" not in london
        assert queries[-2].startswith("2026-11-13 伦敦 天气")
        other, _, _ = await _answer(system, api, cid, "今天常州天气怎么样", "changzhou")
        assert "常州" in other and queries[-2].startswith("2026-11-14 常州 天气")
        travel, _, _ = await _answer(system, api, cid, "我在南通，今天下午适合打球吗", "ball")
        assert "16:00–18:00" in travel and "可考虑打球" in travel and queries[-2].startswith("2026-11-14 南通 天气")
        follow, _, _ = await _answer(system, api, cid, "今天适合做什么", "follow")
        assert "南通" in follow
        model._script.append(result_step("本次先不安排球类活动。"))
        await _answer(system, api, cid, "今天不打球", "override")
        changed, _, _ = await _answer(system, api, cid, "今天适合做什么", "instead")
        assert "南通" in changed and "打球" not in changed and "散步" in changed
        assert all("打球" not in query for query in queries)
        before = len(queries)
        before_defaults = len(default_calls)
        await _answer(system, api, cid, "不用记忆也别联网，今天北京天气如何", "offline")
        assert len(queries) == before and len(default_calls) == before_defaults and not pages

async def test_service_and_weekday_rows_do_not_become_a_branch_schedule():
    from harness.dialogue_local_evidence import library_conclusion, page_facts

    target = {"kind": "library", "venue": "示例图书馆", "branch": "东馆",
              "service": "opening", "day": "2026-12-14", "timezone": "Asia/Shanghai"}
    title = "读者须知 - 示例图书馆"
    url = "https://library.example.gov.cn/guide"
    body = """
读者须知目录
普通借阅区读者须知（淮海路本馆）
日常安排：
周一：13:30-20:30
周二至周日：9:00-20:30
示例图书馆（东馆）借阅需知
外借（含续借）
文献申请时间为上午9:00-11:00，下午13:00-16:00
古籍阅览室（淮海路本馆）
开放时间：周一13:30-17:00，周二至周六9:00-17:00
文印服务须知（东馆）
服务时间：
人工：周一13：30~18：00；周二~周日9：00~18：00
自助：周一13：30~20：30；周二~周日9：00~20：30
"""
    assert page_facts(target, url, title, body) == []
    assert library_conclusion(target, [])[0] == "missing"
    official_row = """
示例图书馆 东馆
全馆开放时间：
周一 11:10–12:20、13:40–18:10；周二到周日 07:00–20:00
17:45 停止入馆
自习室 开放时间 08:00–21:30
"""
    verdict, answer = library_conclusion(target, page_facts(target, url, title, body + official_row))
    assert verdict == "confirmed"
    assert "11:10–12:20" in answer and "13:40–18:10" in answer and "17:45" in answer
    assert not any(value in answer for value in ("07:00", "09:00", "13:30", "20:30", "21:30"))
