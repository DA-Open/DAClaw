"""Bounded public paper search through the official arXiv Atom API."""
import asyncio
from datetime import UTC, datetime, timedelta
import re
from urllib.parse import urlsplit
import xml.etree.ElementTree as ET

import httpx

from .web_page import _address, _body


ENDPOINT = httpx.URL("https://export.arxiv.org/api/query")
_ATOM = "{http://www.w3.org/2005/Atom}"
_ID = re.compile(r"(?:\d{4}\.\d{4,5}|[A-Za-z.-]+/\d{7})(?:v\d+)?")
_QUERY_WORD = re.compile(r"[^\W_]+", re.UNICODE)
_LOCK = asyncio.Lock()
_next_request = 0.0


def query_terms(value):
    words = tuple(dict.fromkeys(_QUERY_WORD.findall(value)))
    if not words or len(words) > 12 or len(value) > 180 or any(len(word) > 60 for word in words):
        raise ValueError("请用 1–12 个主题关键词检索论文。")
    return words


def _query(value, start, end):
    terms = " AND ".join(f'all:"{word}"' for word in query_terms(value))
    return f"({terms}) AND submittedDate:[{start:%Y%m%d%H%M} TO {end:%Y%m%d%H%M}]"


def _entries(body, start, end, limit):
    try:
        source = body.decode("utf-8-sig")
        if re.search(r"<!\s*(DOCTYPE|ENTITY)\b", source, re.IGNORECASE):
            raise ValueError
        feed = ET.fromstring(source)
        if feed.tag != _ATOM + "feed":
            raise ValueError
        total = feed.findtext("{http://a9.com/-/spec/opensearch/1.1/}totalResults")
        if total is None or not total.strip().isdigit():
            raise ValueError
    except (ET.ParseError, UnicodeError, ValueError):
        raise ConnectionError("arXiv 返回了无法读取的检索结果。") from None

    papers = {}
    entries = feed.findall(_ATOM + "entry")
    for entry in entries:
        try:
            link = urlsplit(entry.findtext(_ATOM + "id", "").strip())
        except ValueError:
            continue
        identifier = link.path.removeprefix("/abs/")
        if link.scheme not in {"https", "http"} or link.hostname not in ("arxiv.org", "export.arxiv.org") or not (
                link.path.startswith("/abs/") and _ID.fullmatch(identifier)):
            continue
        identifier = re.sub(r"v\d+$", "", identifier)
        try:
            published = datetime.fromisoformat(entry.findtext(_ATOM + "published", ""))
        except ValueError:
            continue
        title = " ".join(entry.findtext(_ATOM + "title", "").split())[:280]
        summary = " ".join(entry.findtext(_ATOM + "summary", "").split())[:1200]
        if title and published.tzinfo and start <= published <= end and identifier not in papers:
            papers[identifier] = {"id": "arxiv:" + identifier, "title": title,
                                  "url": "https://arxiv.org/abs/" + identifier,
                                  "published": published.astimezone(UTC).isoformat(), "summary": summary}
    if int(total) and not entries:
        raise ConnectionError("arXiv 未返回声明的检索条目，请稍后重试。")
    if entries and all("api/errors" in entry.findtext(_ATOM + "id", "") for entry in entries):
        raise ConnectionError("arXiv 未接受本次检索，请修改关键词后重试。")
    return list(papers.values())[:limit]


async def _request(params):
    global _next_request
    target = ENDPOINT.copy_merge_params(params)
    async with _LOCK:
        loop = asyncio.get_running_loop()
        await asyncio.sleep(max(0, _next_request - loop.time()))
        try:
            async with asyncio.timeout(15), httpx.AsyncClient(trust_env=False, timeout=8, follow_redirects=False) as client:
                address = await _address(target)
                request = httpx.Request("GET", target.copy_with(host=address), headers={
                    "Host": target.netloc.decode(), "Accept": "application/atom+xml, application/xml",
                    "Accept-Encoding": "gzip, identity", "User-Agent": "DaraOS-ArXiv/1.0",
                }, extensions={"sni_hostname": target.raw_host.decode()})
                response = await client.send(request, stream=True)
                try:
                    if response.status_code != 200:
                        raise ConnectionError(f"arXiv 检索暂不可用（HTTP {response.status_code}）。")
                    return await _body(response)
                finally:
                    await response.aclose()
        except ConnectionError:
            raise
        except (httpx.HTTPError, OSError, TimeoutError, ValueError):
            raise ConnectionError("暂时无法连接 arXiv，请稍后重试。") from None
        finally:
            _next_request = loop.time() + 3


async def search_public(query: str, *, lookback_days: int = 7, limit: int = 5) -> list[dict]:
    if not isinstance(query, str) or type(lookback_days) is not int or type(limit) is not int or not (
            1 <= lookback_days <= 365 and 1 <= limit <= 10):
        raise ValueError("arXiv 检索仅支持过去 1–365 天，每次最多返回 10 篇论文。")
    end = datetime.now(UTC).replace(second=0, microsecond=0) + timedelta(minutes=1)
    start = end - timedelta(days=lookback_days)
    search = _query(query, start, end)
    try:
        async with asyncio.timeout(22):
            body = await _request({"search_query": search, "start": 0, "max_results": min(20, limit * 2),
                                   "sortBy": "submittedDate", "sortOrder": "descending"})
    except TimeoutError:
        raise ConnectionError("arXiv 检索繁忙，请稍后重试。") from None
    return _entries(body, start, end, limit)
