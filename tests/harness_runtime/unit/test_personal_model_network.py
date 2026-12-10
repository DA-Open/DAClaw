"""Exercise the personal-provider network policy without contacting providers."""

import asyncio

import httpx
import pytest

from harness.contracts import InvalidRequest
from harness.runtime.models import personal


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "host,answers,expected",
    [
        ("public.example", ["2001:4860:4860::8888", "8.8.8.8"], "8.8.8.8"),
        ("configured.example", ["198.18.0.217"], "8.8.4.4"),
        ("sub.configured.example", ["198.18.0.217"], None),
        ("configured.example", ["198.18.0.217", "192.168.2.1"], None),
        ("configured.example", ["198.18.0.217", "8.8.8.8"], None),
        ("configured.example", ["100.64.0.1"], None),
        ("configured.example", ["::ffff:8.8.8.8"], None),
    ],
)
async def test_private_dns_never_becomes_a_provider_destination(monkeypatch, host, answers, expected):
    asked = []

    async def system_dns(hostname, port, **kwargs):
        assert hostname == host and port == 443
        return [(None, None, None, None, (address, port)) for address in answers]

    async def public_dns(hostname):
        asked.append(hostname)
        return "8.8.4.4"

    monkeypatch.setenv("DARAOS_HARNESS_MODEL_PUBLIC_DNS_HOSTS", " CONFIGURED.Example , ")
    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", system_dns)
    monkeypatch.setattr(personal, "public_dns_address", public_dns)
    url = httpx.URL(f"https://{host}/v1")
    if expected:
        assert await personal.resolve_address(url) == expected
    else:
        with pytest.raises(InvalidRequest, match="非公网网络"):
            await personal.resolve_address(url)
    assert asked == ([host] if expected == "8.8.4.4" else [])


@pytest.mark.asyncio
@pytest.mark.parametrize("second_answer", [None, {"type": 28, "data": "fd00::1"}])
async def test_public_dns_sends_only_hostname_and_rejects_mixed_private_reply(monkeypatch, second_answer):
    requests = []

    def dns(request):
        requests.append(request)
        records = [{"type": 1, "data": "8.8.4.4"}] if request.url.params["type"] == "A" else (
            [second_answer] if second_answer else [])
        return httpx.Response(200, json={"Status": 0, "Answer": records})

    client_class = httpx.AsyncClient

    def client(**options):
        assert options["trust_env"] is False and options["follow_redirects"] is False
        return client_class(transport=httpx.MockTransport(dns), **options)

    monkeypatch.setattr(personal.httpx, "AsyncClient", client)
    if second_answer:
        with pytest.raises(InvalidRequest, match="可验证的公网地址"):
            await personal.public_dns_address("configured.example")
    else:
        assert await personal.public_dns_address("configured.example") == "8.8.4.4"
    assert {request.url.params["type"] for request in requests} == {"A", "AAAA"}
    for request in requests:
        assert request.url.host == "1.1.1.1" and request.url.scheme == "https"
        assert request.url.params["name"] == "configured.example"
        assert "authorization" not in request.headers


@pytest.mark.asyncio
@pytest.mark.parametrize("method,path", [("GET", "models"), ("POST", "chat/completions")])
async def test_provider_transport_keeps_host_and_tls_identity_after_pinning(monkeypatch, method, path):
    endpoint = httpx.URL(f"https://configured.example/v1/{path}")

    async def address(url):
        assert url == endpoint
        return "8.8.4.4"

    async def send(_, request):
        assert request.url.host == "8.8.4.4"
        assert request.headers["Host"] == "configured.example"
        assert request.extensions["sni_hostname"] == "configured.example"
        return httpx.Response(401)

    monkeypatch.setattr(personal, "resolve_address", address)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", send)
    async with httpx.AsyncClient(transport=personal._ModelTransport(endpoint, False, method)) as client:
        assert (await client.request(method, endpoint)).status_code == 401
