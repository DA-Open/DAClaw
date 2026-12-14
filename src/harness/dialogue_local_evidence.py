"""Validate narrow public facts against the page that actually contained them."""
from datetime import date, datetime, timedelta
import re
import unicodedata
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from .dialogue_local_public import _branch, _service
from .dialogue_presentation import redact_text

LOCAL_TARGET_KIND = "dialogue_local_public_target"
LOCAL_CLARIFY_KIND = "dialogue_local_public_clarify"
LOCAL_HOURS_FACET = "verify_opening"
_TRUSTED_LIBRARIES = {"library.sh.cn", "shlibrary.org", "nlc.cn", "szlib.org.cn", "gzlib.org.cn"}
_TIME_VALUE = r"(?<!\d)(?:[01]?\d|2[0-4])[:：][0-5]\d(?!\d)"
_RANGE = re.compile(rf"({_TIME_VALUE})\s*(?:[–—−－~～至到-]{{1,2}}|to)\s*({_TIME_VALUE})", re.I)
_CUTOFF = re.compile(rf"(?:停止|截止|最后|最晚)(?:读者)?(?:入馆|进馆|入场)|(?:last admission|admission closes)", re.I)
_CLOSED = re.compile(r"闭馆(?:一天|一日|休息)|(?:全天|暂停开放|临时|不对外开放|休馆|停止开放|暂停服务|全天闭馆|closed all day)|"
                     r"闭馆\s*$|\bclosed\b(?!\s+at)", re.I)
_EXCEPTION = re.compile(r"临时|暂停|调整|维护|检修|节假日|假期|公告|通知|例外|special|temporary|holiday|maintenance", re.I)
_PUBLISHED = re.compile(r"发布时间|发布日期|更新日期|发布于|来源[：:]|Published(?: on)?|Posted(?: on)?", re.I)
_DATES = re.compile(r"(?<!\d)(20\d\d)[-./年](\d{1,2})[-./月](\d{1,2})(?:日)?(?!\d)")
_CN_DAY = re.compile(r"(?<!\d)(\d{1,2})月(\d{1,2})[日号]")
_WEEK = re.compile(r"(?:(?:星期|周)([一二三四五六日天]))(?:\s*(?:至|到|[-–—])\s*(?:星期|周)?([一二三四五六日天]))?")
_MODERN_HOURS = re.compile(r"(?<!\d)([0-2]?\d)\s*(?:点|时)(?:\s*([0-5]?\d)\s*分?)?")
_SECTIONS = re.compile(r"[东西南北中]馆|主馆|总馆|自习室|阅览室|借阅室")
_NAMED_BRANCH = re.compile(r"[\u4e00-\u9fff]{2,8}?(?:路本馆|路馆|校区|分馆)|本馆|中心馆")
_OTHER_AREAS = (
    ("printing", re.compile(r"文印|打印服务|复印服务|装订")),
    ("lending", re.compile(r"借阅(?:须知|需知|区|室|服务)|借阅(?:须|需)知|外借服务|自助索书|借阅亭")),
    ("reading", re.compile(r"阅览区|阅览室|阅览服务|研修室")),
    ("special", re.compile(r"文献调阅|复制时间|咨询点|服务点|开放申请|申请时间|申请和调阅|少儿区|领证|办证|研究室")),
)
_FULL_PLACE = re.compile(r"全馆|整馆|馆区开[放馆]|开馆须知|日常开放时间|入馆时间|馆舍开放|馆区开放|开放大厅")
_SERVICE_HEADING = re.compile(r"须知|需知|服务项目|服务时间|开放时间|开放安排|开馆|入馆|闭馆|借阅区|阅览区|文印|自习室|借阅室|[（(][^）)]{1,18}[）)]")
_WEATHER_HOUR = re.compile(r"(?<!\d)([01]?\d|2[0-3])(?::00|时)\s+(-?\d+(?:\.\d+)?)°C/(\d{1,3})%/(\d+(?:\.\d+)?)")
_GENERIC_SITE = re.compile(r"博彩|彩票|论坛|aggregator|directory|tripadvisor|baike", re.I)


def _authority(url, title, kind):
    host = (urlsplit(url).hostname or "").lower()
    if kind == "library":
        return not _GENERIC_SITE.search(title) and (
            any(host == item or host.endswith("." + item) for item in _TRUSTED_LIBRARIES)
            or host.endswith((".gov.cn", ".gov", ".edu.cn", ".edu", ".ac.uk", ".gov.uk"))
        )
    return host in {"www.weather.com.cn", "weather.cma.cn", "www.cma.gov.cn", "www.nmc.cn"} or host.endswith(
        (".gov.cn", ".gov", ".gov.uk"))


def is_local_authority(url, title, kind):
    return _authority(url, title, kind)


def _fold(value):
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", value)).casefold()


def _dates(line, year):
    values = []
    for raw in _DATES.finditer(line):
        try:
            values.append(date(*map(int, raw.groups())))
        except ValueError:
            continue
    if not values:
        for raw in _CN_DAY.finditer(line):
            try:
                values.append(date(year, *map(int, raw.groups())))
            except ValueError:
                continue
    return values


def _when(line, day):
    if _PUBLISHED.search(line):
        return None, False
    dates = _dates(line, day.year)
    if dates:
        ranged = len(dates) == 2 and re.search(r"至|到|[～~–—]", line)
        if ranged:
            return dates[0] <= day <= dates[1], True
        if len(dates) == 1 and re.search(r"(?:日起|开始执行|起执行|生效)", line):
            return day >= dates[0], False
        return day in dates, True
    if week := _WEEK.search(line):
        letter = {"一": 0, "二": 1, "三": 2, "四": 3, "五": 4, "六": 5, "日": 6, "天": 6}
        a = letter[week[1]]
        b = letter[week[2]] if week[2] else a
        return any((a + i) % 7 == day.weekday() for i in range((b - a) % 7 + 1)), False
    if re.search(r"(?<!非)工作日|周一到周五|\bweekdays?\b", line, re.I):
        return day.weekday() < 5, False
    if re.search(r"周末|\bweekends?\b", line, re.I):
        return day.weekday() >= 5, False
    if re.search(r"法定节假日|节假日另行|holiday hours", line, re.I):
        return False, False
    return None, False


def _window(line):
    def convert(match):
        hour, minute = (int(value or 0) for value in match.groups())
        if hour <= 24 and not (hour == 24 and minute):
            return f"{hour:02d}:{minute:02d}"
        return match[0]

    text = _MODERN_HOURS.sub(convert, line)
    ranges = [tuple(_time_value(v) for v in match.groups()) for match in _RANGE.finditer(text)]
    ranges = [pair for pair in ranges if all(pair) and pair[0] < pair[1]]
    cutoff = None
    if marker := _CUTOFF.search(text):
        choices = list(re.finditer(_TIME_VALUE, text))
        nearest = min(choices, key=lambda match: min(abs(match.start() - marker.end()),
                                                    abs(marker.start() - match.end())), default=None)
        if nearest:
            cutoff = _time_value(nearest[0])
    return ranges, cutoff


def _time_value(value):
    hour, minute = map(int, value.replace("：", ":").split(":"))
    return f"{hour:02d}:{minute:02d}" if hour < 24 or minute == 0 else None


def _segments(line):
    # A calendar clause may have two ends ("周二至周日") or one or
    # more intervals. Only a second complete weekday clause starts a new row.
    cuts = sorted({match.start() for finder in (_SECTIONS, _WEEK)
                   for match in list(finder.finditer(line))[1:] if match.start()})
    if not cuts:
        return [line]
    return [line[a:b] for a, b in zip([0, *cuts], [*cuts, len(line)], strict=True)]


def _document_branch(line):
    if branch := _branch(line):
        return _fold(branch)
    if branch := _NAMED_BRANCH.search(line):
        return _fold(branch[0])
    return ""


def _page_service(line, active="opening"):
    if _FULL_PLACE.search(line):
        return "opening"
    if re.search(r"自习(?:室|区)|study room", line, re.I):
        return "study"
    return next((name for name, pattern in _OTHER_AREAS if pattern.search(line)), active)


def _library_page(target, url, title, text):
    name, wanted_branch = _fold(target["venue"]), _fold(target.get("branch", ""))
    # A branch label alone does not establish the institution. A title naming
    # a different institution must not lend its hours to the requested venue.
    normalized = _fold(title + "\n" + text[:160000])
    host = (urlsplit(url).hostname or "").lower()
    trusted_host = any(host == item or host.endswith("." + item) for item in _TRUSTED_LIBRARIES)
    if (name not in normalized or not _authority(url, title, "library")
            or (not trusted_host and (name not in _fold(title) or re.search(r"赴|调研|参观|访问|visit", title, re.I)))):
        return []
    day = date.fromisoformat(target["day"])
    header_branch = _document_branch(title)
    active_branch, active_service = header_branch, _page_service(title)
    active_when, dated, remaining = _when(title, day)[0], _when(title, day)[1], 0
    title_exception = bool(_EXCEPTION.search(title))
    records = []
    for raw in text[:160000].splitlines():
        for line in _segments(raw.strip()) if raw.strip() else ():
            original = line
            if len(line) > 180:
                continue
            branch = _document_branch(line)
            labelled = bool(_SERVICE_HEADING.search(line))
            # Long prose and footer navigation that merely mention "本馆" or
            # "东馆" do not open a new branch section.
            if branch and (labelled or _fold(line) == branch or _RANGE.search(line)
                           or "查看地图" in line or (name in _fold(line) and _fold(line).endswith(branch))):
                if branch != active_branch:
                    active_branch, active_service = branch, "opening"
                    active_when, dated, remaining = _when(title, day)[0], _when(title, day)[1], 0
            detected_service = _page_service(line, active_service) if labelled else active_service
            applicable, explicit = _when(line, day)
            hours, cutoff = _window(line)
            closed = bool(_CLOSED.search(line)) and not re.search(_TIME_VALUE, line)
            if remaining <= 0:
                active_when, dated = _when(title, day)
            if applicable is not None and not (hours or cutoff or closed):
                active_when, dated, remaining = applicable, explicit, 5
            effective = active_when if applicable is None else applicable
            row_dated = dated if applicable is None else explicit
            active_service = detected_service
            remaining -= 1
            if effective is False or _PUBLISHED.search(line):
                continue
            if wanted_branch and active_branch != wanted_branch:
                continue
            if re.match(r"地铁[：:]|公交[：:]|公共交通[：:]", line):
                records.append({"url": url, "title": title, "day": target["day"], "access": redact_text(line[:150])})
                continue
            if target["service"] == "catalogue":
                continue
            if not wanted_branch and active_branch:
                # Do not silently substitute one named branch for the venue.
                continue
            if detected_service != target["service"] and not (closed and detected_service == "opening"):
                continue
            if re.search(r"文献调阅申请|自助索书|法定节假日|国家法定假日|文印", original) and target["service"] == "opening":
                continue
            if not hours and not cutoff and not closed:
                continue
            # Stray sidebar times are not opening schedules. Demand a heading,
            # a weekday/date row, or a recognizably labelled hours table.
            if not (re.search(r"开馆|开放|开门|闭馆|营业|入馆|休息|开放时间|hours|closed|admission", line + " " + title, re.I)
                    or applicable is not None):
                continue
            if closed and _EXCEPTION.search(line + " " + title) and not row_dated and applicable is None:
                continue
            records.append({"url": url, "title": title, "branch": target.get("branch"),
                            "day": target["day"], "service": target["service"], "hours": hours,
                            "last_entry": cutoff, "closed": closed,
                            "exception": row_dated and (title_exception or bool(_EXCEPTION.search(line)) or closed),
                            "excerpt": redact_text(line[:360])})
            if len(records) >= 12:
                return records
    return records


def _weather_page(target, url, title, text):
    if not _authority(url, title, "weather"):
        return []
    day = date.fromisoformat(target["day"])
    title_and_text = title + "\n" + text[:100000]
    if _fold(target["city"]) not in _fold(title_and_text) or day not in _dates(title_and_text, day.year):
        return []
    warning = re.search(r".{0,40}(?:气象|暴雨|雷电|大风|高温|寒潮|台风)(?:蓝色|黄色|橙色|红色)?预警.{0,80}", title_and_text)
    records = []
    for line in text[:100000].splitlines():
        # A date on a related-news link cannot make an undated forecast current.
        if day not in _dates(line, day.year) or not re.search(r"天气|预报|气温|降雨", line):
            continue
        if _PUBLISHED.search(line) or len(line) > 550:
            continue
        records.append({"url": url, "title": title, "day": target["day"], "daily": redact_text(line[:360])})
        if len(records) >= 2:
            break
    if warning and day in _dates(warning[0], day.year):
        records.append({"url": url, "title": title, "day": target["day"], "warning": redact_text(warning[0][:150])})
    return records


def page_facts(target, url, title, text):
    if target["kind"] == "library":
        return _library_page(target, url, title, text)
    return _weather_page(target, url, title, text)


def _mark(label, url):
    return f"[{label}]({url.replace('(', '%28').replace(')', '%29')})"


def library_conclusion(target, facts):
    date_label = target["day"]
    label = " ".join(part for part in (target["venue"], target.get("branch")) if part)
    name = {"study": "自习室", "reading": "阅览室", "lending": "借阅室", "catalogue": "馆藏及可借状态"}.get(
        target["service"], "开放时间")
    key = f"{label} · {date_label}（{target['timezone']}）"
    access = next((fact for fact in facts if fact.get("access")), None)
    extra = f"\n{access['access']} {_mark('该分馆交通指南', access['url'])}" if access else ""
    if target["service"] == "catalogue":
        return "missing", f"未核实{label}的实时馆藏和可借状态。可在该馆官方目录核对书目、分馆与当前复本状态。{extra}"
    relevant = [fact for fact in facts if fact["day"] == date_label and fact.get("service") == target["service"]]
    chosen = [fact for fact in relevant if fact["exception"]] or relevant
    closed = [fact for fact in chosen if fact["closed"]]
    opened = [fact for fact in chosen if fact["hours"]]
    if not chosen or (not closed and not opened):
        partial = [fact for fact in chosen if fact["last_entry"]]
        if partial and len({fact["last_entry"] for fact in partial}) == 1:
            first = partial[0]
            return "missing", f"{key}。已核实{first['last_entry']}停止入馆，{name}整段起止仍未核实。{_mark('入馆公告', first['url'])}"
        return "missing", f"{key}。尚未找到能核对同一分馆、服务及日期的{name}。可查看该馆当日公告或联系服务台。{extra}"
    by_url = {}
    for fact in opened:
        by_url.setdefault(fact["url"], set()).update(tuple(pair) for pair in fact["hours"])
    cutoffs = {fact["last_entry"] for fact in chosen if fact["last_entry"]}
    if ((closed and opened) or len({frozenset(group) for group in by_url.values()}) > 1 or len(cutoffs) > 1):
        urls = list(dict.fromkeys(fact["url"] for fact in chosen))
        return "conflict", f"{key}。已读公告或常设表互有冲突，{name}仍未核实。 " + " ".join(
            _mark(f"来源 {n}", url) for n, url in enumerate(urls[:3], 1))
    if closed:
        first = closed[0]
        excerpt = first["excerpt"].strip().replace("\n", " ")
        reason = f"。公告写明「{excerpt}」" if excerpt else ""
        return "confirmed", f"{key}：闭馆{reason}。{_mark('闭馆依据', first['url'])}"
    rows = sorted(next(iter(by_url.values())))
    first = opened[0]
    table = "当日公告" if first["exception"] else "常设开放表"
    answer = f"{key}：{name}为 " + "、".join(f"{a}–{b}" for a, b in rows) + f"。{_mark(table, first['url'])}"
    if cutoffs:
        cutoff, = cutoffs
        ref = next(fact["url"] for fact in chosen if fact["last_entry"] == cutoff)
        answer += f" {cutoff} 停止入馆。{_mark('入馆截止依据', ref)}"
    return "confirmed", answer


def weather_conclusion(target, search_hits, page_evidence, now, *, preference_activities=()):
    day = date.fromisoformat(target["day"])
    city = target["city"]
    label = f"按你设置的{city}" if target["place_source"] == "default" else city
    key = f"{label} · {day} 当地（{target['timezone']}）"
    dated = [hit for hit in search_hits if hit.get("date_kind") == "forecast_day" and hit.get("date") == day.isoformat()]
    current = now.astimezone(ZoneInfo(target["timezone"]))
    for hit in dated:
        if (urlsplit(hit["url"]).hostname != "api.open-meteo.com" or _fold(city) not in _fold(hit["title"])):
            continue
        try:
            observed = datetime.fromisoformat(hit["observed_at"])
            if observed.tzinfo is None or not -timedelta(minutes=5) <= now - observed <= timedelta(hours=6):
                continue
        except (KeyError, ValueError):
            continue
        snippet = hit["snippet"]
        daily = next((line for line in snippet.splitlines() if re.search(r"°C|℃", line) and "当地小时" not in line), "")
        if not daily:
            continue
        main = f"{key}：{daily} {_mark('Open-Meteo 逐小时预报', hit['url'])}"
        hours = [(int(hour), float(temp), int(rain), float(wind)) for hour, temp, rain, wind in _WEATHER_HOUR.findall(snippet)
                 if 0 <= int(rain) <= 100 and -100 <= float(temp) <= 70 and 0 <= float(wind) <= 500]
        warnings = [row for row in page_evidence if row.get("warning")]
        if warnings:
            warning = warnings[0]
            main += f"\n预警：{warning['warning']} {_mark('气象预警', warning['url'])}"
        if not target["facts_only"]:
            advice = _weather_advice(target, hours, snippet, bool(warnings), current, day, preference_activities)
            if advice:
                main += "\n" + advice
        return "confirmed", main
    daily = [row for row in page_evidence if row.get("daily")]
    if daily:
        one = daily[0]
        suggestion = ""
        if not target["facts_only"] and re.search(r"雨|降水", one["daily"]):
            suggestion = "若要出门，可备雨具，具体活动时段以当地更新为准。"
        return "partial", f"{key}：{one['daily']} {_mark('当地预报', one['url'])}。没有核实到逐小时条件。{suggestion}"
    return "missing", f"{key}：未核实到当日有效的本地预报，暂时无法确认降雨、气温或合适的活动时段。"


def _weather_advice(target, hours, snippet, warned, now, day, preferences):
    excluded = set(target.get("excluded_activities", ()))
    activity = target.get("activity")
    if activity in excluded:
        activity = None
    if warned or "雷暴" in snippet:
        return "有气象风险，优先考虑室内活动，并以当地预警为准。"
    intervals = {"morning": (6, 12), "afternoon": (12, 18), "evening": (16, 22)}
    start, end = intervals.get(target.get("time_window"), (7, 20))
    upcoming = [point for point in hours if start <= point[0] < end and (
        day > now.date() or (day == now.date() and (point[0], 0) >= (now.hour, now.minute)))]
    if activity == "car_wash" or (activity in (None, "options") and "wash" in preferences and "car_wash" not in excluded):
        if any(rain >= 50 for _, _, rain, _ in hours):
            return "仍可能下雨，可以先缓一缓洗车。"
        return "尚未核实未来 24 小时的连续降雨情况，先别根据今天这一段预报决定洗车。"
    for first, second in zip(upcoming, upcoming[1:]):
        if second[0] == first[0] + 1 and all(10 <= t <= 30 and r < 30 and w < 25 for _, t, r, w in (first, second)):
            sports = {"ball": "打球", "walk": "散步", "run": "跑步", "cycle": "骑行", "hike": "短程徒步"}
            sport = sports.get(activity) or ("打球" if "ball" in preferences and "ball" not in excluded
                                              else "轻量户外活动" if "walk" in excluded else "散步")
            return f"{first[0]:02d}:00–{second[0]+1:02d}:00 两个小时点降雨概率均低于 30%、风速低于 25 km/h，可考虑{sport}；下雨就改为室内。"
    if not hours:
        return "只有日级条件，暂时无法给具体小时，室内活动更容易安排。"
    if upcoming and max(item[1] for item in upcoming) < 10:
        return "活动时段气温偏低，可以优先安排室内，出门注意保暖。"
    if upcoming and min(item[1] for item in upcoming) > 30:
        return "活动时段气温偏高，可以优先安排室内或避开最热时段。"
    return "没有核实到连续两小时同时满足低降雨、低风速和温和气温的条件，可以安排室内活动。"
