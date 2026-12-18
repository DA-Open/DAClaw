"""Run the personal web build against a separate Harness API, with local folder I/O."""

from argparse import ArgumentParser
import asyncio
from contextlib import asynccontextmanager
from contextvars import ContextVar
from datetime import UTC, datetime
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import socket
import sys
from threading import Thread
from types import SimpleNamespace
from urllib.parse import quote, urlsplit

from fastapi import FastAPI, Header, Request
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
import httpx
from pydantic import BaseModel, ConfigDict, Field, StrictBool

from harness import device_cli
from harness.api import errors
from harness.api.local_devices import _evidence_key
from harness.api.local_folder_remote import CREDENTIAL_HEADER, PREFIX
from harness.api.table_sync import VERSIONS as TABLE_SYNC_VERSIONS
from harness.contracts import Actor, ErrorCode, InvalidTransition, NotFound
from harness.local_devices import _digest
from scripts.harness.local_device_session import LOCAL_BRIDGE_PROBE, install_local_session
from scripts.harness.local_folder_projects import _mac, install_folder_projects
from scripts.harness.local_folder_evidence import install_local_evidence
from scripts.harness.local_folder_fixed_jobs import install_local_fixed_jobs
from scripts.harness.local_report_input_updates import install_report_input_check
from scripts.harness.local_folder_plans import install_local_plans
from scripts.harness.local_folder_order_refunds import install_order_refunds_bridge
from scripts.harness.local_folder_revisions import install_local_revisions
from scripts.harness.local_folder_reports import install_local_reports
from scripts.harness.local_folder_csv import install_local_csv
from scripts.harness.local_folder_tree import Grant, install_folder_tree
from scripts.harness.local_folder_write_routes import install_folder_writes
from scripts.harness.personal_device_bridge import pick_folder

_DEVICE_PREFIX = "/personal-device"
BRIDGE_PROBE = (LOCAL_BRIDGE_PROBE[0], _DEVICE_PREFIX + LOCAL_BRIDGE_PROBE[1])
_AUTH = ContextVar("remote_folder_browser_auth", default="")
_MODIFY = {"POST", "PUT", "PATCH", "DELETE"}
_REQUEST_HEADERS = {"accept", "authorization", "content-type", "content-length", "idempotency-key", "last-event-id",
                    "expected-revision", "if-match", "range", "if-none-match"}
_RESPONSE_HEADERS = {"cache-control", "content-type", "content-length", "content-disposition", "content-range",
                     "content-encoding", "etag", "retry-after", "x-request-id"}
_PUBLIC_ASSETS = {"favicon.ico": "image/x-icon", "favicon.svg": "image/svg+xml",
                  "daraos-wordmark-gradient.png": "image/png", "dara-portrait.jpg": "image/jpeg"}
_PRIVATE_PATH = re.compile(r"/(?:me/local-(?:session(?:/.*)?|folder-selections|folder-projects/recent)"
                           r"|projects/(?:open-local-folder|[^/]+/local-(?:folder|device)(?:/.*)?))")


class ConfirmRenewal(BaseModel):
    model_config = ConfigDict(extra="forbid")
    confirm: StrictBool
    device_generation: int = Field(gt=0, strict=True)
    binding_generation: int = Field(gt=0, strict=True)


class PersonalAssets(StaticFiles):
    def file_response(self, full_path, stat_result, scope, status_code=200):
        response = super().file_response(full_path, stat_result, scope, status_code)
        if Path(full_path).suffix.lower() in {".js", ".mjs"} and response.status_code == 200:
            response.headers["Content-Type"] = "text/javascript; charset=utf-8"
        return response


def _upstream(value):
    parts = urlsplit(value)
    if (not parts.hostname or parts.username or parts.password or parts.query or parts.fragment
            or parts.path.rstrip("/") or (parts.scheme != "https"
                                          and not (parts.scheme == "http" and parts.hostname == "127.0.0.1"))):
        raise ValueError("Set an HTTPS Harness API origin, or a literal loopback HTTP origin for local testing.")
    return httpx.URL(value.rstrip("/"))


class RemoteAuthority:
    def __init__(self, client, upstream, owner, state_path):
        self.client = client
        self.upstream = upstream
        self.owner = owner
        self.state_path = state_path

    async def _request(self, method, path, *, credential=None, data=None, content=None, params=None,
                       prefix=PREFIX, headers=None, expected=(200,)):
        headers = {"Authorization": _AUTH.get()} | (headers or {})
        if credential is not None:
            headers[CREDENTIAL_HEADER] = credential
        try:
            timeout = 90 if method == "PUT" and path == TABLE_SYNC_VERSIONS and not prefix else 10
            result = await self.client.request(method, self.upstream.copy_with(path=prefix + path),
                                               json=data, content=content, params=params, headers=headers, timeout=timeout)
        except httpx.HTTPError:
            raise errors.ApiError(503, ErrorCode.INTERNAL, "暂时无法连接常驻服务，请用原操作重试。",
                                  retryable=True) from None
        if result.status_code >= 500:
            raise errors.ApiError(503, ErrorCode.INTERNAL, "常驻服务暂时不可用，请用原操作重试。",
                                  retryable=True)
        try:
            payload = result.json()
            if result.status_code not in expected:
                code = ErrorCode(payload["error_code"])
                raise errors.ApiError(result.status_code, code, payload["message"])
            return payload
        except (KeyError, ValueError, TypeError):
            raise errors.ApiError(502, ErrorCode.INTERNAL, "常驻服务返回了意外的目录授权回执。") from None

    async def enabled(self):
        try:
            return await self._request("GET", "/capabilities") == {
                "version": 1, "scope_id": self.owner.scope_id, "actor_id": self.owner.actor_id,
            }
        except errors.ApiError as exc:
            if exc.status in (401, 403, 404):
                return False
            raise

    async def user_api(self, method, path, *, data=None, key=None, expected=(200,)):
        headers = {"Idempotency-Key": key} if key else None
        return await self._request(method, path, prefix="", data=data, headers=headers, expected=expected)

    async def foreground_upload(self, project_id, filename, content, key):
        path = f"/foreground/projects/{quote(project_id, safe='')}/uploads"
        return await self._request("POST", path, prefix="", params={"filename": filename}, content=content,
                                   headers={"Idempotency-Key": key, "Content-Type": "application/octet-stream"},
                                   expected=(201,))

    async def device_api(self, path, credential, data, *, key=None, expected=(200,)):
        headers = {
            "Authorization": "Bearer " + credential, "X-Dara-User-Authorization": _AUTH.get(),
        }
        if key:
            headers["Idempotency-Key"] = key
        return await self._request("POST", path, prefix="", data=data, headers=headers, expected=expected)

    @staticmethod
    def _dates(view):
        if view:
            for key in ("binding", "device"):
                view[key]["expires_at"] = datetime.fromisoformat(view[key]["expires_at"])
        return view

    async def lookup(self, folder_id, locator_id, credential):
        data = {"folder_id": folder_id, "locator_id": locator_id}
        return self._dates((await self._request("POST", "/lookup", credential=credential, data=data))["folder"])

    async def open(self, *, credential, selection_expiry, grant_expiry, **data):
        return self._dates(await self._request("POST", "/open", credential=credential, data=data | {
            "selection_expiry": selection_expiry.isoformat(), "grant_expiry": grant_expiry.isoformat(),
        }))

    async def grant(self, project_id, credential):
        path = f"/projects/{quote(project_id, safe='')}/grant"
        return self._dates((await self._request("GET", path, credential=credential))["folder"])

    def saved_credential(self, project_id):
        try:
            state = device_cli._State.model_validate_json(device_cli._read_private_state(self.state_path(project_id)))
            return state.device_token.get_secret_value()
        except (OSError, ValueError, device_cli.DeviceError):
            return None

    async def tree_grant(self, project_id):
        credential = await asyncio.to_thread(self.saved_credential, project_id)
        view = await self.grant(project_id, credential)
        if view is None:
            return None, None, "unbound"
        project, binding, device = view["project"], view["binding"], view["device"]
        verified_digest = _digest(credential, "dara-device-") if credential else ""
        grant = Grant(view["folder_id"], project_id, binding["id"], binding["generation"], device["id"],
                      device["generation"], verified_digest, binding["directory_id"], binding["alias"])
        return project, grant, view["status"]

    async def renew(self, project_id, grant, data, key, installation):
        credential = await asyncio.to_thread(self.saved_credential, project_id)
        if not credential:
            raise NotFound("找不到原本机设备。")
        payload = data.model_dump(exclude={"confirm"}) | {"folder_id": grant.folder_id}
        payload["fingerprint"] = _mac(installation, self.owner, "renew-request", [project_id, payload]).hex()
        payload["receipt_id"] = _mac(installation, self.owner, "renew-receipt", key).hex()
        return await self._request("POST", f"/projects/{quote(project_id, safe='')}/renew",
                                   credential=credential, data=payload)


def create_bridge(upstream, owner, folder, origin, web_dist, *, chooser=pick_folder, clock=None):
    if not (web_dist / "index.html").is_file():
        raise ValueError("Build the personal web application with npm run build before starting the bridge.")
    clock = clock or (lambda: datetime.now(UTC))
    upstream = _upstream(upstream)
    host = urlsplit(origin).netloc
    server = origin + _DEVICE_PREFIX
    client = httpx.AsyncClient(timeout=httpx.Timeout(65, connect=5), trust_env=False, follow_redirects=False)

    @asynccontextmanager
    async def lifespan(_):
        async with client:
            yield

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    api = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    errors.install(api)

    def state_path(project_id):
        slot = sha256("\0".join((owner.scope_id, owner.actor_id, project_id)).encode()).hexdigest()
        return folder / (slot + ".json")

    authority = RemoteAuthority(client, upstream, owner, state_path)

    def available(request):
        return getattr(request.state, "local_owner", False)

    @app.middleware("http")
    async def loopback_only(request, call_next):
        if request.client is None or request.client.host != "127.0.0.1" or request.headers.get("host") != host:
            return Response(status_code=404)
        result = await call_next(request)
        result.headers["X-Content-Type-Options"] = "nosniff"
        return result

    @api.middleware("http")
    async def local_owner(request, call_next):
        authorization = request.headers.get("authorization", "")
        token = _AUTH.set(authorization)
        try:
            path = request.scope["path"].removeprefix("/api/harness")
            correct_origin = (request.headers.get("sec-fetch-site") == "same-origin"
                              and (request.method not in _MODIFY or request.headers.get("origin") == origin))
            if correct_origin and authorization.startswith("Bearer ") and (
                _PRIVATE_PATH.fullmatch(path) or path == "/dialogue/skills"
            ):
                try:
                    request.state.local_owner = await authority.enabled()
                except errors.ApiError as exc:
                    if _PRIVATE_PATH.fullmatch(path):
                        return JSONResponse(errors.body(request, exc.code, exc.message, exc.retryable),
                                            status_code=exc.status)
            return await call_next(request)
        finally:
            _AUTH.reset(token)

    owner_key = sha256("\0".join((owner.scope_id, owner.actor_id)).encode()).hexdigest()
    session = install_local_session(api, owner_key=owner_key, folder=folder, server=server,
                                    clock=clock, available=available)
    system = SimpleNamespace(clock=clock)
    picker_lock = asyncio.Lock()
    install_folder_projects(api, system=system, owner=owner, session=session, state_path=state_path,
                            available=available, chooser=chooser, picker_lock=picker_lock, authority=authority)
    tree = install_folder_tree(api, system=system, owner=owner, session=session, state_path=state_path,
                               available=available, reveal=None, grant=authority.tree_grant)
    install_local_evidence(api, tree=tree, authority=authority, available=available,
                           browser_token=lambda: _AUTH.get().removeprefix("Bearer "))
    install_local_fixed_jobs(api, tree=tree, authority=authority, available=available)
    install_report_input_check(api, tree=tree, session=session, authority=authority, available=available)
    install_local_plans(api, tree=tree, session=session, authority=authority, available=available)
    install_order_refunds_bridge(api, tree=tree, authority=authority, available=available)
    writes = install_folder_writes(api, tree, folder, available)
    install_local_revisions(api, tree=tree, session=session, authority=authority, available=available, writes=writes)
    install_local_reports(api, tree=tree, writes=writes, authority=authority, available=available)
    csv_enabled = install_local_csv(api, tree=tree, writes=writes, authority=authority, available=available,
                                    browser_token=lambda: _AUTH.get().removeprefix("Bearer "))

    @app.get(BRIDGE_PROBE[1])
    async def probe(request: Request):
        return session.probe_response(request)

    @app.get("/bridge-ready")
    async def ready():
        return Response(status_code=204, headers={"Cache-Control": "no-store"})

    @api.get("/projects/{project_id}/local-folder/renew")
    async def renewal_status(project_id: str, request: Request):
        if not available(request):
            raise NotFound("此入口仅限受信的本机网页。")
        _, grant, status = await tree._grant(project_id)
        if status != "expired" or grant is None:
            raise NotFound("没有可续期的文件夹授权。")
        await tree._connection_epoch()
        local, _ = await asyncio.to_thread(tree._local_root, grant)
        if local is None:
            raise InvalidTransition("无法确认原目录，请检查文件夹和项目授权。")
        return JSONResponse({"device_generation": grant.device_generation, "binding_generation": grant.binding_generation},
                            headers={"Cache-Control": "no-store"})

    @api.post("/projects/{project_id}/local-folder/renew")
    async def renew(project_id: str, request: Request, data: ConfirmRenewal,
                    key: str | None = Header(None, alias="Idempotency-Key")):
        if not available(request):
            raise NotFound("此入口仅限受信的本机网页。")
        if not data.confirm:
            raise InvalidTransition("续期需确认继续授权读取原文件夹。")
        request_key = _evidence_key(key)
        async with session.lock:
            await session.require_live()
            _, grant, status = await tree._grant(project_id)
            if grant is None or status not in {"available", "expired"}:
                raise InvalidTransition("只可续期到期且未撤销的原文件夹。")
            local, _ = await asyncio.to_thread(tree._local_root, grant)
            if local is None:
                raise InvalidTransition("无法确认原目录，请检查文件夹和项目授权。")
            installation = await asyncio.to_thread(session.host_state.existing_identity_key)
            await authority.renew(project_id, grant, data, request_key, installation)
            _, updated, latest = await tree._grant(project_id)
            current, _ = await asyncio.to_thread(tree._local_root, updated) if updated else (None, None)
            if latest != "available" or local != current:
                raise InvalidTransition("原目录或授权已变化，请刷新。")
        return {"status": "available"}

    @api.get("/auth/feishu/session")
    async def login_status():
        return {"enabled": False, "remembered": False}

    @api.api_route("/{path:path}", methods=["GET", "HEAD", "POST", "PATCH", "PUT", "DELETE"])
    async def proxy(path: str, request: Request):
        path = "/" + path
        if (path.startswith((PREFIX + "/", "/auth/feishu/")) or _PRIVATE_PATH.fullmatch(path)
                or any(part in {".", ".."} for part in path.split("/")) or "\\" in path):
            return Response(status_code=404)
        headers = {k: v for k, v in request.headers.items() if k in _REQUEST_HEADERS}
        headers["Accept-Encoding"] = "identity"
        url = upstream.copy_with(path=path, query=request.scope["query_string"])
        upstream_request = client.build_request(
            request.method, url, headers=headers, content=request.stream() if request.method in _MODIFY else None,
        )
        try:
            result = await client.send(upstream_request, stream=True)
        except httpx.HTTPError:
            return JSONResponse(errors.body(request, ErrorCode.INTERNAL, "暂时无法连接常驻服务。", True), status_code=503)
        if 300 <= result.status_code < 400 and result.status_code != 304:
            await result.aclose()
            return Response(status_code=502)
        if path == "/dialogue/skills" and result.status_code == 200 and available(request):
            try:
                await result.aread()
                payload = result.json()
            finally:
                await result.aclose()
            if payload.get("order_refund_reconciliation") == 1:
                payload["local_order_refund_intake"] = 1
            if payload.get("workspace_pages") == payload.get("workspace_multi_source") == 1:
                payload["local_workspace_snapshots"] = 1
            if payload.get("workspace_wait") == 1:
                payload["local_workspace_wait_resume"] = 1
            if payload.get("table_sync") == 1:
                payload["local_folder_table_operations"] = 1
            if csv_enabled and payload.get("device_export") == 1:
                payload["local_csv_export"] = 1
            return JSONResponse(payload | {"local_session": 1, "local_folder_projects": 1, "local_folder_tree": 1,
                                           "local_folder_renewal": 1, "local_folder_discovery": 1},
                                headers={"Cache-Control": "no-store"})

        async def stream():
            try:
                async for data in result.aiter_raw():
                    yield data
            finally:
                await result.aclose()

        return StreamingResponse(stream(), status_code=result.status_code,
                                 headers={k: v for k, v in result.headers.items() if k in _RESPONSE_HEADERS})

    app.mount("/api/harness", api)
    app.mount("/assets", PersonalAssets(directory=web_dist / "assets"), name="assets")
    if (web_dist / "fonts").is_dir():
        app.mount("/fonts", StaticFiles(directory=web_dist / "fonts"), name="fonts")

    @app.get("/{path:path}")
    async def web(path: str):
        if path in _PUBLIC_ASSETS:
            if (web_dist / path).is_file():
                return FileResponse(web_dist / path, media_type=_PUBLIC_ASSETS[path])
            return Response(status_code=404)
        if path.startswith("fonts/"):
            return Response(status_code=404)
        return FileResponse(web_dist / "index.html", headers={"Cache-Control": "no-cache"})

    return app


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--upstream", required=True)
    parser.add_argument("--scope", required=True)
    parser.add_argument("--actor", required=True)
    parser.add_argument("--state-dir", type=Path, required=True)
    parser.add_argument("--web-dist", type=Path, required=True)
    parser.add_argument("--port", type=int, default=8190)
    args = parser.parse_args()
    import uvicorn

    with socket.socket() as listener:
        listener.bind(("127.0.0.1", args.port))
        port = listener.getsockname()[1]
        origin = f"http://127.0.0.1:{port}"
        owner = Actor(scope_id=args.scope, actor_id=args.actor)
        app = create_bridge(args.upstream, owner, args.state_dir.absolute(), origin, args.web_dist.absolute())
        server = uvicorn.Server(uvicorn.Config(app, access_log=False, proxy_headers=False, log_level="warning"))
        nonce = os.environ.get("DARA_DESKTOP_READY_NONCE")
        if nonce:
            async def run():
                async def announce():
                    async with httpx.AsyncClient(trust_env=False, timeout=1) as probe:
                        while not server.should_exit:
                            if server.started:
                                try:
                                    if (await probe.get(origin + "/bridge-ready")).status_code == 204:
                                        print("DARA_DESKTOP_READY " + json.dumps({"origin": origin, "nonce": nonce}), flush=True)
                                        return
                                except httpx.HTTPError:
                                    pass
                            await asyncio.sleep(0.05)

                def wait_for_parent():
                    sys.stdin.buffer.read()
                    server.should_exit = True

                Thread(target=wait_for_parent, daemon=True).start()
                task = asyncio.create_task(announce())
                try:
                    await server.serve(sockets=[listener])
                finally:
                    task.cancel()

            asyncio.run(run())
        else:
            server.run(sockets=[listener])


if __name__ == "__main__":
    main()
