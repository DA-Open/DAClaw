"""Daily weather via the account API and real scheduler with a controlled forecast."""
from datetime import datetime, timedelta
from urllib.parse import parse_qs, urlsplit
from zoneinfo import ZoneInfo

import pytest

from harness.personal import weather
from harness.personal.weather import Forecast, Hour
from .test_scheduled_tasks import BASE, NOW, ApiPilot, Clock, LoopbackFeishu, TestPage, configure, inputs, run_list
from .test_w4_http_ops import backend, response_json  # noqa: F401


@pytest.mark.asyncio
async def test_forecast_matches_city_alias_and_refuses_incomplete_hours(monkeypatch):
    names = []
    now = datetime(2026, 12, 14, 8, tzinfo=ZoneInfo("Asia/Shanghai"))
    hourly = {"time": [f"2026-12-14T{i:02}:00" for i in range(24)], "temperature_2m": [19] * 24,
              "wind_speed_10m": [9] * 24, "precipitation_probability": [5] * 24, "weather_code": [1] * 24}

    async def fetch(url):
        if "geocoding" in url:
            name = parse_qs(urlsplit(url).query)["name"][0]
            names.append(name)
            if name == "常州":
                return {}
            return {"results": [{"name": "常州市", "feature_code": "PPLA2", "timezone": "Asia/Shanghai",
                                 "latitude": 31.77, "longitude": 119.95}]}
        return {"timezone": "Asia/Shanghai", "hourly": hourly}

    monkeypatch.setattr(weather, "_json", fetch)
    result = await weather.forecast("常州", now)
    assert names == ["常州", "常州市"] and len(result.hours) == 24
    # An available daytime slot is not sufficient to promise a full dry 24h.
    text = result.summary(now, activities=True, preferences=["推荐洗车", "以后不打球"])
    assert "散步" in text and "打球" not in text and "洗车" not in text
    hourly["temperature_2m"][12] = None
    assert await weather.forecast("常州市", now) is None
    assert await weather.forecast("常州市", now + timedelta(days=1)) is None


def briefing(**overrides):
    return {"kind": "web_search", "instruction": "每天北京天气", "name": "天气简报",
            "schedule": {"kind": "daily", "local_time": "08:11", "timezone": "Asia/Shanghai"},
            "source": {"query": "北京天气", "weather": {"city": "北京", "activities": True,
                       "quiet_start": "22:00", "quiet_end": "07:00"}},
            "delivery": {"web": True}, "use_preferences": True, **overrides}


def report(city, now, rain):
    start = now.astimezone(ZoneInfo("Asia/Shanghai")).replace(hour=0, minute=0, second=0, microsecond=0)
    return Forecast(city, start.date(), tuple(Hour(start + timedelta(hours=i), 22, rain, 10, 61 if rain else 1)
                                             for i in range(48)), "https://example.org/forecast")


@pytest.mark.asyncio
async def test_daily_weather_refreshes_same_source_and_respects_preferences(backend, tmp_path):
    clock = Clock(NOW)
    with LoopbackFeishu().serve() as peer:
        pilot = ApiPilot(tmp_path, peer, backend, runtime_clock=clock)
        configure(pilot)
        await pilot.reset_database()
        async with pilot.running(schedule=False) as api:
            runner = inputs(pilot, TestPage())
            calls = []

            async def forecast(city, instant):
                calls.append((city, instant))
                return report(city, instant, 90 if len(calls) == 1 else 0)

            runner.weather_forecast = forecast
            assert (await response_json(api.get(BASE)))["daily_weather"] == 1
            memory = await response_json(api.post("/memories", json={
                "kind": "preference", "summary": "运动", "tags": ["advice.weather"], "text": "我喜欢打球"}))
            headers = {"Idempotency-Key": "stable-preview"}
            item = await response_json(api.post(BASE, json=briefing(), headers=headers))
            repeated = await response_json(api.post(BASE, json=briefing(), headers=headers))
            assert item["id"] == repeated["id"]
            assert (await api.post(BASE, json=briefing(name="different"), headers=headers)).status_code == 409
            clock.advance(61)
            for expected in ("室内阅读", "打球", "散步"):
                await runner.tick()
                await runner.tick()
                run = (await run_list(api, item["id"]))["items"][0]
                assert run["status"] == "searched" and expected in run["summary"]
                assert run["delivery"]["web"] == "recorded" and run["message_id"]
                assert run["sources"][0]["url"] == "https://example.org/forecast"
                if expected == "打球":
                    await response_json(api.post("/memories/" + memory["id"] + "/forget"))
                clock.advance(86400)
            assert len(calls) == 3 and len((await run_list(api, item["id"]))["items"]) == 3
            await response_json(api.patch(BASE + "/" + item["id"], json={
                "source": {"query": "北京天气", "weather": {"city": "北京", "activities": False}},
                "use_preferences": False}))
            await runner.tick()
            latest = (await run_list(api, item["id"]))["items"][0]
            assert "活动建议" not in latest["summary"] and "当地预报" in latest["summary"]
            clock.advance(86400 + 7200)
            await runner.tick()
            latest = (await run_list(api, item["id"]))["items"][0]
            assert latest["status"] == "skipped" and not latest["message_id"] and len(calls) == 4


@pytest.mark.asyncio
async def test_weather_validation_and_no_stale_fallback(backend, tmp_path):
    clock = Clock(NOW)
    with LoopbackFeishu().serve() as peer:
        pilot = ApiPilot(tmp_path, peer, backend, runtime_clock=clock)
        configure(pilot)
        await pilot.reset_database()
        async with pilot.running(schedule=False) as api:
            runner = inputs(pilot, TestPage())
            for changes in ({"city": "https://example.org"}, {"quiet_end": "09:00"},
                            {"quiet_start": None}, {"activities": False}):
                spec = briefing()
                spec["source"]["weather"].update(changes)
                assert (await api.post(BASE, json=spec)).status_code in (400, 422)
            item = await response_json(api.post(BASE, json=briefing()))

            async def unavailable(city, instant):
                return None

            runner.weather_forecast = unavailable
            clock.advance(61)
            await runner.tick()
            latest = (await run_list(api, item["id"]))["items"][0]
            assert latest["status"] == "no_results" and not latest["message_id"]


@pytest.mark.asyncio
async def test_weather_outbox_checks_feedback_again_after_restart(backend, tmp_path):
    clock = Clock(NOW)
    with LoopbackFeishu().serve() as peer:
        pilot = ApiPilot(tmp_path, peer, backend, runtime_clock=clock)
        configure(pilot)
        await pilot.reset_database()
        async with pilot.running(schedule=False) as api:
            runner = inputs(pilot, TestPage())
            memory = await response_json(api.post("/memories", json={
                "kind": "preference", "summary": "运动", "tags": ["advice.weather"], "text": "我喜欢打球"}))
            item = await response_json(api.post(BASE, json=briefing(delivery={"web": True, "feishu": True})))

            async def sunny(city, instant):
                return report(city, instant, 0)

            runner.weather_forecast = sunny
            clock.advance(61)
            claim, = await runner.store.claim_due(clock())
            await runner._run(claim)
            latest = (await run_list(api, item["id"]))["items"][0]
            assert "打球" in latest["summary"] and not peer.messages
            await response_json(api.post("/memories/" + memory["id"] + "/forget"))
        async with pilot.running(schedule=False) as api:
            runner = inputs(pilot, TestPage())
            await runner.tick()
            await runner.tick()
            latest = (await run_list(api, item["id"]))["items"][0]
            assert "打球" not in latest["summary"] and "_advice" not in latest["sources"][0]
            assert len(peer.messages) == 1
            assert "打球" not in peer.messages[0]["content"]
            assert (await run_list(api, item["id"]))["items"][0]["delivery"]["feishu"] == "succeeded"
