"""Bounded search of the public web, independent of the paper index."""
import asyncio
import json
import os
import re
from urllib.parse import quote

import httpx

from ..dialogue_presentation import redact_text
from .web_page import _address, _body, normalize_public_url

_PUBLIC_INDEX = httpx.URL("https://freeserp.ai/api.php")
_TAVILY_SEARCH = httpx.URL("https://api.tavily.com/search")
_LOCK = asyncio.Lock()
_next_request = 0.0
_TERMS = re.compile(r"[\u3400-\u9fff]+|[a-z0-9][a-z0-9-]*")
_COMMON = {"how", "what", "where", "when", "which", "the", "and", "for", "latest", "please",
           "资料", "搜索", "一下", "信息", "什么", "如何", "查看", "最新", "官方"}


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
        if full and (year, month, date) not in [tuple(map(int, parts)) for parts in full]:
            continue
        if not full and partial and (month, date) not in [tuple(map(int, parts)) for parts in partial]:
            continue
        if market and (not (full or partial) or not re.search(
                r"股|指数|沪指|行情|开盘|收盘|market|stock|exchange", title, re.I)):
            continue
        yield hit


def _rank(query, hits, limit):
    if re.match(r"^\d{4}-\d\d-\d\d ", query):
        market = query.endswith(("交易所 开盘", "交易所 收盘", "市场行情 开盘", "市场行情 收盘", "市场行情 实时"))
        hits = list(_dated_candidates(query[:10], hits, market))
    terms = set(_topic_terms(query)) - _COMMON
    if not terms:
        return hits[:limit]
    def score(hit):
        title = hit["title"].casefold()
        snippet = hit["snippet"].casefold()
        labels = httpx.URL(hit["url"]).host.lower().split(".")[:-1]
        name = max((len(term) for term in terms if len(term) >= 4 and term.isascii() and term in labels), default=0)
        return sum(3 * (term in title) + (term in snippet) for term in terms) + 2 * name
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
    tavily_key = os.getenv("TAVILY_API_KEY", "").strip()
    target = _TAVILY_SEARCH if tavily_key else _PUBLIC_INDEX.copy_merge_params(
        {"index": "web", "q": query, "size": 2 * limit})
    try:
        async with asyncio.timeout(22):
            async with _LOCK:
                loop = asyncio.get_running_loop()
                await asyncio.sleep(max(0, _next_request - loop.time()))
                try:
                    raw = await _request(target, tavily_key=tavily_key, query=query, limit=limit)
                finally:
                    _next_request = loop.time() + 1
    except (httpx.HTTPError, OSError, TimeoutError, ValueError) as error:
        if isinstance(error, ConnectionError):
            raise
        raise ConnectionError("暂时无法连接网页搜索服务，请稍后重试。") from None
    return {"provider": "Tavily" if tavily_key else "FreeSerp", "results": _rank(query, _normalize(raw), limit)}


def safe_markdown_source(result):
    label = result["title"].replace("\\", "\\\\").replace("[", "\\[").replace("]", "\\]")
    url = quote(result["url"], safe=":/?#[]@!$&'*+,;=%")
    return f"[{label}]({url})"
