"""Preference corrections are owned, reversible and scoped to recommendations."""
import pytest

from harness.contracts import TaskStatus
from harness.personal.dialogue_profile import prompt_preferences
from harness.personal.recommendations import default_city, weather_preferences
from harness.runtime.models import ScriptedModelAdapter, result_step
from ..fakes import ACTOR, Clock
from ..unit.test_repositories import repos
from .test_dialogue import clients, send
from .test_dialogue_personal import new
from .test_dialogue_preference_selection import _preference
from .test_w4_http_ops import response_json
from .test_w6_s4b_memory import setup

pytestmark = pytest.mark.asyncio


async def test_activity_corrections_and_scoped_briefings(repos, tmp_path):
    from harness.personal.dialogue_memory import _advice_correction
    from harness.personal.recommendations import activity_choices, context_preferences

    for value in ("以后不推荐洗车", "我没车，以后别推洗车", "别再给我推荐洗车了"):
        assert _advice_correction({"text": value}) == "advice.weather"
        assert activity_choices([value, "提醒我洗车"]) == {"wash": False}
    assert activity_choices(["地球科学"]) == {}
    clock = Clock()
    system = setup(tmp_path, repos, ScriptedModelAdapter(), clock=clock)
    async with system.lifespan(), clients(system) as (api, _, __):
        await _preference(api, "书籍", "少推科普，多推工程实践", tags=["advice.books"])
        await _preference(api, "天气", "下次提醒我洗车", tags=["advice.weather"])
        clock.advance(60)
        await _preference(api, "不推荐洗车", "不推荐洗车")
        assert await context_preferences(system.dialogue, ACTOR, "图书馆选书") == ["少推科普，多推工程实践"]
        assert not await context_preferences(system.dialogue, ACTOR, "展览")
        assert activity_choices(await weather_preferences(system.dialogue, ACTOR)) == {"wash": False}


async def test_personal_advice_is_scoped_and_city_requires_permission(repos, tmp_path):
    system = setup(tmp_path, repos, ScriptedModelAdapter())
    actor = ACTOR
    async with system.lifespan(), clients(system) as (api, _, _):
        await _preference(api, "常住地", "北京")
        assert await default_city(system.dialogue, actor) is None
        city = await _preference(api, "常用天气城市", "上海", tags=["weather.city"])
        assert await default_city(system.dialogue, actor) == "上海"
        books = await _preference(api, "阅读", "选书优先 Agent 工程实践", tags=["advice.books"])
        sport = await _preference(api, "运动", "以后别推荐洗车", tags=["advice.weather"])
        library = await prompt_preferences(system.dialogue, actor, "图书馆今天开门吗")
        assert books["id"] in library and sport["id"] not in library and city["id"] not in library
        assert await weather_preferences(system.dialogue, actor) == ["以后别推荐洗车"]
        assert await prompt_preferences(system.dialogue, actor, "不用记忆，今日天气") == {}
        await response_json(api.post("/memories/" + city["id"] + "/forget"))
        assert await default_city(system.dialogue, actor) is None


async def test_feedback_on_reply_requires_confirmation_and_today_is_temporary(repos, tmp_path):
    model = ScriptedModelAdapter([result_step("收到。") for _ in range(3)])
    system = setup(tmp_path, repos, model)
    async with system.lifespan(), clients(system) as (api, peer, _):
        cid = await new(api)
        original = await response_json(send(api, cid, "帮我安排周末时间", "intro"))
        assert (await system.worker().run_once()).status is TaskStatus.SUCCEEDED
        for key, text in (("once", "今天不打球"), ("future", "以后别给我推荐洗车")):
            await response_json(send(api, cid, text, key, reply_to=original["message_id"]))
            assert (await system.worker().run_once()).status is TaskStatus.SUCCEEDED
        view = await response_json(api.get("/me/memory?include_text=true"))
        assert not view["confirmed"] and len(view["candidates"]) == 1
        pending = view["candidates"][0]
        assert pending["text"] == "以后别给我推荐洗车"
        assert not (await response_json(peer.get("/me/memory")))["candidates"]
        confirmed = await response_json(api.post("/memories/" + pending["id"] + "/confirm"))
        assert "advice.weather" in confirmed["tags"]
        assert await weather_preferences(system.dialogue, ACTOR) == [pending["text"]]
