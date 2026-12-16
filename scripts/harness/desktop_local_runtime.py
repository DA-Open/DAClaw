"""Start the installed desktop's loopback bridge, API, Worker, Scheduler and PG16."""
from __future__ import annotations

from argparse import ArgumentParser
import asyncio
from contextlib import asynccontextmanager, nullcontext
import ctypes
import hmac
import json
import logging
import os
from pathlib import Path
import re
import signal
import socket
import subprocess
import sys
from tempfile import TemporaryDirectory

import asyncpg
import httpx
from starlette.datastructures import Headers
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
import uvicorn

from harness.api.__main__ import _PersonalOnly
from harness.api.app import create_app
from harness.api.auth import TokenAuth, token_digest
from harness.app import build_system
from harness.config import HarnessConfig
from harness.contracts import AgentRole, HarnessError, RunLane
from harness.evaluation_profile import product_profile
from scripts.harness.desktop_evaluations import DesktopEvaluations, take_model
from harness.storage.migrate import upgrade
from scripts.harness.desktop_runtime_state import (
    LocalIdentity, NativePathUnavailable, native_postgres_paths, own_windows_process_tree, private_directory, state_lock,
)
from scripts.harness.remote_folder_bridge import BRIDGE_PROBE, create_bridge
from scripts.harness.local_personal_session import LoopbackPersonalSession, mint_pairing_code

_HOST = "127.0.0.1"
_DB_USER = "dara_owner"
_BROWSER_SESSION = "/api/harness/me/browser-session"
_BROWSER_PAIR_CODE = "/api/harness/me/browser-pairing/code"
_API_PREFIX = "/api/harness"
_DEVICE_ONLY = re.compile(
    r"/(?:personal-device|device/v1|me/(?:devices|local-[^/]+)|"
    r"projects/(?:open-local-folder|[^/]+/(?:local-[^/]+|workspaces|table-syncs)))"
    r"(?:/|$)"
)
_MODIFY = {"POST", "PUT", "PATCH", "DELETE"}


def _phase(folder: Path, phase: str):
    # Only fixed phase codes go to the shell or diagnostic file.
    print("DARA_DESKTOP_PHASE " + phase, flush=True)
    try:
        (folder / "last-startup.txt").write_text(phase + "\n", encoding="ascii")
    except OSError:
        pass


def _listener():
    source = socket.socket()
    if os.name == "nt":
        source.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
    source.bind((_HOST, 0))
    return source


def _origin(listener):
    return f"http://{_HOST}:{listener.getsockname()[1]}"


async def _watch_shell(stop):
    descriptor = sys.stdin.fileno()
    if os.name == "nt":
        from ctypes import wintypes
        from msvcrt import get_osfhandle

        pipe = get_osfhandle(descriptor)
        peek = ctypes.WinDLL("kernel32", use_last_error=True).PeekNamedPipe
        peek.argtypes = (wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD, ctypes.c_void_p,
                         ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p)
        peek.restype = wintypes.BOOL
        available = wintypes.DWORD()
        while peek(pipe, None, 0, None, ctypes.byref(available), None) and not available.value:
            await asyncio.sleep(0.1)
        stop.set()
    else:
        loop = asyncio.get_running_loop()
        loop.add_reader(descriptor, stop.set)
        try:
            await stop.wait()
        finally:
            loop.remove_reader(descriptor)


async def _native(bin_dir: Path, command, *args):
    executable = bin_dir / (command + (".exe" if os.name == "nt" else ""))
    return await asyncio.create_subprocess_exec(
        str(executable), *map(str, args),
        cwd=bin_dir, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL, creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
    )


async def _native_checked(bin_dir: Path, command, *args, timeout):
    process = await _native(bin_dir, command, *args)
    try:
        if await asyncio.wait_for(process.wait(), timeout):
            raise RuntimeError("native database command failed")
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()


async def _init_database(bin_dir: Path, folder: Path, password: str):
    data = folder / "postgres"
    if data.exists() or data.is_symlink():
        private_directory(data)
        if (data / "PG_VERSION").read_text(encoding="ascii").strip() != "16":
            raise ValueError("unexpected database version")
        return data
    with TemporaryDirectory(dir=folder, prefix=".initdb-") as temp:
        root = Path(temp)
        pw_file = root / "password"
        with os.fdopen(os.open(pw_file, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "w") as stream:
            stream.write(password + "\n")
        staged = root / "data"
        await _native_checked(
            bin_dir, "initdb", "-D", staged, "--username", _DB_USER, "--auth=scram-sha-256",
            "--pwfile", pw_file, "--encoding=UTF8", "--locale=C", timeout=60,
        )
        staged.rename(data)
    return data


@asynccontextmanager
async def _database(bin_dir: Path, folder: Path, password: str, stop: asyncio.Event):
    data = await _init_database(bin_dir, folder, password)
    # PostgreSQL binds its own socket. Bind briefly to discover an ephemeral
    # port, and verify this specific cluster with its random SCRAM credential.
    with _listener() as reservation:
        port = reservation.getsockname()[1]
    dsn = f"postgresql://{_DB_USER}:{password}@{_HOST}:{port}/postgres"
    arguments = ["-D", data, "-h", _HOST, "-p", port, "-c", "log_min_messages=panic"]
    if sys.platform == "darwin":
        # The desktop uses only loopback TCP. Avoid a socket in macOS's shared /tmp.
        arguments.extend(("-c", "unix_socket_directories="))
    postgres = await _native(bin_dir, "postgres", *arguments)
    try:
        async with asyncio.timeout(30):
            while not stop.is_set():
                if postgres.returncode is not None:
                    raise RuntimeError("database exited during startup")
                try:
                    connection = await asyncpg.connect(dsn, timeout=1)
                except (OSError, TimeoutError, asyncpg.CannotConnectNowError):
                    await asyncio.sleep(0.1)
                    continue
                await connection.close()
                break
        yield dsn, postgres
    finally:
        if postgres.returncode is None:
            try:
                await _native_checked(bin_dir, "pg_ctl", "stop", "-D", data, "-m", "fast", "-w", "-t", 10,
                                      timeout=12)
            finally:
                try:
                    await asyncio.wait_for(postgres.wait(), 2)
                except TimeoutError:
                    try:
                        postgres.kill()
                    except ProcessLookupError:
                        pass
                    await postgres.wait()


def _spec(owner, token, version_root):
    scope = owner.scope_id
    features = dict.fromkeys((
        "local_devices", "workspace_evidence", "workspace_wait", "table_sync", "device_fixed_jobs",
        "workspace_pages", "workspace_multi_source", "dialogue_recovery", "device_export", "device_revision",
    ), True)
    # Uploads, data tools and verification must be able to see their managed
    # version volume. Local source folders remain behind their device grants.
    grants = {role.value: {"paths": [str(version_root)]} for role in AgentRole}
    return {"tokens": [{"scope_id": scope, "actor_id": owner.actor_id, "sha256": token_digest(token),
                        "personal_feishu": True}],
            "disabled_tools": ["feishu.send_message"],
            "users": {scope: grants},
            "features": {scope: features}}


async def _register_folder(scope, receive, lab):
    request = Request(scope, receive)
    try:
        length = int(request.headers.get("content-length", "0"))
        if (not 0 < length <= 8192 or request.headers.get("content-type") != "application/json"
                or "transfer-encoding" in request.headers):
            raise ValueError
        data = await request.json()
        if (not isinstance(data, dict) or set(data) != {"purpose", "path"}
                or not all(isinstance(v, str) for v in data.values())):
            raise ValueError
        return JSONResponse(lab.grant(**data), headers={"Cache-Control": "no-store"})
    except (OSError, TypeError, ValueError, HarnessError, RuntimeError, RecursionError):
        return Response(status_code=400)


def _managed_browser(app, api, token: str, origin: str, browser_db, evaluations=None, site=None):
    """Share the account with an explicitly paired browser, through the API alone."""
    authorization = ("Bearer " + token).encode("ascii")
    expected_host = origin.removeprefix("http://")

    async def browser_api(scope, receive, send):
        if _DEVICE_ONLY.match(scope["path"]):
            await Response(status_code=404)(scope, receive, send)
        else:
            await api(scope | {"dara.desktop_browser": True}, receive, send)

    session = None if site else LoopbackPersonalSession(
        browser_api, browser_api, token, browser_db, expected_host, browser_can_mint=False)

    async def guard(scope, receive, send):
        path = scope.get("path", "")
        if scope["type"] != "http":
            await app(scope, receive, send)
            return
        headers = Headers(scope=scope)
        client = scope.get("client")
        if (headers.getlist("host") != [expected_host] or client is None or client[0] != _HOST):
            await Response(status_code=404)(scope, receive, send)
            return
        supplied = headers.getlist("authorization")
        authorized = len(supplied) == 1 and hmac.compare_digest(supplied[0].encode("latin-1"), authorization)
        if path == "/_dara/evaluation-folder":
            if (evaluations is None or not authorized or scope["method"] != "POST"
                    or headers.getlist("origin") != [origin] or scope.get("query_string")
                    or "cookie" in headers or any(key.startswith("sec-fetch-") for key in headers)
                    or site and not await site.active()):
                response = Response(status_code=403)
            else:
                response = await _register_folder(scope, receive, evaluations)
            await response(scope, receive, send)
            return
        if not path.startswith(_API_PREFIX + "/"):
            device_alias = path == "/personal-device" or path.startswith("/personal-device/")
            # The bridge verifies this in-process challenge with its own secret.
            if device_alias and (scope["method"], path) != BRIDGE_PROBE:
                await Response(status_code=404)(scope, receive, send)
            else:
                await app(scope, receive, send)
            return
        if not supplied:
            if site:
                await site.browser(path, scope, receive, send)
                return
            if scope["method"] in _MODIFY and headers.getlist("origin") != [origin]:
                await Response(status_code=403)(scope, receive, send)
                return
            stripped_path = path.removeprefix(_API_PREFIX)
            await session(scope | {"path": stripped_path, "raw_path": stripped_path.encode("utf-8"),
                                   "root_path": ""}, receive, send)
            return
        if not authorized or (scope["method"] in _MODIFY and headers.getlist("origin") != [origin]):
            await Response(status_code=401)(scope, receive, send)
            return
        if site and await site.handle(path, scope, receive, send):
            return
        if evaluations and path == _API_PREFIX + "/research/evaluations/workbench":
            stripped_path = path.removeprefix(_API_PREFIX)
            await api(scope | {"dara.desktop_eval": True, "path": stripped_path,
                               "raw_path": stripped_path.encode("utf-8"), "root_path": ""}, receive, send)
            return
        result = None
        if path == _BROWSER_SESSION and scope["method"] in {"GET", "DELETE"}:
            result = {"available": True, "remembered": scope["method"] == "GET"}
        elif path == _BROWSER_PAIR_CODE and scope["method"] == "POST":
            result = {"code": mint_pairing_code(browser_db)}
        if result is not None:
            await JSONResponse(result, headers={"Cache-Control": "no-store"})(scope, receive, send)
            return
        if site:
            scope = site.authorize(scope)
        await app(scope, receive, send)

    return guard


class _ManagedServer(uvicorn.Server):
    # Two ASGI servers share the supervisor's explicit stdin/termination lifecycle.
    capture_signals = staticmethod(nullcontext)


def _server(app):
    return _ManagedServer(uvicorn.Config(
        app, access_log=False, proxy_headers=False, log_level="critical", timeout_graceful_shutdown=3,
    ))


async def _running(dsn, postgres, folder, web_dist, identity, token, nonce, stop, evaluation_key=None):
    owner = identity.owner
    config = HarnessConfig(
        database_dsn=dsn, artifact_root=folder / "artifacts", data_version_root=folder / "versions",
        actor_model_key=identity.model_key, remote_local_folders=True, planned_workspace_tasks=True,
        project_methods=True, project_report_updates=True, feishu_auto_dispatch=False, feishu_personal_schedules=True,
        feishu_private_inbound=True,
    )
    spec = _spec(owner, token, config.data_version_root)
    os.environ.setdefault("DARAOS_HARNESS_VISION_ENABLED", "1")
    system = build_system(config, _PersonalOnly(), policy_spec=spec)
    system.runner.personal_model_owner = owner
    evaluations = system.research_evaluations
    profile = product_profile(config, evaluations.features.get(owner.scope_id))
    lab = DesktopEvaluations(owner, folder / "evaluations", system.personal_models,
                             features=profile, environment_key=evaluation_key)
    evaluations.local = lab
    lanes = [RunLane.FOREGROUND, RunLane.BACKGROUND]
    auth = TokenAuth(spec["tokens"])

    with _listener() as api_socket, _listener() as bridge_socket:
        api_origin, bridge_origin = _origin(api_socket), _origin(bridge_socket)
        bridge = create_bridge(api_origin, owner, folder / "device", bridge_origin, web_dist)
        api = create_app(system, auth)
        api_server = _server(api)
        bridge_server = _server(_managed_browser(bridge, api, token, bridge_origin,
                                                 folder / "browser-sessions.sqlite", lab))
        async with system.lifespan():
            database_exit = asyncio.create_task(postgres.wait())
            services = {
                asyncio.create_task(api_server.serve(sockets=[api_socket])),
                asyncio.create_task(bridge_server.serve(sockets=[bridge_socket])),
                asyncio.create_task(system.worker(lanes=lanes).run_forever(stop=stop)),
                asyncio.create_task(system.scheduler.run_forever(stop=stop)),
                database_exit,
            }
            shutdown = asyncio.create_task(stop.wait())
            try:
                async with asyncio.timeout(20):
                    async with httpx.AsyncClient(trust_env=False, timeout=1) as probe:
                        while not stop.is_set():
                            if any(task.done() for task in services):
                                raise RuntimeError("desktop service exited before readiness")
                            if api_server.started and bridge_server.started:
                                try:
                                    health = await probe.get(api_origin + "/healthz")
                                    session = await probe.get(bridge_origin + _BROWSER_SESSION,
                                                              headers={"Authorization": "Bearer " + token})
                                    if health.status_code == 200 and session.status_code == 200:
                                        print("DARA_DESKTOP_READY " + json.dumps({
                                            "origin": bridge_origin, "nonce": nonce,
                                        }), flush=True)
                                        break
                                except httpx.HTTPError:
                                    pass
                            await asyncio.sleep(0.05)
                await asyncio.wait(services | {shutdown}, return_when=asyncio.FIRST_COMPLETED)
                if not stop.is_set():
                    raise RuntimeError("desktop service stopped")
            finally:
                stop.set()
                api_server.should_exit = bridge_server.should_exit = True
                shutdown.cancel()
                await lab.close()
                # Waiting on postgres must not delay its graceful shutdown below.
                database_exit.cancel()
                _, pending = await asyncio.wait(services | {shutdown}, timeout=6)
                for task in pending:
                    task.cancel()
                await asyncio.gather(*services, shutdown, return_exceptions=True)


async def _run(args, nonce, token):
    evaluation_key = take_model(os.environ)
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    if sys.platform == "darwin":
        # Electron normally closes stdin. Its fallback SIGTERM must also drain
        # the API and stop the bundled postmaster via the database context.
        loop.add_signal_handler(signal.SIGTERM, stop.set)
    watch_shell = asyncio.create_task(_watch_shell(stop))
    folder = args.state_dir
    try:
        with state_lock(folder):
            _phase(folder, "state")
            if (folder / "desktop-site.json").exists():
                from scripts.harness.desktop_site import serve_shared
                _phase(folder, "services")
                await serve_shared(folder, args.web_dist, token, nonce, stop, evaluation_key)
                return
            identity = LocalIdentity.load(folder)
            for child in ("versions", "artifacts", "device"):
                private_directory(folder / child)
            _phase(folder, "database")
            try:
                with native_postgres_paths(args.postgres_dir, folder) as (pg, database_state):
                    async with _database(pg / "bin", database_state, identity.database_password, stop) as (dsn, postgres):
                        if stop.is_set():
                            return
                        _phase(folder, "migration")
                        async with asyncio.timeout(45):
                            await upgrade(dsn)
                        if stop.is_set():
                            return
                        _phase(folder, "services")
                        await _running(dsn, postgres, folder, args.web_dist, identity, token, nonce, stop, evaluation_key)
            except NativePathUnavailable:
                _phase(folder, "database_path")
                raise
    finally:
        watch_shell.cancel()
        await asyncio.gather(watch_shell, return_exceptions=True)
        if sys.platform == "darwin":
            loop.remove_signal_handler(signal.SIGTERM)


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--postgres-dir", required=True, type=Path)
    parser.add_argument("--state-dir", required=True, type=Path)
    parser.add_argument("--web-dist", required=True, type=Path)
    args = parser.parse_args()
    token = os.environ.pop("DARA_DESKTOP_SESSION_TOKEN", "")
    nonce = os.environ.pop("DARA_DESKTOP_READY_NONCE", "")
    if (not re.fullmatch(r"[0-9a-f]{64}", token) or not re.fullmatch(r"[a-f0-9-]{36}", nonce)
            or not all(p.is_absolute() for p in (args.postgres_dir, args.state_dir, args.web_dist))):
        return 2
    # Runtime output is limited to the readiness proof and non-sensitive phases.
    logging.disable(logging.CRITICAL)
    # In managed mode these routes remain subject to explicit project and per-operation approval.
    if os.name == "nt":
        for suffix in ("WRITES", "MOVES", "RECYCLE", "REVISIONS", "REPORT_EXPORTS"):
            os.environ["DARA_ENABLE_LOCAL_FOLDER_" + suffix] = "1"
    os.environ["DARAOS_HARNESS_ORDER_REFUNDS"] = "1"
    try:
        own_windows_process_tree()
        asyncio.run(_run(args, nonce, token))
    except (Exception, KeyboardInterrupt):
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
