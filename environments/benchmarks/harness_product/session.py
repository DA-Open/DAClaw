"""Launch the product in isolation. Fixtures and grading stay outside the application."""
from contextlib import asynccontextmanager
from pathlib import Path
import secrets

import httpx

from harness.api.app import create_app
from harness.api.auth import TokenAuth, token_digest
from harness.app import build_system
from harness.config import HarnessConfig
from harness.evaluation_profile import isolated_profile

SCOPE = "harness-product-bench"
ACTOR = "fixture-owner"


@asynccontextmanager
async def product_session(root: Path, model, *, limits=None, clock=None):
    if not root.is_dir() or root.resolve() != root or any(root.iterdir()):
        raise ValueError("expected an empty isolated runtime directory")
    profile = isolated_profile()
    config = HarnessConfig(
        **profile.config_options(),
        artifact_root=root / "artifacts", data_version_root=root / "versions",
        model_call_measurement=True, max_attempts=1,
        feishu_app_id_env="DARA_BENCH_UNUSED_FEISHU_ID",
        feishu_app_secret_env="DARA_BENCH_UNUSED_FEISHU_SECRET",
        **({"default_limits": limits} if limits is not None else {}),
    )
    token = secrets.token_urlsafe(24)
    account = {"scope_id": SCOPE, "actor_id": ACTOR, "sha256": token_digest(token)}
    policy = {
        "users": {SCOPE: {role: {"paths": [str(root)]} for role in ("main", "proactive")}},
        "disabled_tools": ["feishu.send_message", "public.search_web", "public.search_papers", "public.read_page"],
        "features": {SCOPE: profile.flags},
        "tokens": [account],
    }
    if getattr(model, "workspace_actions", False):
        # External workspace actions are dispatched from verified replies. Keep
        # submit_result available, but do not offer unrelated personal lookups.
        policy["disabled_tools"].extend([
            "dialogue.search_history", "dialogue.read_history", "dialogue.search_facts",
            "dialogue.read_fact", "dialogue.read_preference",
        ])
    system = build_system(config, model, policy_spec=policy, **({"clock": clock} if clock else {}))
    system.scheduler.research_evaluations = None  # Never launch another benchmark inside a case.
    app = create_app(system, TokenAuth([account]))
    routes = []

    async def observe(scope, receive, send):
        # Retain only successful route templates, never URLs, bearer tokens or payloads.
        async def record(message):
            if message["type"] == "http.response.start" and 200 <= message["status"] < 300:
                route = scope.get("route")
                if route is not None:
                    routes.append(f"{scope['method']} {route.path}")
            await send(message)

        await app(scope, receive, record)

    async with system.lifespan(), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=observe), base_url="http://product-benchmark.invalid",
        headers={"Authorization": f"Bearer {token}"}, trust_env=False,
    ) as api:
        yield system, api, routes
