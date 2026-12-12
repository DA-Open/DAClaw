import gzip
import httpx
import pytest

from harness.personal import web_page


def test_hash_tracks_visible_text_and_ignores_markup_and_scripts():
    def extract(inner):
        return web_page._snapshot(inner.encode(), "text/html", "utf-8", "news.example")
    old = extract("<head><title>公告</title></head><p>第一期</p><script>clock=1</script>")
    same = extract("<title>公告</title><input hidden><div><b>第一期</b></div><span hidden>旧草稿</span><script>clock=2</script>")
    new = extract("<title>公告</title><p>第二期</p>")
    assert old.title == "公告" and old.text == "第一期"
    assert old.digest == same.digest != new.digest


@pytest.mark.parametrize("url", ["file:///index.html", "http://example.com", "https://localhost",
                                 "https://127.0.0.1", "https://name:password@example.org/",
                                 "https://example.org/article?access_token=temporary"])
def test_only_public_https_pages(url):
    with pytest.raises(ValueError):
        web_page.normalize_public_url(url)


class _Body(httpx.AsyncByteStream):
    def __init__(self, data):
        self.data = data

    async def __aiter__(self):
        yield self.data


@pytest.mark.asyncio
async def test_limits_decoded_body():
    body = gzip.compress(b"x" * (web_page.MAX_BYTES + 1))
    response = httpx.Response(200, headers={"Content-Encoding": "gzip"}, stream=_Body(body))
    with pytest.raises(ValueError, match="过大"):
        await web_page._body(response)


@pytest.mark.asyncio
async def test_redirect_is_resolved_independently_without_cookies(monkeypatch):
    seen = []
    async def address(url):
        seen.append(url.host)
        return "93.184.216.34"
    def serve(request):
        host = request.headers["host"]
        assert request.url.host == "93.184.216.34" and request.extensions["sni_hostname"] == host
        assert "cookie" not in request.headers
        if host == "first.example":
            return httpx.Response(302, headers={"location": "https://next.example/news", "set-cookie": "auth=unused"})
        return httpx.Response(200, headers={"content-type": "text/plain"}, stream=_Body("更新".encode()))
    client = httpx.AsyncClient(transport=httpx.MockTransport(serve))
    monkeypatch.setattr(web_page, "_address", address)
    monkeypatch.setattr(httpx, "AsyncClient", lambda **_: client)
    result = await web_page.read_public_page("https://first.example#section")
    assert seen == ["first.example", "next.example"]
    assert result.text == "更新"
