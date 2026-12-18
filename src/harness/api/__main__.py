"""``python -m harness.api`` -- serve the harness HTTP API.

    python -m harness.api --host 127.0.0.1 --port 8090
    python -m harness.api --with-worker --model-config model.yaml

Settings come from ``DARAOS_HARNESS_*`` (config.py); API callers and their
scopes come from ``tokens`` in the permissions file
(``DARAOS_HARNESS_POLICY_FILE``). With no tokens configured every request is
401, so the API is closed by default.

Set ``DARAOS_HARNESS_DATABASE_DSN`` to share tasks with a separate worker.
Without it tasks live in this process's memory; ``--with-worker`` starts
a worker alongside the server (needs ``--model-config`` or ``--scripted``).
Both processes need the same absolute artifact root and input paths.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import logging
import os
import sys

from ..app import build_system, load_policy_file
from ..config import HarnessConfig
from ..contracts import RunLane
from .app import create_app
from .auth import TokenAuth
from .feishu_login import configured_login

from ..tools.transform_transfer import serve_private

log = logging.getLogger("harness.api")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m harness.api", description=__doc__.splitlines()[0])
    parser.add_argument("--host", default="127.0.0.1", help="bind address (default 127.0.0.1, local only)")
    parser.add_argument("--port", type=int, default=8090)
    parser.add_argument("--with-worker", action="store_true", help="run a worker in this process")
    parser.add_argument("--with-scheduler", action="store_true", help="run the scheduler beside the local worker")
    parser.add_argument("--lanes", nargs="+", default=["foreground", "background"], choices=["foreground", "background"])
    parser.add_argument("--model-config", metavar="YAML", help="ModelConfig fields, for --with-worker")
    parser.add_argument("--scripted", metavar="JSON", help="scripted steps instead of a model, for --with-worker")
    parser.add_argument("-v", "--verbose", action="store_true")
    args = parser.parse_args(argv)
    if args.with_scheduler and not args.with_worker:
        parser.error("--with-scheduler requires --with-worker")
    logging.basicConfig(level=logging.INFO if args.verbose else logging.WARNING, format="%(levelname)s %(name)s: %(message)s")

    import uvicorn

    from ..worker import _model

    config = HarnessConfig.from_env()
    spec = load_policy_file(config.policy_file)
    auth = TokenAuth(spec.get("tokens") or [])
    if not len(auth):
        log.warning("no API tokens in the permissions file: every request will be refused (401)")
    if args.with_worker and not (args.model_config or args.scripted or config.actor_model_key):
        parser.error("--with-worker needs --model-config, --scripted or configured personal models")
    model = (_model(args) if args.model_config or args.scripted else _PersonalOnly()) if args.with_worker else _NoModel()
    system = build_system(config, model, policy_spec=spec)

    @contextlib.asynccontextmanager
    async def lifespan(_app):
        async with system.lifespan(), serve_private(system.transform):
            if not args.with_worker:
                yield
                return
            worker = system.worker(lanes=[RunLane(l) for l in args.lanes])
            stop = asyncio.Event()
            running = asyncio.create_task(worker.run_forever(stop=stop))
            scheduler = asyncio.create_task(system.scheduler.run_forever(stop=stop)) if args.with_scheduler else None
            try:
                yield
            finally:
                stop.set()
                await running
                if scheduler:
                    await scheduler

    login = configured_login()
    if digest := os.getenv("DARAOS_LOGIN_DESKTOP_DIGEST"):
        from .desktop_login import DesktopAuth, DesktopLogin
        if not login or len(login.bindings) != 1 or args.host != "127.0.0.1" or not config.remote_local_folders:
            raise ValueError("desktop sign-in requires a local Feishu site with the remote folder bridge")
        owner, = login.bindings.values()
        login.desktop = DesktopLogin(login, owner, digest)
        auth = DesktopAuth(spec.get("tokens") or [], login.desktop)
    app = create_app(system, auth, lifespan=lifespan, web_login=login)

    uvicorn.run(app, host=args.host, port=args.port, access_log=login is None, log_level="info" if args.verbose else "warning")
    return 0


class _NoModel:
    """Model for an API-only process: it never runs tasks."""

    model = "none"
    # The operator declares the separate worker pool vision-capable via the deployment flag.
    supports_images = True

    async def next_step(self, *args, **kwargs):  # pragma: no cover - never called without a worker
        raise RuntimeError("this process runs no worker")


class _PersonalOnly:
    model = "unconfigured"
    supports_images = False

    async def next_step(self, context, *, max_output_tokens=None):
        from ..runtime.models.base import ModelError

        raise ModelError("当前任务没有可用的模型，请在设置中配置个人对话模型或联系管理员。", retryable=False)


if __name__ == "__main__":
    sys.exit(main())
