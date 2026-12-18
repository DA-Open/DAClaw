"""Public city forecasts used by chat and daily briefings. No device coordinates."""
import asyncio
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
import json
import math
import re
from urllib.parse import urlencode
from zoneinfo import ZoneInfo
import zlib

import httpx

from .web_page import fetch_public_bytes as _fetch
from .recommendations import activity_choices, valid_city

_HOURLY = "temperature_2m,precipitation_probability,wind_speed_10m,weather_code"
_FORECAST = "https://api.open-meteo.com/v1/forecast?"
_GEO = "https://geocoding-api.open-meteo.com/v1/search?"
_ERRORS = (OSError, AttributeError, ValueError, TypeError, KeyError, IndexError, OverflowError, httpx.HTTPError, zlib.error)


@dataclass(frozen=True)
class Hour:
    time: datetime
    temperature: float
    rain: int
    wind: float
    code: int

    @property
    def mild(self):
        return self.rain < 30 and self.wind < 25 and 10 <= self.temperature <= 29 and self.code in range(4)


@dataclass(frozen=True)
class Forecast:
    city: str
    day: date
    hours: tuple[Hour, ...]
    url: str

    def summary(self, now, *, activities=False, preferences=()):
        today = [h for h in self.hours if h.time.date() == self.day]
        temps = [h.temperature for h in today]
        parts = [f"{self.city} {self.day} 当地预报（Open-Meteo）",
                 f"{min(temps):.0f} 至 {max(temps):.0f}°C，逐小时降水概率最高 {max(h.rain for h in today)}%。"]
        for name, start, end in (("上午", 6, 12), ("下午", 12, 18), ("晚间", 18, 24)):
            block = [h for h in today if start <= h.time.hour < end]
            if block:
                parts.append(f"{name}降水概率最高 {max(h.rain for h in block)}%，风速最高 {max(h.wind for h in block):.0f} km/h。")
        future = [h for h in today if h.time >= now]
        if any(h.code >= 95 for h in future):
            parts.append("预报有雷暴，请留意当地气象预警。")
        if activities and future:
            suggestions = list(_suggest(self.hours, future, activity_choices(preferences)))
            if suggestions:
                parts.append("活动建议")
                parts.extend(suggestions)
        return "\n".join(parts)


def _suggest(hours, future, choices):
    outdoors = [h for h in future if 7 <= h.time.hour <= 19]
    if not any(h.code >= 95 for h in future):
        for first, second in zip(outdoors, outdoors[1:]):
            if second.time - first.time == timedelta(hours=1) and first.mild and second.mild:
                sport = "打球" if choices.get("ball") else "散步"
                yield (f"{first.time:%H:%M}–{second.time + timedelta(hours=1):%H:%M} 降水概率低于 30%，"
                       f"风力较小，可以考虑{sport}。")
                break
        else:
            if choices.get("read", True):
                yield "接下来没有连续两小时符合温和、低降雨条件，室内阅读更灵活。"
    elif choices.get("read", True):
        yield "可以优先安排室内阅读。"
    if choices.get("wash"):
        horizon = [h for h in hours if future[0].time <= h.time < future[0].time + timedelta(hours=24)]
        if any(h.rain >= 50 or h.code >= 51 for h in horizon):
            yield "接下来 24 小时可能有降水，洗车可以缓一缓。"
        elif (len({h.time.astimezone(timezone.utc) for h in horizon}) == 24
              and all(h.rain < 20 and h.code < 4 for h in horizon)):
            yield "未来 24 小时降水概率都低于 20%，可考虑洗车。"


async def _json(url):
    value = json.loads(await _fetch(url))
    if not isinstance(value, dict):
        raise ValueError("missing forecast object")
    return value


async def _place(city):
    name = city.removesuffix("市") if len(city) > 2 else city
    names = [city]
    if re.fullmatch(r"[\u3400-\u9fff]{2,10}", name) and not name.endswith(("区", "县", "镇")):
        names.append(name if city != name else name + "市")
    for candidate in names:
        data = await _json(_GEO + urlencode({"name": candidate, "count": 8, "language": "zh" if not city.isascii() else "en"}))
        matches = [r for r in data.get("results", []) if isinstance(r, dict)
                   and r.get("name", "").casefold().removesuffix("市") == name.casefold()
                   and (r.get("feature_code", "").startswith("PPL") or r.get("feature_code") in {"ADM2", "ADM3"})]
        if matches:
            break
    if not matches:
        return None
    # Do not silently disambiguate two widely separated cities of comparable size.
    major = [r for r in matches if r.get("feature_code") in {"PPLC", "PPLA", "PPLA2"}]
    candidates = sorted(major or matches, key=lambda r: r.get("population", 0), reverse=True)
    if len(candidates) > 1:
        if candidates[0].get("population", 0) <= 5 * max(r.get("population", 0) for r in candidates[1:]):
            return None
    return candidates[0]


async def forecast(city, now, *, day=None):
    if not valid_city(city):
        return None
    try:
        async with asyncio.timeout(10):
            place = await _place(city)
            if not place:
                return None
            zone = ZoneInfo(place["timezone"])
            local = now.astimezone(zone).date()
            day = day or local
            if day not in (local, local + timedelta(days=1)):
                return None
            url = _FORECAST + urlencode({"latitude": round(float(place["latitude"]), 3),
                                         "longitude": round(float(place["longitude"]), 3),
                                         "timezone": place["timezone"], "hourly": _HOURLY, "forecast_days": 2})
            data = await _json(url)
        if data.get("timezone") and ZoneInfo(data["timezone"]).utcoffset(now) != zone.utcoffset(now):
            return None
        hourly = data["hourly"]
        hours = []
        for t, temp, rain, wind, code in zip(hourly["time"], *(hourly[k] for k in _HOURLY.split(",")), strict=True):
            stamp = datetime.fromisoformat(t).replace(tzinfo=zone)
            if stamp.date() not in (day, day + timedelta(days=1)) or stamp.minute or stamp.second:
                continue
            if any(type(x) not in (int, float) for x in (temp, rain, wind, code)):
                continue
            if not (math.isfinite(temp) and -100 <= temp <= 70 and 0 <= rain <= 100 and 0 <= wind <= 500
                    and type(code) is int and 0 <= code <= 99):
                continue
            hours.append(Hour(stamp, temp, int(rain), wind, code))
        # A partial or stale response must not become a complete daily forecast.
        start = datetime.combine(day, datetime.min.time(), tzinfo=zone)
        expected = {i for i in range(24)
                    if start.replace(hour=i).astimezone(timezone.utc).astimezone(zone).hour == i}
        if not expected <= {h.time.hour for h in hours if h.time.date() == day}:
            return None
        return Forecast(city, day, tuple(hours), url)
    except _ERRORS:
        return None


async def weather_evidence(query):
    match = re.fullmatch(r"(\d{4}-\d\d-\d\d)\s+(.+?)\s*(?:天气|预报|气温)?\s+气象台 (?:逐小时预报|天气预报 逐小时 降雨 风力)", query)
    if not match:
        return []
    now = datetime.now(timezone.utc)
    try:
        day = date.fromisoformat(match[1])
    except ValueError:
        return []
    result = await forecast(match[2], now, day=day)
    if not result:
        return []
    points = [f"{h.time:%H}时 {h.temperature:.0f}°C/{h.rain}%/{h.wind:.0f}"
              for h in result.hours if h.time.date() == day and h.time >= now]
    return [{"title": f"{result.city} {day} 逐小时预报 · Open-Meteo", "url": result.url,
             "snippet": result.summary(now) + "\n当地小时 温度/降水概率/风速(km/h) " + "，".join(points),
             "date_kind": "forecast_day", "date": day.isoformat(), "observed_at": now.isoformat()}]
