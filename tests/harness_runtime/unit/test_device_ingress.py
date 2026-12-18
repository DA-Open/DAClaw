"""Check the proxy's route boundary and its only trusted forwarding peer."""

from pathlib import Path
import re

import httpx
import pytest
from starlette.applications import Starlette
from starlette.responses import Response
from starlette.routing import Route
from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

from harness.api.device_exports import EXPORT_CALLS
from harness.api.fixed_jobs import FIXED_JOB_CALLS
from harness.api.local_devices import (
    DEVICE_CALLS, EVIDENCE_CALLS, PAIR_CALL, WAIT_CALLS, DeviceTransportError, require_device_transport,
)
from harness.api.table_sync import SYNC_CALLS
from harness.api.workspace_pages import SNAPSHOT_CALLS


ROOT = Path(__file__).resolve().parents[3]
INGRESS = "10.216.157.14"


def _deny(method, path):
    rules = (ROOT / "docker/harness/nginx.conf").read_text(encoding="utf-8").split("map ", 2)[1]
    return next(
        value == "1"
        for match, value in re.findall(r"^\s*~([^\s]+)\s+([01]);", rules, re.M)
        if re.match(match, f"{method}:/api/harness{path}")
    )


def test_project_formula_routes_only_accept_explicit_operations():
    prefix = "/projects/p1/conversations/c1/workbook-formulas/"
    for action in ("prompt", "submit", "copy"):
        assert not _deny("POST", prefix + action)
        assert _deny("GET", prefix + action)
    assert _deny("POST", prefix + "overwrite")


def test_public_rules_cover_only_the_device_routes_and_preserve_existing_dialogue():
    device_calls = DEVICE_CALLS | EVIDENCE_CALLS | {PAIR_CALL} | WAIT_CALLS | SYNC_CALLS | SNAPSHOT_CALLS
    device_calls |= EXPORT_CALLS | FIXED_JOB_CALLS
    for method, path in device_calls:
        assert not _deny(method, path), (method, path)
        assert _deny("PATCH", path), path
        assert _deny(method, path + "/unknown"), (method, path)

    user_calls = {
        ("GET", "/me/devices"), ("POST", "/me/devices/pairings"), ("DELETE", "/me/devices/dev_1"),
        ("GET", "/projects/p1/workspaces"), ("POST", "/projects/p1/workspaces/ws_1/confirm"),
        ("DELETE", "/projects/p1/workspaces/ws_1"), ("GET", "/projects/p1/table-syncs"),
        ("DELETE", "/projects/p1/table-syncs/sync_1"), ("GET", "/conversations/c1/workspace-waits/m1"),
        ("DELETE", "/conversations/c1/workspace-waits/m1"), ("GET", "/conversations/c1/device-exports/e1"),
        ("GET", "/conversations/c1/messages/m1:assistant/device-export-sources"),
        ("GET", "/conversations/c1/messages/m1:assistant/recovery"),
        ("GET", "/local-folder/v1/capabilities"), ("POST", "/local-folder/v1/lookup"),
        ("POST", "/local-folder/v1/open"), ("GET", "/local-folder/v1/projects/p1/grant"),
        ("POST", "/local-folder/v1/projects/p1/renew"), ("POST", "/me/scheduled-tasks/local-receipt"),
        ("POST", "/conversations/c1/data-workflows/order-refunds"),
        ("GET", "/conversations/c1/data-workflows/task_1/method"),
        ("GET", "/projects/p1/methods"), ("POST", "/projects/p1/methods"),
        ("DELETE", "/projects/p1/methods/method_1"),
        ("POST", "/foreground/conversations/c1/attachments"), ("POST", "/foreground/projects/p1/uploads"),
        ("PUT", "/foreground/projects/p1/sources/s1/versions"),
        ("GET", "/conversations/dara"), ("POST", "/conversations/c1/messages"), ("GET", "/me/session"),
    }
    for method, path in user_calls:
        assert not _deny(method, path), (method, path)
        assert _deny("PATCH", path), path
        assert _deny(method, path + "/unknown"), (method, path)
    updates = "/conversations/c1/messages/m1:assistant/report-updates"
    assert not _deny("GET", updates)
    assert not _deny("PATCH", updates)
    assert _deny("POST", updates)
    assert _deny("PATCH", updates + "/unknown")
    assert _deny("POST", "/projects/p1/workspaces/ws_1/revoke")
    assert _deny("DELETE", "/me/devices/pairings")
    assert _deny("DELETE", "/conversations/c1/messages/m1:assistant/recovery")
    assert _deny("GET", "/device/v2/status")
    assert _deny("GET", "/local-folder/v2/capabilities")
    assert _deny("DELETE", "/me/scheduled-tasks/local-receipt")
    assert _deny("POST", "/foreground/projects/p1/internal")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("peer", "scheme", "forwarded", "expected"),
    [
        (INGRESS, "http", {"X-Forwarded-Proto": "https", "X-Forwarded-For": "198.51.100.21"}, 204),
        (INGRESS, "http", {"X-Forwarded-Proto": "http", "X-Forwarded-For": "198.51.100.21"}, 401),
        ("10.216.157.3", "http", {"X-Forwarded-Proto": "https", "X-Forwarded-For": "127.0.0.1"}, 401),
        ("10.216.157.3", "http", {"Forwarded": "proto=https;for=127.0.0.1"}, 401),
        ("127.0.0.1", "http", {}, 204),
        ("198.51.100.21", "https", {}, 204),
    ],
)
async def test_only_configured_ingress_can_forward_device_tls(peer, scheme, forwarded, expected):
    async def device(request):
        try:
            require_device_transport(request)
        except DeviceTransportError:
            return Response(status_code=401)
        return Response(status_code=204)

    app = Starlette(routes=[Route("/device/v1/status", device)])
    transport = httpx.ASGITransport(app=ProxyHeadersMiddleware(app, trusted_hosts=INGRESS), client=(peer, 8080))
    async with httpx.AsyncClient(transport=transport, base_url=f"{scheme}://test") as client:
        assert (await client.get("/device/v1/status", headers=forwarded)).status_code == expected


@pytest.mark.parametrize("base", ["/research/evaluations", "/research/evaluations/formal"])
def test_research_evaluation_methods_are_allowlisted(base):
    path = base + "/runs/eval_" + "a" * 64
    allowed = {("GET", base + "/catalog"), ("GET", base + "/runs"), ("GET", path),
               ("GET", "/research/evaluations/workbench")}
    assert _deny("POST", "/research/evaluations/workbench")
    assert _deny("POST", base + "/runs")
    assert _deny("POST", path + "/cancel")
    for method, route in allowed:
        assert not _deny(method, route)
        assert _deny("PATCH", route)
        assert _deny(method, route + "/unknown")
    assert _deny("GET", path + "/cancel")
    assert _deny("POST", path)
    assert _deny("GET", base + "/runs/other")
    assert not _deny("GET", "/research/runs/synthesis/files/jsonl")
