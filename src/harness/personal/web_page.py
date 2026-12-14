"""Fetch visible text from a public HTTPS page, with each connection pinned to a public IP."""

import asyncio
import hashlib
from dataclasses import dataclass
from html.parser import HTMLParser
import ipaddress
import re
import socket
import zlib

import httpx

from ..contracts import InvalidRequest
from ..runtime.models.personal import public_dns_address, public_ip


MAX_BYTES = 2 * 1024 * 1024
_PROXY_POOL = ipaddress.ip_network("198.18.0.0/15")
_BLOCKS = frozenset("address article aside blockquote br dd div dl dt figcaption footer h1 h2 h3 h4 h5 h6 header hr li main ol p pre section table td th tr ul".split())
_IGNORED = frozenset({"script", "style", "noscript", "svg", "template", "iframe"})
_VOID = frozenset("area base br col embed hr img input link meta param source track wbr".split())
_CREDENTIAL_PARAMS = frozenset({"token", "access_token", "refresh_token", "id_token", "api_key", "apikey",
                                "sessionid", "password", "signature", "x-amz-signature", "x-goog-signature"})


@dataclass(frozen=True)
class PageSnapshot:
    title: str
    text: str
    digest: str


def evidence_excerpt(text: str, topic: str, limit: int) -> str:
    """Keep the lead, a relevant body window and late corrections within the existing budget."""
    if len(text) <= limit:
        return text
    from ..dialogue_context import _terms

    separator = "\n[…]\n"
    middle = limit // 3
    lead = limit - middle * 2 - 2 * len(separator)
    terms = _terms(topic)
    # Bounded overlap between candidate windows keeps split sentences in view.
    end = len(text) - 2 * middle

    def relevance(start):
        window = text[start:start + middle]
        return (len(terms & _terms(window)), -start)

    start = max((*range(lead, end, max(1, middle // 2, end // 80)), end), key=relevance)
    return separator.join((text[:lead], text[start:start + middle], text[-middle:]))


def normalize_public_url(value: str) -> str:
    value = value.strip()
    if not value or len(value) > 2048 or "\\" in value or any(ord(c) < 32 for c in value):
        raise ValueError("请输入有效的公开网页 HTTPS 地址。")
    try:
        url = httpx.URL(value)
        host = url.host.rstrip(".").lower()
        valid = url.scheme == "https" and url.port in (None, 443) and not url.userinfo
    except (httpx.InvalidURL, ValueError):
        raise ValueError("请输入有效的公开网页 HTTPS 地址。") from None
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        valid = valid and "." in host and not host.endswith((".localhost", ".local", ".internal", ".lan", ".home.arpa"))
    else:
        valid = valid and "%" not in host and public_ip(str(ip))
    if not valid:
        raise ValueError("仅支持可公开访问的 HTTPS 网页。")
    if any(key.lower() in _CREDENTIAL_PARAMS for key in url.params.keys()):
        raise ValueError("请使用公开链接，去掉网址中的密钥、登录令牌或临时签名。")
    return str(url.copy_with(fragment=None))


async def _address(url: httpx.URL) -> str:
    rows = await asyncio.get_running_loop().getaddrinfo(url.host, 443, type=socket.SOCK_STREAM)
    ips = list(dict.fromkeys(row[4][0] for row in rows))
    if ips and all(public_ip(ip) for ip in ips):
        return next((ip for ip in ips if ":" not in ip), ips[0])
    # Some desktop VPNs synthesize DNS answers. Send only the hostname to the
    # public resolver; the actual fetch still connects to the validated IP.
    if ips and all(ipaddress.ip_address(ip) in _PROXY_POOL for ip in ips):
        try:
            return await public_dns_address(url.host)
        except InvalidRequest:
            raise ConnectionError("暂时无法解析此网页的公网地址。") from None
    raise ValueError("网页地址未解析到公网。")


class _VisibleText(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []
        self.title = []
        self.skip = []
        self.in_title = False
        self.in_head = False

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if self.skip:
            if tag == self.skip[-1]:
                self.skip.append(tag)
        elif tag in _IGNORED or "hidden" in attrs or attrs.get("aria-hidden") == "true":
            if tag not in _VOID:
                self.skip.append(tag)
        elif tag == "head":
            self.in_head = True
        elif tag == "body":
            self.in_head = False
        elif tag == "title":
            self.in_title = True
        elif tag in _BLOCKS:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if self.skip:
            if tag == self.skip[-1]:
                self.skip.pop()
        elif tag == "head":
            self.in_head = False
        elif tag == "title":
            self.in_title = False
        elif tag in _BLOCKS:
            self.parts.append("\n")

    def handle_data(self, data):
        if not self.skip:
            if self.in_title:
                self.title.append(data)
            elif not self.in_head:
                self.parts.append(re.sub(r"\s+", " ", data))


def _snapshot(body, media_type, encoding, host):
    try:
        text = body.decode(encoding)
    except (LookupError, UnicodeError):
        text = body.decode("utf-8", errors="replace")
    title = host
    if media_type != "text/plain":
        parser = _VisibleText()
        parser.feed(text)
        parser.close()
        title = " ".join("".join(parser.title).split())[:240] or host
        text = "".join(parser.parts)
    lines = (" ".join(line.split()) for line in text.splitlines())
    text = "\n".join(line for line in lines if line)
    if not text:
        raise ValueError("网页没有可读取的正文，可能需要登录或运行网页脚本。")
    digest = hashlib.sha256((title + "\n" + text).encode()).hexdigest()
    return PageSnapshot(title, text, digest)


async def fetch_public_bytes(url):
    """Fetch one bounded, public HTTPS feed without credentials or redirects."""
    target = httpx.URL(normalize_public_url(url))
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


async def _body(response):
    coding = response.headers.get("content-encoding", "identity").lower()
    if coding not in ("gzip", "identity"):
        raise ValueError("网页返回了不支持的压缩格式。")
    decoder = zlib.decompressobj(16 + zlib.MAX_WBITS) if coding == "gzip" else None
    body = bytearray()
    received = 0
    async for part in response.aiter_raw(chunk_size=32768):
        received += len(part)
        body.extend(decoder.decompress(part, MAX_BYTES + 1 - len(body)) if decoder else part)
        if received > MAX_BYTES or len(body) > MAX_BYTES:
            raise ValueError("网页过大，单页最多支持 2 MB。")
    if decoder and (not decoder.eof or decoder.unused_data):
        raise ValueError("网页压缩数据不完整或格式不受支持。")
    return body


async def read_public_page(url: str) -> PageSnapshot:
    current = normalize_public_url(url)
    try:
        async with asyncio.timeout(25), httpx.AsyncClient(trust_env=False, timeout=8, follow_redirects=False) as client:
            for _ in range(5):
                target = httpx.URL(current)
                address = await _address(target)
                # A new request for each hop keeps headers, cookies and DNS
                # independent of the preceding site. TLS checks the domain.
                request = httpx.Request("GET", target.copy_with(host=address), headers={
                    "Host": target.netloc.decode(), "Accept": "text/html, text/plain, application/xhtml+xml",
                    "Accept-Encoding": "gzip, identity", "User-Agent": "DaraOS-WebWatch/1.0",
                }, extensions={"sni_hostname": target.raw_host.decode()})
                response = await client.send(request, stream=True)
                try:
                    if response.is_redirect and "location" in response.headers:
                        current = normalize_public_url(str(target.join(response.headers["location"])))
                        continue
                    if response.status_code != 200:
                        raise ConnectionError(f"网页返回 HTTP {response.status_code}。")
                    media = response.headers.get("content-type", "").split(";")[0].strip().lower()
                    if media not in ("text/html", "text/plain", "application/xhtml+xml"):
                        raise ValueError("仅支持公开的 HTML 或纯文本网页。")
                    body = await _body(response)
                    encoding = response.charset_encoding
                    if not encoding and media != "text/plain":
                        charset = re.search(rb"""<meta\s[^>]{0,300}?charset\s*=\s*["']?([A-Za-z0-9._-]+)""", body[:4096], re.I)
                        encoding = charset[1].decode() if charset else None
                    return _snapshot(body, media, encoding or "utf-8-sig", target.host)
                finally:
                    await response.aclose()
    except ConnectionError:
        raise
    except (httpx.HTTPError, httpx.InvalidURL, TimeoutError, OSError, zlib.error):
        raise ConnectionError("暂时无法读取网页，请稍后重试。") from None
    raise ValueError("网页跳转次数过多。")
