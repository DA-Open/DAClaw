"""Bounded place and date resolution for public library and weather questions."""
from dataclasses import asdict, dataclass, replace
from datetime import date, timedelta
import re
from zoneinfo import ZoneInfo

from .contracts import NotFound, TaskStatus

_CITY_ZONES = {
    **dict.fromkeys("北京 上海 广州 深圳 杭州 南京 成都 重庆 武汉 西安 苏州 天津 长沙 郑州 济南 青岛 合肥 宁波 福州 厦门 沈阳 大连 昆明 南宁 哈尔滨 长春 南昌 石家庄 太原 兰州 乌鲁木齐 拉萨 贵阳 海口 三亚 珠海 佛山 无锡 香港 澳门".split(),
                    "Asia/Shanghai"),
    "东京": "Asia/Tokyo", "首尔": "Asia/Seoul", "新加坡": "Asia/Singapore", "台北": "Asia/Taipei",
    "伦敦": "Europe/London", "巴黎": "Europe/Paris", "柏林": "Europe/Berlin",
    "纽约": "America/New_York", "波士顿": "America/New_York", "旧金山": "America/Los_Angeles",
    "洛杉矶": "America/Los_Angeles", "西雅图": "America/Los_Angeles", "温哥华": "America/Vancouver",
    "悉尼": "Australia/Sydney", "墨尔本": "Australia/Melbourne", "奥克兰": "Pacific/Auckland",
}
_EN_CITY = dict(zip(
    ("beijing", "shanghai", "hangzhou", "shenzhen", "london", "paris", "berlin", "new york", "san francisco",
     "los angeles", "tokyo", "seoul", "singapore", "sydney", "melbourne", "hong kong", "boston", "seattle"),
    ("北京", "上海", "杭州", "深圳", "伦敦", "巴黎", "柏林", "纽约", "旧金山", "洛杉矶", "东京", "首尔",
     "新加坡", "悉尼", "墨尔本", "香港", "波士顿", "西雅图"), strict=True))
_CITY = re.compile("|".join(sorted(_CITY_ZONES, key=len, reverse=True)) + r"|\b(?:" + "|".join(_EN_CITY) + r")\b", re.I)
_LIBRARY = re.compile(r"图书馆|图书室|\blibrar(?:y|ies)\b", re.I)
_HOURS = re.compile(r"几点|什么时候|开门|关门|开放|营业|闭馆|开馆|能去|入馆|借书|自习室|阅览室|"
                    r"\b(?:hours|open|clos(?:e|ed|ing)|admission)\b", re.I)
_BOOKS = re.compile(r"借(?:的)?书|可借|借得到|馆藏|选书|推荐.{0,8}(?:一本|书)|\b(?:book recommendation|borrow|in stock)\b", re.I)
_WEATHER = re.compile(r"天气|气象|下雨|会下雪|降雨|预报|气温|风力|[\u4e00-\u9fff]{1,4}会冷吗|"
                      r"\b(?:weather|forecast|rain|snow|temperature)\b", re.I)
_ACTIVITY = re.compile(r"室外|出门|出行|打球|篮球|跑步|骑行|散步|爬山|徒步|洗车|做什么|室内|"
                       r"\b(?:basketball|run(?:ning)?|outdoors|wash (?:the|my) car|what to do)\b", re.I)
_TIME = re.compile(r"今天|今日|明天|明日|后天|昨天|今早|今晚|上午|下午|傍晚|周[一二三四五六日天]|"
                   r"\b(?:today|tomorrow|tonight|morning|afternoon|evening|(?:mon|tues|wednes|thurs|fri|satur|sun)day)\b", re.I)
_FOLLOW = re.compile(r"^(?:(?:那|那么|今天|明天|后天|现在|请问|再)[，,\s]*)?(?:明天呢|后天呢|今晚呢|下午呢|能去吗|能去么|能开吗|开吗|几点(?:开|关|开放|闭馆|到几点)?|"
                     r"什么时候|适合(?:做什么|出门吗|打球吗)|出行呢|书呢|可借吗|只(?:要|告诉我)几点(?:到几点)?|"
                     r"再?(?:查|看)一下|(?:what about |and )?(?:tomorrow|today|the afternoon|the opening hours))$", re.I)
_CITY_ONLY = re.compile(r"^(?:我(?:现在)?在|换成|按|查|是|用)?\s*(?P<city>[\u4e00-\u9fff]{2,5}|[a-z ]{3,20})(?:市)?\s*(?:呢|吧)?$", re.I)
_BRANCH = re.compile(r"[东西南北中]馆|总馆|主馆|本馆|[一二三四]分馆|[\u4e00-\u9fff]{2,7}(?:校区|分馆)|\b(?:east|west|north|south|main) branch\b", re.I)
_EXPLICIT_DATE = re.compile(r"(?<!\d)(?:(20\d{2})[-./年])?(\d{1,2})[-./月](\d{1,2})(?:日|号)?(?!\d)")
_FACTS_ONLY = re.compile(r"(?:只(?:要|告诉我|回答|报|说|查|关心|给)|仅(?:需|要|报|回答)|不用推荐|不(?:要|用)建议|别(?:给)?推荐|"
                         r"\b(?:just tell me|facts only|no recommendations?)\b)", re.I)
_NO_MEMORY = re.compile(r"(?:不(?:要|用|使用|必|调用|读取|参考)|别(?:用|读|参考)?|禁止(?:使用)?)\s*(?:我的|个人|历史|长期)?(?:记忆|偏好)|"
                        r"\b(?:no memory|without (?:using )?memory|(?:do not|don't) (?:use|read) memory)\b", re.I)
_GENERIC = {"图书馆", "学校图书馆", "本馆", "学校", "校图书馆", "附近图书馆", "library", "the library"}
_PUBLIC_SHORT = 160
_MISSING_VENUE = "你想查哪家图书馆？请告诉我馆名或分馆。"
_MISSING_CITY = "你想查哪个城市或区的天气？"
_CITY_SLOT = re.compile(r"(?:我(?:现在)?在|按|换成|改查|到)\s*([\u4e00-\u9fff]{2,8}?)(?:市)?(?=\s*[，。,.！？?]|今天|明天|天气|$)")
_CITY_WEATHER = re.compile(r"^(?:查一下|看一下|请问|给我|我想看|问下)?\s*([\u4e00-\u9fff]{2,8}?)(?:市)?(?:的)?(?:天气|气温|下雨)")
_NON_CITY = re.compile(r"天气|气象|当地|本地|现在|现在的|这里|那里|所在|坐标|地址|住址|小区|路口|街道|未来|预报|活动|今日|今天|明天|下午|上午|晚上|我|图书馆|学校")
_FOREIGN = re.compile(r"英国|美国|加拿大|澳洲|澳大利亚|日本|韩国|纽约州|加州|安大略|\bOntario\b", re.I)


@dataclass(frozen=True)
class LocalPublicTarget:
    kind: str
    city: str | None = None
    place_source: str | None = None
    timezone: str | None = None
    day: str | None = None
    venue: str | None = None
    branch: str | None = None
    service: str = "opening"
    activity: str | None = None
    time_window: str | None = None
    excluded_activities: tuple[str, ...] = ()
    facts_only: bool = False
    question: str | None = None

    def payload(self):
        return {key: value for key, value in asdict(self).items() if value is not None}


def no_memory(text):
    return bool(_NO_MEMORY.search(text))


def _city_name(value, *, mainland=False):
    normalized = value.strip().casefold().removesuffix("市")
    if normalized in _EN_CITY or normalized in _CITY_ZONES:
        return _EN_CITY.get(normalized, normalized)
    if mainland and re.fullmatch(r"[\u4e00-\u9fff]{2,8}", normalized) and not _NON_CITY.search(normalized):
        return normalized
    return None


def _cities(text):
    return list(dict.fromkeys(_city_name(match[0]) for match in _CITY.finditer(text)))


def _where(text, *, weather=False):
    # An explicit destination in the request overrides an origin mentioned before it.
    destinations = re.split(r"(?:[，,；;]|\b(?:but|instead)\b)", text, flags=re.I)
    if len(destinations) > 1 and re.search(r"(?:天气|下雨|适合|图书馆|\bweather\b)", destinations[-1], re.I):
        latter = _cities(destinations[-1])
        if latter:
            return latter
    known = _cities(text)
    if known or not weather or _FOREIGN.search(text):
        return known
    weather_phrase = re.sub(r"今天|今日|明天|明日|后天|昨天|今早|今晚|上午|下午|傍晚", "", _clean(text))
    slot = _CITY_SLOT.search(text) or _CITY_WEATHER.search(weather_phrase)
    if slot and (city := _city_name(slot[1], mainland=True)):
        return [city]
    return []


def _branch(text):
    return next((match[0] for match in _BRANCH.finditer(text) if match[0] != "本馆"), None)


def _venue(text):
    # Extract only a bounded institution name, not the user's question or address.
    cleaned = re.sub(r"请问|麻烦|帮我|我想查|我指的是|我说的是|我指|我说|是指|查一下|查查|告诉我|今天|今日|明天|明日|昨天|要去|想去|我要去|去看看", " ", text)
    matches = re.findall(r"[\u4e00-\u9fff]{0,21}(?:图书馆|图书室)|\b(?:[A-Z][a-z]+ ){1,6}Library\b", cleaned)
    if not matches:
        return None
    candidate = matches[-1].strip("的 ")
    candidate = re.sub(r"^(?:附近|学校的|那家|这家|那个|这个|本校|我校|那个城市的)", "", candidate)
    return candidate if candidate.casefold() not in _GENERIC else None


def _service(text, default="opening"):
    for name, pattern in (("study", r"自习(?:室)?|study room"), ("reading", r"阅览(?:室)?|reading room"),
                          ("lending", r"借阅(?:室|窗口)?|lending (?:desk|room)")):
        if re.search(pattern, text, re.I):
            return name
    return default


def _activity(text):
    if re.search(r"洗车|wash (?:the|my) car", text, re.I):
        return "car_wash"
    for key, pattern in (("ball", r"打球|篮球|basketball"), ("walk", r"散步|步行|\bwalk(?:ing)?\b"),
                         ("run", r"跑步|running"), ("cycle", r"骑行|骑车|cycling"), ("hike", r"爬山|徒步|hiking")):
        if re.search(pattern, text, re.I):
            return key
    return "options" if _ACTIVITY.search(text) else None


def _period(text):
    for period, pattern in (("morning", r"上午|今早|\bmorning\b"), ("afternoon", r"下午|\bafternoon\b"),
                            ("evening", r"傍晚|晚上|今晚|\bevening\b")):
        if re.search(pattern, text, re.I):
            return period
    return None


def _day(text, now, timezone):
    here = now.astimezone(ZoneInfo(timezone)).date()
    explicit = _EXPLICIT_DATE.search(text)
    if explicit:
        year, month, day = explicit.groups()
        try:
            return date(int(year or here.year), int(month), int(day)).isoformat()
        except ValueError:
            return None
    if re.search(r"后天", text):
        return (here + timedelta(days=2)).isoformat()
    if re.search(r"明[天日]|\btomorrow\b", text, re.I):
        return (here + timedelta(days=1)).isoformat()
    if re.search(r"昨天|\byesterday\b", text, re.I):
        return (here - timedelta(days=1)).isoformat()
    week = re.search(r"周([一二三四五六日天])|\b(monday|tuesday|wednesday|thursday|friday|saturday|sunday)\b", text, re.I)
    if week:
        weekday = "一二三四五六日天".index(week[1]) if week[1] else (
            "monday tuesday wednesday thursday friday saturday sunday".split().index(week[2].lower()))
        offset = (weekday % 7 - here.weekday()) % 7 if weekday != 7 else (6 - here.weekday()) % 7
        if "下周" in text:
            offset = 7 - here.weekday() + min(weekday, 6)
        return (here + timedelta(days=offset)).isoformat()
    return here.isoformat()


def _kind(text):
    if _LIBRARY.search(text) and (_HOURS.search(text) or _BOOKS.search(text)):
        return "library"
    if (_WEATHER.search(text) and not re.search(r"原理|定义|怎么形成|术语|\bdefinition\b", text, re.I)) or (
            _ACTIVITY.search(text) and _TIME.search(text)
            and not re.search(r"不打球|不跑步|不洗车|别推荐|博物馆|展览|景点|门票|museum|tickets?", text, re.I)):
        return "weather"
    if re.search(r"(?:本馆|该馆|这家|这里).{0,18}(?:可借|馆藏|借到)", text):
        return "library"
    return None


def _clean(text):
    return text.strip(" ，,。？！?!：:")


async def _prior_turns(dialogue, actor, conversation, entry, now, rows):
    if dialogue is None:
        return []
    body = entry["body"]
    if body.get("reply_to"):
        row = await dialogue.parent(actor, conversation, body["reply_to"])
        rows = [row] if row else []
    elif rows is None:
        _, rows = await dialogue.store.page(actor, conversation["id"], before=entry["position"], limit=6)
    prior = []
    for row in rows[:6]:
        if row["kind"] != "turn":
            continue
        text = row["body"]["text"]
        if any(row["body"].get(k) for k in ("sources", "attachments", "workspace_evidence_id", "workspace_snapshot_id")):
            break
        try:
            task = await dialogue.tasks.get(actor.scope_id, row["task_id"])
            if task.actor_id != actor.actor_id or task.status is not TaskStatus.SUCCEEDED:
                break
            if now - task.created_at > timedelta(hours=24):
                break
            await dialogue.check_task(actor, task)
        except NotFound:
            break
        from .dialogue_web import permits_public_body
        if not permits_public_body(row["body"]):
            break
        prior.append((text, task.created_at))
    return prior


async def resolve_local_public(dialogue, actor, conversation, entry, now, rows=None, *, allow_default=True):
    text = entry["body"]["text"]
    if len(text) > _PUBLIC_SHORT or "\n" in text:
        return None
    kind = _kind(text)
    focus = _clean(text)
    picked_venue, picked_branch = _venue(focus), _branch(focus)
    cities = _where(focus, weather=kind == "weather")
    city_reply = _CITY_ONLY.fullmatch(focus)
    if not cities and city_reply and not _FOLLOW.fullmatch(focus):
        name = city_reply["city"]
        if len(name) <= 4 and not re.search(r"再|去|看|做|找|只|什么|推荐|哪里|好吗|怎么样", name):
            candidate = _city_name(name, mainland=True)
            if candidate:
                cities = [candidate]
    follow = bool(_FOLLOW.fullmatch(focus) or (_FACTS_ONLY.search(focus) and _HOURS.search(focus)) or picked_branch
                  or picked_venue or (cities and _CITY_ONLY.fullmatch(focus)))
    previous = []
    exceptions = []
    if follow or kind:
        for prior, created in await _prior_turns(dialogue, actor, conversation, entry, now, rows):
            if re.fullmatch(r"(?:今天|今日)(?:不想|不|别推荐|不要推荐)(?:打球|跑步|散步|骑行|洗车|爬山|徒步)[。！!]?", prior):
                exceptions.append((created, _activity(prior)))
            else:
                previous.append(prior)
    base, anchor = "", None
    for older in previous:
        older_kind = _kind(older)
        if older_kind is None and _venue(older) and (_HOURS.search(focus) or picked_branch):
            older_kind = "library"
        if older_kind and (kind is None or older_kind == kind):
            base, anchor = older, older_kind
            break
        if len(older) > 100 or not (_FOLLOW.fullmatch(_clean(older)) or _branch(older) or _venue(older)
                                   or (_cities(older) and _CITY_ONLY.fullmatch(_clean(older)))):
            break
    if not kind and follow:
        kind = anchor
        if (not kind and (picked_branch or picked_venue) and _HOURS.search(focus)
                and not re.search(r"博物馆|美术馆|展馆|museum", focus, re.I)):
            kind = "library"
    if not kind:
        return None

    # Look for the latest explicit correction, bounded to the same active topic.
    if base:
        related = previous[:previous.index(base) + 1]
        for older in previous[len(related):]:
            if _kind(older) != kind and not (_CITY_ONLY.fullmatch(_clean(older)) or _FOLLOW.fullmatch(_clean(older))):
                break
            related.append(older)
    else:
        related = [older for older in previous[:1] if _CITY_ONLY.fullmatch(_clean(older))]
    target = LocalPublicTarget(kind, facts_only=bool(_FACTS_ONLY.search(text)))
    city = cities[0] if len(cities) == 1 else None
    signed_source = "explicit" if city else None
    if len(cities) > 1 or re.search(r"加拿大.{0,6}伦敦|London.{0,12}Ontario", text, re.I):
        return replace(target, question="这次要查哪个城市？请指定国家或地区和城市。")
    if city is None:
        for older in related:
            prior_cities = _where(older, weather=kind == "weather")
            if len(prior_cities) == 1:
                city, signed_source = prior_cities[0], "conversation"
                break
    if kind == "weather" and city is None and allow_default and not no_memory(text) and dialogue is not None:
        # This accessor only returns a user-confirmed, publicly usable city.
        from .personal.recommendations import default_city
        city = _city_name(await default_city(dialogue, actor) or "", mainland=True)
        if city:
            signed_source = "default"
    if kind == "weather" and not city:
        return replace(target, question=_MISSING_CITY)
    venue = picked_venue or next((v for row in related if (v := _venue(row))), None)
    branch = picked_branch
    if not branch and not picked_venue:
        branch = next((b for row in related if (b := _branch(row))), None)
    if kind == "library" and not venue:
        return replace(target, question=_MISSING_VENUE)
    if kind == "library" and not branch and re.search(
            r"大学|学院|学校|上海图书馆|首都图书馆|国家图书馆|university|college", venue, re.I):
        return replace(target, question=f"要查{venue}的哪个校区或分馆？")
    if kind == "library" and not city:
        return replace(target, question=f"{venue}在哪个城市？")
    timezone = _CITY_ZONES.get(city, "Asia/Shanghai")
    timing = text if _TIME.search(text) or _EXPLICIT_DATE.search(text) else next(
        (row for row in related if _TIME.search(row) or _EXPLICIT_DATE.search(row)), text)
    day = _day(timing, now, timezone)
    if not day:
        return replace(target, question="要查哪一天？请给一个有效日期。")
    service = _service(text, _service(base))
    if kind == "library" and _BOOKS.search(text) and not _HOURS.search(text):
        service = "catalogue"
    activity = _activity(text)
    excluded = set()
    if kind == "weather":
        # Only carry an explicit exception across turns on the same local day.
        # Its text and the user's preferences never enter the search query.
        excluded = {name for created, name in exceptions if created.astimezone(ZoneInfo(timezone)).date().isoformat() == day}
        if re.search(r"不(?:想|要|用)?(?:打球|跑步|散步|骑行|洗车|爬山|徒步)", text):
            excluded.add(activity)
            activity = None
        elif activity not in (None, "options"):
            excluded.discard(activity)
    return replace(target, city=city, place_source=signed_source, timezone=timezone, day=day, venue=venue, branch=branch,
                   service=service, activity=None if target.facts_only else activity or _activity(base),
                   excluded_activities=tuple(sorted(excluded - {None})), time_window=_period(text) or _period(base))


def local_queries(target):
    if target.kind == "weather":
        stem = f"{target.day} {target.city}"
        return (f"{stem} 天气 气象台 逐小时预报", f"{stem} 官方 气象预警 温度 天气")
    stem = " ".join(dict.fromkeys(part for part in (target.city, target.venue, target.branch) if part))
    if target.service == "catalogue":
        return (f"{stem} 官网 馆藏目录", f"{stem} 官方 书目 可借状态")
    room = {"study": "自习室", "reading": "阅览室", "lending": "借阅室"}.get(target.service, "")
    return (f"{stem} {room} 官网 常设 开放时间".replace("  ", " "),
            f"{target.day} {stem} {room} 官方 临时闭馆 开馆公告".replace("  ", " "))
