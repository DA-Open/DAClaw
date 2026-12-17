"""Bounded search of the public web, independent of the paper index."""
import asyncio
import json
import os
import re
from contextlib import contextmanager
from contextvars import ContextVar
from urllib.parse import quote

import httpx

from ..dialogue_presentation import redact_text
from .web_page import _address, _body, normalize_public_url

_PUBLIC_INDEX = httpx.URL("https://freeserp.ai/api.php")
_TAVILY_SEARCH = httpx.URL("https://api.tavily.com/search")
_LOCK = asyncio.Lock()
_next_request = 0.0
_REQUEST_OBSERVER = ContextVar("public_search_request", default=None)
_TERMS = re.compile(r"[\u3400-\u9fff]+|[a-z0-9][a-z0-9-]*")
_COMMON = {"how", "what", "where", "when", "which", "the", "and", "for", "latest", "please",
           "资料", "搜索", "一下", "信息", "什么", "如何", "查看", "最新", "官方"}


@contextmanager
def observe_web_requests(observer):
    token = _REQUEST_OBSERVER.set(observer)
    try:
        yield
    finally:
        _REQUEST_OBSERVER.reset(token)


async def report_web_request(terms):
    if observer := _REQUEST_OBSERVER.get():
        await observer(terms)


def web_query(value):
    query = " ".join(value.split())
    if not 1 <= len(query) <= 180 or not any(char.isalnum() for char in query):
        raise ValueError("请提供不超过 180 字的公开搜索主题。")
    if (redact_text(query) != query or re.search(r"https?://|\b[^\s@]+@[^\s@]+\.[^\s@]+\b|"
                                               r"(?:\+?86[- ]*)?1[3-9]\d{9}", query, re.I)):
        raise ValueError("搜索词应只含公开主题，请移除网址和敏感信息。")
    return query


def _topic_terms(value):
    for word in _TERMS.findall(value.casefold()):
        if "\u3400" <= word[0] <= "\u9fff" and len(word) > 2:
            yield from (word[index:index + 2] for index in range(len(word) - 1))
        else:
            yield word


def _dated_candidates(day, hits, market):
    year, month, date = map(int, day.split("-"))
    for hit in hits:
        title = hit["title"]
        text = f'{title} {hit["snippet"]} {hit["url"]}'
        full = re.findall(r"(?<!\d)(20\d\d)[./年_-]?(\d{1,2})[./月_-]?(\d{1,2})(?!\d)", text)
        partial = re.findall(r"(?<!\d)(\d{1,2})月(\d{1,2})日", text)
        years = set(re.findall(r"(?<!\d)20\d\d(?!\d)", title))
        if years and str(year) not in years and not full:
            continue
        dates = [tuple(map(int, parts)) for parts in full]
        if dates and (year, month, date) not in dates:
            if market or not any(a <= (year, month, date) <= b and re.search(r"至|到|–|—|~", text)
                                 for a, b in zip(dates, dates[1:])):
                continue
        if not full and partial and (month, date) not in [tuple(map(int, parts)) for parts in partial]:
            continue
        if market and (not (full or partial) or not re.search(
                r"股|指数|沪指|行情|开盘|收盘|market|stock|exchange", title, re.I)):
            continue
        yield hit


def _index_terms(query):
    """FreeSerp tends to match the last generic phrase. Keep the subject and one facet."""
    stem = re.sub(r"^\d{4}-\d{2}-\d{2} ", "", query)
    stem = re.sub(r"^(?:(?:比较|对比)(?:一下)?|最近|近期|请问|目前)", "", stem)
    if "交易所 " in query or "市场行情 " in query:
        return query, ""
    for suffix, facet in (
        ("官方 气象预警 温度 天气", "气象预警"), ("气象台 逐小时预报", "天气预报"), ("气象预警 交通出行", "气象预警"),
        ("官网 开放时间 预约门票", "开放时间"), ("交通 到达 游览须知", "预约"),
        ("官方发布 原文 生效时间", "最新"), ("背景 解读 独立报道", "新闻"),
        ("近期论文 原文", "论文"), ("综述 研究进展", "综述"),
        ("官方规格 发布说明", "releases"), ("对比评测 基准", "对比"),
        ("官方资料", "官网"), ("独立资料 事实核对", "介绍"),
        ("原始资料 官方说明", "原文"), ("背景 其他来源", "背景"),
        ("primary records official documentation", "documentation"),
        ("context corroboration", "background"),
        ("official sources", "official"), ("independent evidence", "guide"),
    ):
        if not stem.endswith(" " + suffix):
            continue
        subject = stem[:-(len(suffix)+1)].removesuffix(" 近期").removesuffix(" recent").strip()
        # Interrogatives can precede the object ("上海有哪些展览"). Preserve
        # both the place and the object; removing the suffix loses the intent.
        subject = re.sub(r"有哪些|有什么|哪几(?:项|个|家)|怎么选|选哪个|哪个更好", " ", subject).strip()
        subject = re.sub(r"^(?:本周|这周|本月|今年|近期)(?=.{3})", "", subject)
        subject = re.split(r"如何|怎么样|适合|开放时间|门票|预约|游览|(?:的)?天气|气象预警|逐小时预报|"
                           r"最近|目前|最新|研究进展|版本|技术产品", subject)[0].strip(" 的")
        if len(subject) < 2:
            break
        pair = re.split(r"\s*(?:与|和|以及|\bvs\.?\b|\band\b)\s*", subject, flags=re.I)
        if len(pair) == 2 and all(re.fullmatch(r"[a-zA-Z][\w.+-]{1,28}", x) for x in pair):
            product = pair[0 if facet in {"官网", "releases", "official"} else 1]
            detail = " releases" if "版本" in query or "release" in query.lower() else " official features"
            return product + detail, product
        if facet in {"官网", "介绍"} and subject.endswith(("班次", "时刻表")):
            route = re.sub(r"(?:班次|时刻表)$", "", subject)
            if len(route) >= 2:
                return route + (" 时刻表" if facet == "官网" else " 运营公告"), route
        if facet in {"官网", "介绍"} and re.match(r"^\d{4}-\d\d-\d\d ", query):
            # Keep temporal specificity for short public queries, but avoid
            # filtering out a notice covering an entire date range.
            return f"{subject} {query[:7]}" if facet == "介绍" else f"{subject} 官网", subject
        if facet in {"开放时间", "预约"}:
            # Place names often include a city qualifier. Keep it for booking, use the
            # attraction name for an independent hours query.
            attraction = re.sub(r"^(?:北京|上海|广州|深圳|南京|杭州|西安|重庆|成都)市?(?=.{2})", "", subject)
            return (attraction + facet if facet == "开放时间" else subject + " " + facet), attraction
        if facet in {"天气预报", "气象预警", "论文", "综述", "新闻"}:
            return subject + facet, subject
        return f"{subject} {facet}", subject
    return query, ""


def _relevant(hit, subject):
    if re.search("博彩|彩票|百家乐|娱乐城|棋牌|捕鱼游戏", hit["title"]):
        return False
    if not subject:
        return True
    content = (hit["title"] + " " + hit["snippet"] + " " + hit["url"]).casefold()
    parts = subject.split()
    if len(parts) == 2 and all(re.fullmatch(r"[\u3400-\u9fff]{2,5}", part) for part in parts):
        if not all(any(term in content for term in _topic_terms(part)) for part in parts):
            return False
    words = set(_topic_terms(subject)) - _COMMON
    return not words or sum(term in content for term in words) >= max(1, (len(words) + 1) // 2)


def _rank(query, hits, limit):
    if re.match(r"^\d{4}-\d\d-\d\d ", query):
        market = query.endswith(("交易所 开盘", "交易所 收盘", "市场行情 开盘", "市场行情 收盘", "市场行情 实时"))
        if market or not re.search(r"开放时间|开馆公告|临时闭馆|停止入馆", query):
            hits = list(_dated_candidates(query[:10], hits, market))
    terms = set(_topic_terms(query)) - _COMMON
    if not terms:
        return hits[:limit]
    def score(hit):
        title = hit["title"].casefold()
        snippet = hit["snippet"].casefold()
        labels = httpx.URL(hit["url"]).host.lower().split(".")[:-1]
        name = max((len(term) for term in terms if len(term) >= 4 and term.isascii() and term in labels), default=0)
        host = httpx.URL(hit["url"]).host.lower()
        grounded = host.endswith((".gov.cn", ".gov", ".edu.cn", ".ac.cn", ".edu", ".gov.uk"))
        trusted = host in {"www.weather.com.cn", "weather.cma.cn", "www.cma.gov.cn", "www.nmc.cn"}
        matches = sum(3 * (term in title) + (term in snippet) for term in terms)
        return matches + 2 * name + (4 if matches and (grounded or trusted) else 0)
    ranked = sorted(((score(hit), hit) for hit in hits), key=lambda entry: entry[0], reverse=True)
    return [hit for score_value, hit in ranked if score_value > 0 and 5 * score_value >= 3 * ranked[0][0]][:limit]


def _normalize(raw):
    if not isinstance(raw, list):
        raise ConnectionError("网页搜索返回了无法读取的结果。")
    known, output = set(), []
    for item in raw[:20]:
        if not isinstance(item, dict) or not isinstance(item.get("url"), str):
            continue
        url = item["url"]
        # Some indexes still list HTTP versions. Only offer the clean HTTPS URL.
        if url.startswith("http://"):
            url = "https://" + url[len("http://"):]
        try:
            url = normalize_public_url(url)
        except ValueError:
            continue
        if url in known:
            continue
        known.add(url)
        def field(name, width):
            value = item.get(name)
            return redact_text(" ".join(value.split())[:width]) if isinstance(value, str) else ""
        output.append({"url": url, "title": field("title", 150) or httpx.URL(url).host,
                       "snippet": field("snippet", 300) or field("content", 300)})
    return output


async def _request(target, *, tavily_key, query, limit):
    address = await _address(target)
    headers = {"Host": target.netloc.decode(), "Accept": "application/json", "Accept-Encoding": "gzip, identity",
               "User-Agent": "DaraOS-PublicSearch/1.0"}
    body = None
    if tavily_key:
        headers["Authorization"] = "Bearer " + tavily_key
        body = {"query": query, "max_results": limit, "search_depth": "basic", "include_answer": False,
                "include_raw_content": False, "include_images": False}
    request = httpx.Request("POST" if tavily_key else "GET", target.copy_with(host=address), headers=headers,
                            json=body, extensions={"sni_hostname": target.host})
    async with httpx.AsyncClient(trust_env=False, timeout=9, follow_redirects=False) as client:
        response = await client.send(request, stream=True)
        try:
            if response.status_code != 200:
                raise ConnectionError(f"网页搜索暂时不可用（HTTP {response.status_code}）。")
            payload = json.loads(await _body(response))
        finally:
            await response.aclose()
    if not isinstance(payload, dict) or (not tavily_key and payload.get("ok") is not True):
        raise ConnectionError("网页搜索返回了无法读取的结果。")
    return payload.get("results")


async def search_web(topic, *, limit=5):
    global _next_request
    query = web_query(topic)
    if type(limit) is not int or not 1 <= limit <= 5:
        raise ValueError("网页搜索最多返回 5 条结果。")
    from .market_quotes import index_evidence
    if quotes := await index_evidence(query):
        return {"provider": "公开指数行情", "results": quotes[:limit]}
    if query.endswith(" 气象台 逐小时预报"):
        from .weather import weather_evidence
        if forecast := await weather_evidence(query):
            return {"provider": "Open-Meteo", "results": forecast[:limit]}
    tavily_key = os.getenv("TAVILY_API_KEY", "").strip()
    index_terms, subject = _index_terms(query)
    request_terms = query if tavily_key else index_terms
    target = _TAVILY_SEARCH if tavily_key else _PUBLIC_INDEX.copy_merge_params(
        {"index": "web", "q": request_terms, "size": 2 * limit})
    try:
        async with asyncio.timeout(22):
            async with _LOCK:
                loop = asyncio.get_running_loop()
                await asyncio.sleep(max(0, _next_request - loop.time()))
                await report_web_request(request_terms)
                try:
                    raw = await _request(target, tavily_key=tavily_key, query=query, limit=limit)
                finally:
                    _next_request = loop.time() + 1
    except (httpx.HTTPError, OSError, TimeoutError, ValueError) as error:
        if isinstance(error, ConnectionError):
            raise
        raise ConnectionError("暂时无法连接网页搜索服务，请稍后重试。") from None
    hits = [hit for hit in _normalize(raw) if _relevant(hit, subject)]
    if subject and re.match(r"^\d{4}-\d\d-\d\d ", query) and not re.search(
            r"开放时间|开馆公告|临时闭馆|停止入馆", query):
        hits = list(_dated_candidates(query[:10], hits, False))
    return {"provider": "Tavily" if tavily_key else "FreeSerp", "executed_query": request_terms,
            "results": _rank(query if not subject else request_terms, hits, limit)}


def safe_markdown_source(result):
    label = result["title"].replace("\\", "\\\\").replace("[", "\\[").replace("]", "\\]")
    url = quote(result["url"], safe=":/?#[]@!$&'*+,;=%")
    return f"[{label}]({url})"
