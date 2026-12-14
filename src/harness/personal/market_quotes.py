"""Bounded, public mainland index observations for a dated market search."""
import asyncio
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
import json
import re
import zlib
from zoneinfo import ZoneInfo

import httpx

from .web_page import _address, _body

_SH = ZoneInfo("Asia/Shanghai")
_NAMES = {"000001": "上证指数", "399001": "深证成指", "399006": "创业板指"}
_FEEDS = {
    "腾讯行情": "https://qt.gtimg.cn/q=sh000001,sz399001,sz399006",
    "东方财富": "https://push2.eastmoney.com/api/qt/stock/get?secid=1.000001&fields=f43,f46,f57,f60,f86,f59",
    **{f"深交所 {code}": f"https://www.szse.cn/api/market/ssjjhq/getTimeData?marketId=1&code={code}"
       for code in ("399001", "399006")},
}


async def _fetch(url):
    target = httpx.URL(url)
    address = await _address(target)
    request = httpx.Request("GET", target.copy_with(host=address),
                            headers={"Host": target.host, "Accept-Encoding": "gzip, identity",
                                     "User-Agent": "DaraOS-PublicSearch/1.0"},
                            extensions={"sni_hostname": target.host})
    async with httpx.AsyncClient(trust_env=False, timeout=4, follow_redirects=False) as client:
        response = await client.send(request, stream=True)
        try:
            response.raise_for_status()
            return await _body(response)
        finally:
            await response.aclose()


def _records(feed, raw):
    if feed == "腾讯行情":
        for line in raw.decode("gb18030").splitlines():
            fields = line.partition('="')[2].removesuffix('";').split("~")
            if len(fields) > 30 and fields[2] in _NAMES and fields[1] == _NAMES[fields[2]]:
                yield fields[2], datetime.strptime(fields[30], "%Y%m%d%H%M%S").replace(tzinfo=_SH), fields[5], fields[4], fields[3]
        return
    payload = json.loads(raw)
    row = payload["data"]
    if feed == "东方财富":
        if payload["rc"] == 0 and row["f57"] == "000001" and row["f59"] == 2:
            yield row["f57"], datetime.fromtimestamp(row["f86"], _SH), *(
                Decimal(row[key]) / 100 for key in ("f46", "f60", "f43"))
    elif str(payload["code"]) == "0" and row["code"] == feed.split()[-1]:
        stamp = datetime.strptime(payload["datetime"], "%Y-%m-%d %H:%M").replace(tzinfo=_SH)
        yield row["code"], stamp, row["open"], row["close"], row["now"]


async def _read(feed, url, now):
    result = {}
    try:
        async with asyncio.timeout(5):
            raw = await _fetch(url)
        for code, stamp, opening, previous, current in _records(feed, raw):
            prices = tuple(Decimal(str(v)) for v in (opening, previous, current))
            if (stamp.date() == now.date() and stamp <= now + timedelta(minutes=1)
                    and (stamp.hour, stamp.minute) >= (9, 25)
                    and all(v.is_finite() and 0 < v < 1000000 for v in prices)):
                result[code] = (stamp, *prices)
    except (httpx.HTTPError, OSError, ValueError, KeyError, IndexError, TypeError, InvalidOperation, OverflowError, zlib.error):
        pass  # An unavailable source cannot invalidate observations from other feeds.
    return result


async def index_evidence(query, now=None):
    now = (now or datetime.now(_SH)).astimezone(_SH)
    date = now.date().isoformat()
    if (not query.startswith(date + " ") or not query.endswith(("交易所 开盘", "交易所 收盘"))
            or not re.search("股市|[AaＡａ]股|大盘|上证|深成|沪深|创业板|今日开盘|今天开盘", query.replace(" ", ""))
            or re.search("美股|港股|日股|欧股|台股|美市|纳斯达克|恒生|期货|昨天|明天", query)
            or now.weekday() >= 5 or (now.hour, now.minute) < (9, 25)):
        return []
    readings = await asyncio.gather(*(_read(name, url, now) for name, url in _FEEDS.items()))
    hits = []
    for (feed, url), records in zip(_FEEDS.items(), readings):
        details = []
        for code, (stamp, opening, previous, current) in records.items():
            pairs = {source[code][1:3] for source in readings if code in source}
            check = ("开盘或昨收冲突，待核实" if len(pairs) > 1 else
                     "开盘和昨收两源一致" if sum(code in source for source in readings) > 1 else "单源")
            details.append(f"{_NAMES[code]} {stamp:%H:%M:%S} 开盘 {opening:.2f}，昨收 {previous:.2f}，"
                           f"快照 {current:.2f}（{check}）")
        if details:
            hits.append({"title": f"{feed} · {date} A股指数快照", "url": url,
                         "snippet": f"交易日 {date} 上海时间，快照可能延迟。"+"。".join(details),
                         "date": date, "date_kind": "trading_day",
                         "observed_at": min(value[0] for value in records.values()).isoformat()})
    return hits
