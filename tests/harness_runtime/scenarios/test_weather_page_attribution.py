"""Weather evidence through the dialogue API, Worker and persisted read receipts."""
from datetime import UTC, datetime

import pytest

from harness.contracts import TaskStatus, ToolResult
from harness.personal.web_page import PageSnapshot
from harness.runtime.models import ScriptedModelAdapter
from harness.tools.connectors import dialogue_evidence

from ..fakes import ACTOR, Clock
from ..unit.test_repositories import repos  # noqa: F401
from .test_dialogue import clients, page, send
from .test_w4_http_ops import response_json
from .test_w6_s4b_memory import setup


pytestmark = pytest.mark.asyncio
URL = "https://weather.cma.cn/synthetic-attribution"
DAY = "2026-11-13"
LOCAL = f"北京 {DAY} 天气预报 4°C 多云"
OTHER = f"上海 {DAY} 天气预报 22°C 晴"
LOCAL_WARNING = f"北京 {DAY} 大风蓝色预警"
OTHER_WARNING = f"上海 {DAY} 暴雨红色预警"


async def _check_turn(tmp_path, repos, monkeypatch, title, body, *, hourly=False, service=None,
                      url=URL, extra_pages=()):
    clock = Clock(datetime(2026, 11, 13, 2, tzinfo=UTC))
    searches, reads = [], []
    pages = {url: (title, body), **dict(extra_pages)}

    async def search(query):
        searches.append(query)
        hits = [{"url": page_url, "title": page_title, "snippet": "合成网页"}
                for page_url, (page_title, _) in pages.items()]
        if hourly and query.endswith("逐小时预报"):
            hits.insert(0, {"url": "https://api.open-meteo.com/v1/forecast",
                            "title": f"北京 {DAY} 逐小时预报", "date": DAY,
                            "date_kind": "forecast_day", "observed_at": clock().isoformat(),
                            "snippet": "当地预报\n1–6°C，多云"})
        return {"provider": "fixture", "results": hits}

    async def read(url):
        reads.append(url)
        page_title, page_body = pages[url]
        return PageSnapshot(page_title, page_body, "weather-fixture")

    monkeypatch.setattr(dialogue_evidence, "search_web", search)
    monkeypatch.setattr(dialogue_evidence, "read_public_page", read)
    question = {
        "alerts": "今天北京天气有预警吗？只告诉我预警，不用报温度。",
        "weather_alerts": "今天北京天气如何？只告诉我预报和气象预警。",
    }.get(service, "今天北京天气如何？只告诉我天气。")
    model = ScriptedModelAdapter()
    system = setup(tmp_path, repos, model, clock=clock)
    async with system.lifespan(), clients(system) as (api, _, __):
        cid = (await response_json(api.get("/conversations/dara")))["id"]
        response = await response_json(send(api, cid, question, "weather"))
        outcome = await system.worker().run_once()
        assert outcome.status is TaskStatus.SUCCEEDED, outcome.error
        replies = (await page(api, cid, around=response["reply_id"]))["items"]
        reply = next(item["text"] for item in replies if item["id"] == response["reply_id"])
        actions = await repos.actions.list_for_task(response["task_id"])
        evidence = []
        for action in actions:
            if action.tool == "public.read_page" and action.status.value == "succeeded":
                receipt = ToolResult.model_validate_json((await system.artifacts.read(action.result_ref, ACTOR)).content)
                evidence.extend(receipt.data["local_evidence"])
        assert sum(action.tool == "public.read_page" and action.status.value == "succeeded"
                   for action in actions) == len(pages)
    assert len(searches) == 2 and sorted(reads) == sorted(pages) and not model.calls
    assert all(item["city"] == "北京" and item["day"] == DAY for item in evidence)
    return reply, evidence


@pytest.mark.parametrize("other_first", [True, False], ids=["other-first", "target-first"])
async def test_forecast_selects_the_requested_city_in_either_order(repos, tmp_path, monkeypatch, other_first):
    rows = [OTHER, LOCAL] if other_first else [LOCAL, OTHER]
    reply, evidence = await _check_turn(tmp_path, repos, monkeypatch, "北京、上海天气预报", "\n".join(rows))
    assert [item["daily"] for item in evidence] == [LOCAL]
    assert LOCAL in reply and "22°C" not in reply and URL in reply


@pytest.mark.parametrize("other_first", [True, False], ids=["other-first", "target-first"])
async def test_warning_selects_the_requested_city_in_either_order(repos, tmp_path, monkeypatch, other_first):
    rows = [OTHER_WARNING, LOCAL_WARNING] if other_first else [LOCAL_WARNING, OTHER_WARNING]
    reply, evidence = await _check_turn(tmp_path, repos, monkeypatch, "北京、上海气象预警", "\n".join(rows), hourly=True)
    assert [item["warning"] for item in evidence] == [LOCAL_WARNING]
    assert "1–6°C" in reply and LOCAL_WARNING in reply and OTHER_WARNING not in reply and URL in reply


@pytest.mark.parametrize(("title", "body"), [
    ("北京、上海天气预报", f"{OTHER}\n北京 2026-11-14 天气预报 8°C 阴"),
    ("北京、上海天气预报", f"{OTHER}；北京 4°C 多云"),
    ("北京、上海天气预报", f"北京、上海\n{DAY} 天气预报 22°C 晴"),
    ("北京天气预报", f"新余市 {DAY} 天气预报 22°C 晴"),
    ("北京天气预报", f"{DAY} 新余市 22°C 晴"),
    ("北京天气预报", "11月13日 新余市 22°C 晴"),
    ("北京天气预报", f"{OTHER}\n{DAY} 天气预报 22°C 晴"),
    ("北京天气预报", f"北京 {DAY} 天气预报 4°C 多云，11月14日 22°C 晴"),
], ids=["wrong-city-date", "mixed-row", "unbound-row", "other-city-outside-list", "date-before-place",
        "month-before-place", "no-title-inheritance",
        "mixed-dates"])
async def test_forecast_refuses_unbound_city_or_date(repos, tmp_path, monkeypatch, title, body):
    reply, evidence = await _check_turn(tmp_path, repos, monkeypatch, title, body)
    assert evidence == []
    assert "未核实到当日有效的本地预报" in reply and "22°C" not in reply and "4°C" not in reply


@pytest.mark.parametrize("rows", [
    f"{OTHER_WARNING}\n北京 2026-11-14 大风蓝色预警",
    f"{OTHER_WARNING}；北京 大风蓝色预警",
    f"{DAY} 大风蓝色预警",
    f"北京 {DAY} 大风蓝色预警，11月14日 暴雨红色预警",
], ids=["wrong-day", "mixed-city", "unbound", "mixed-dates"])
async def test_warning_does_not_borrow_city_or_date(repos, tmp_path, monkeypatch, rows):
    reply, evidence = await _check_turn(tmp_path, repos, monkeypatch, "北京、上海气象预警", rows, hourly=True)
    assert evidence == []
    assert "1–6°C" in reply and "预警：" not in reply


@pytest.mark.parametrize(("title", "body", "fact"), [
    ("北京天气预报", f"{DAY} 天气预报 4°C 多云", "4°C 多云"),
    ("区域天气信息", f"预计 {DAY} 北京多云，气温 4°C。", "气温 4°C"),
    ("地区天气预报", f"上海天气预报\n{DAY} 晴，最高气温22°C。\n北京天气预报\n{DAY}\n多云，最高气温4°C。",
     "最高气温4°C"),
], ids=["one-city-title", "dated-prose", "explicit-section"])
async def test_attributed_weather_remains_available(repos, tmp_path, monkeypatch, title, body, fact):
    reply, evidence = await _check_turn(tmp_path, repos, monkeypatch, title, body)
    assert len(evidence) == 1 and fact in evidence[0]["daily"]
    assert fact in reply and URL in reply and "22°C" not in reply


async def test_verified_page_warning_survives_without_hourly_forecast(repos, tmp_path, monkeypatch):
    reply, evidence = await _check_turn(tmp_path, repos, monkeypatch, "北京、上海天气预报",
                                       "\n".join([LOCAL, OTHER_WARNING, LOCAL_WARNING]))
    assert [row["warning"] for row in evidence if "warning" in row] == [LOCAL_WARNING]
    assert LOCAL in reply and LOCAL_WARNING in reply and OTHER_WARNING not in reply


@pytest.mark.parametrize(("title", "body"), [
    ("北京天气预报", f"日期：{DAY}\n2026-11-31 多云，气温4°C"),
    ("北京天气预报", f"北京 {DAY} 多云，明日气温22°C"),
    ("区域天气预报", f"北京时间 {DAY} 22°C 晴"),
    ("北京天气预报", f"常州\n{DAY}\n22°C 晴"),
    ("北京天气预报", f"常州 | {DAY} | 22°C 晴"),
    ("北京天气预报", f"城市：常州\n{DAY} 天气预报 22°C 晴"),
    ("区域天气预报", f"北京\n{DAY}\n新闻资讯\n22°C 晴"),
], ids=["invalid-date", "relative-date", "time-reference", "unlisted-city-cells", "unlisted-city-row",
        "unlisted-city-heading", "interrupted-section"])
async def test_uncertain_fragments_do_not_inherit_location_or_date(repos, tmp_path, monkeypatch, title, body):
    reply, evidence = await _check_turn(tmp_path, repos, monkeypatch, title, body)
    assert evidence == []
    assert "未核实到当日有效的本地预报" in reply and "22°C" not in reply and "4°C" not in reply


async def test_weather_keeps_dated_chinese_text(repos, tmp_path, monkeypatch):
    paragraph = "预计2026年11月13日，北京多云，最高气温4℃。"
    reply, evidence = await _check_turn(tmp_path, repos, monkeypatch, "区域天气信息", paragraph)
    assert [row["daily"] for row in evidence] == [paragraph]
    assert paragraph in reply


async def test_an_official_warning_headline_can_stand_on_its_own(repos, tmp_path, monkeypatch):
    reply, evidence = await _check_turn(tmp_path, repos, monkeypatch, LOCAL_WARNING, OTHER)
    assert [row["warning"] for row in evidence] == [LOCAL_WARNING]
    assert LOCAL_WARNING in reply and "22°C" not in reply


async def test_publication_date_does_not_verify_an_alert_day(repos, tmp_path, monkeypatch):
    title = f"北京大风蓝色预警，发布于 {DAY}"
    reply, evidence = await _check_turn(tmp_path, repos, monkeypatch, title, OTHER, hourly=True)
    assert evidence == []
    assert "1–6°C" in reply and "预警：" not in reply


VALID_DAY = f"适用日期：{DAY}"
VALID_PLACE = "适用地区：北京市。"
DAILY_FACT = "最高气温 12°C，全天晴。"
ALERT_FACT = "北京市气象台发布大风黄色预警。"


@pytest.mark.parametrize("date_first", [True, False], ids=["date-first", "place-first"])
@pytest.mark.parametrize(("title", "fact", "key", "service"), [
    ("北京市气象台天气预报", DAILY_FACT, "daily", None),
    ("北京市气象台气象预警", ALERT_FACT, "warning", "alerts"),
    ("北京市气象台气象预警", ALERT_FACT, "warning", "weather_alerts"),
], ids=["forecast", "alert", "combined"])
async def test_adjacent_applicability_fields(repos, tmp_path, monkeypatch, date_first, title, fact, key, service):
    labels = [VALID_DAY, VALID_PLACE] if date_first else [VALID_PLACE, VALID_DAY]
    body = "\n".join([title, *labels, fact, "摘录来自气象台天气服务页面。"])
    reply, evidence = await _check_turn(tmp_path, repos, monkeypatch, title, body, service=service,
                                       hourly=bool(service))
    item, = evidence
    assert fact in item[key] and all(label in item[key] for label in labels)
    assert fact in reply and URL in reply
    assert ("1–6°C" in reply) == (service == "weather_alerts")


@pytest.mark.parametrize("rows", [
    [VALID_DAY, "以下为独立通知", VALID_PLACE],
    [VALID_PLACE, "以下为独立通知", VALID_DAY],
    [VALID_DAY, "适用地区：上海市。"],
    ["适用日期：2026-11-14", VALID_PLACE],
    [VALID_PLACE],
    [VALID_DAY],
    [VALID_DAY, VALID_PLACE, "以下为独立通知"],
    [VALID_DAY, "适用地区：上海市。", "", "适用日期：2026-11-14", VALID_PLACE],
], ids=["date-across-article", "place-across-article", "wrong-city", "wrong-day", "no-date", "no-place",
        "fact-across-article", "two-mismatched-blocks"])
@pytest.mark.parametrize(("title", "fact", "service"), [
    ("北京市气象台天气预报", DAILY_FACT, None),
    ("北京市气象台气象预警", ALERT_FACT, "alerts"),
], ids=["forecast", "alert"])
async def test_explicit_fields_do_not_borrow_missing_scope(repos, tmp_path, monkeypatch, title, fact, service, rows):
    body = "\n".join([title, *rows, fact])
    reply, evidence = await _check_turn(tmp_path, repos, monkeypatch, title, body, service=service)
    assert evidence == []
    missing = "气象预警" if service else "预报"
    assert fact not in reply and f"未核实到当日有效的本地{missing}" in reply


@pytest.mark.parametrize("extra_url", [f"{URL}-another", "https://www.nmc.cn/another-weather-page"],
                         ids=["same-domain", "two-domains"])
@pytest.mark.parametrize("date_first", [True, False], ids=["date-page-first", "place-page-first"])
async def test_labels_from_two_official_pages_do_not_combine(repos, tmp_path, monkeypatch, extra_url, date_first):
    title = "北京市气象台气象预警"
    date_page, place_page = VALID_DAY, f"{VALID_PLACE}\n{ALERT_FACT}"
    first, second = (date_page, place_page) if date_first else (place_page, date_page)
    reply, evidence = await _check_turn(tmp_path, repos, monkeypatch, title, first, service="alerts",
                                       extra_pages={extra_url: (title, second)}, hourly=True)
    assert evidence == []
    assert "未核实到当日有效的本地气象预警" in reply and "1–6°C" not in reply


async def test_unknown_host_cannot_verify_even_complete_fields(repos, tmp_path, monkeypatch):
    title = "北京市气象台气象预警"
    body = "\n".join([title, VALID_DAY, VALID_PLACE, ALERT_FACT])
    reply, evidence = await _check_turn(tmp_path, repos, monkeypatch, title, body,
                                       service="alerts", url="https://weather.example.org/attribution")
    assert evidence == []
    assert ALERT_FACT not in reply and "未核实到当日有效的本地气象预警" in reply


async def test_warning_title_does_not_override_labelled_applicability(repos, tmp_path, monkeypatch):
    body = "\n".join([VALID_DAY, "适用地区：上海市。", OTHER_WARNING])
    reply, evidence = await _check_turn(tmp_path, repos, monkeypatch, LOCAL_WARNING, body, service="alerts")
    assert evidence == []
    assert LOCAL_WARNING not in reply and "未核实到当日有效的本地气象预警" in reply


@pytest.mark.parametrize("service", ["alerts", "weather_alerts"])
async def test_missing_warning_has_explicit_scope_without_inventing_absence(repos, tmp_path, monkeypatch, service):
    reply, evidence = await _check_turn(tmp_path, repos, monkeypatch, "北京天气预报", LOCAL,
                                       service=service, hourly=True)
    assert [row["daily"] for row in evidence] == [LOCAL]
    assert "未核实到当日有效的本地气象预警" in reply and "没有预警" not in reply
    assert ("1–6°C" in reply) == (service == "weather_alerts")
    assert "4°C" not in reply
