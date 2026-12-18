"""Check source dates and quotes offline, including disagreement and partial outages."""
import json
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from harness.personal import market_quotes
from harness.personal.web_search import _rank


@pytest.mark.asyncio
async def test_index_observations_are_dated_and_scoped(monkeypatch):
    now = datetime(2026, 12, 14, 10, 30, tzinfo=ZoneInfo("Asia/Shanghai"))
    query = "2026-12-14 A股 交易所 开盘"
    calls = []

    async def fetch(url):
        calls.append(url)
        if "gtimg" in url:
            row = ["1", "上证指数", "000001", "3030", "3000", "3020"] + [""] * 24 + ["20261214102930"]
            return ('v_sh000001="' + "~".join(row) + '";').encode("gb18030")
        if "eastmoney" in url:
            return json.dumps({"rc": 0, "data": {"f57": "000001", "f59": 2, "f43": 303500,
                                                 "f46": 302100, "f60": 300000, "f86": now.timestamp()}}).encode()
        if "399006" in url:
            raise TimeoutError
        return json.dumps({"code": "0", "datetime": "2026-12-11 15:00", "data": {
            "code": "399001", "open": 11, "close": 10, "now": 12}}).encode()

    monkeypatch.setattr(market_quotes, "_fetch", fetch)
    assert not await market_quotes.index_evidence(query, now + timedelta(days=1))
    assert not await market_quotes.index_evidence(query, now - timedelta(hours=2))
    assert not await market_quotes.index_evidence(query.replace("A股", "美股"), now)
    assert not calls
    a, b = await market_quotes.index_evidence(query, now)
    assert "开盘 3020.00" in a["snippet"] and "开盘 3021.00" in b["snippet"]
    assert all("冲突" in item["snippet"] and item["observed_at"].startswith("2026-12-14") for item in (a, b))


def test_earlier_news_and_undated_index_pages_are_not_today():
    rows = [{"title": "A股开盘", "url": "https://example.org/market", "snippet": snippet}
            for snippet in ["2008年02月01日", "7月14日开盘", "百科", "2026年12月14日开盘"]]
    assert _rank("2026-12-14 A股 市场行情 开盘", rows, 5) == rows[-1:]
