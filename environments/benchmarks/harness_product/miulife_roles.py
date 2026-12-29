"""Provider boundary for the pinned MiuLife user and judge processes."""

from contextlib import contextmanager
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import secrets
from threading import Lock, Thread
from time import monotonic
from urllib.parse import urlsplit

import httpx

from harness.contracts import ModelNativeUsage
from harness.evaluation_profile import solver_relay
from . import paper_deepseek, paper_penguin
from .paper_models import ModelMismatch, checked_model
from .product import FORMAL_EFFORT, FORMAL_MODEL

UPSTREAM_ROLE_MODEL = "gpt-6.2-sol"
UPSTREAM_URL = "https://api.openai.com/v1"
ROLE_MODELS = {"upstream_default": UPSTREAM_ROLE_MODEL, "same_model_low": FORMAL_MODEL,
               paper_deepseek.VARIANT: paper_deepseek.MODEL}
MAX_BODY = 2 * 1024 * 1024
_NATIVE_WAIT = 180  # Per-vote AbortSignal in the pinned eval/llm.ts.


@dataclass(frozen=True)
class RoleEndpoint:
    base_url: str
    api_key: str = field(default="", repr=False)

    def validate(self, variant):
        if variant == paper_deepseek.VARIANT:
            if self.api_key and self.base_url == paper_deepseek.BASE and FORMAL_EFFORT == "low":
                return
            raise ValueError("DeepSeek requires the fixed role endpoint")
        if variant == "upstream_default" and self.api_key and self.base_url == paper_penguin.BASE:
            return
        if variant == "same_model_low" and self.api_key and self.base_url and self.base_url == solver_relay():
            return
        if variant in ROLE_MODELS and self.base_url == UPSTREAM_URL and self.api_key:
            return
        url = urlsplit(self.base_url)
        if (variant == "loopback_test" and not self.api_key and url.scheme == "http"
                and url.hostname in {"127.0.0.1", "::1"} and url.port
                and url.path.rstrip("/") == "/v1" and url.username is None
                and not url.query and not url.fragment):
            return
        raise ValueError("MiuLife requires an authorized Chat Completions role endpoint")


class RoleBudget:
    def __init__(self, maximum, judge_reserve, *, used=None, attempt_log=None):
        if (type(maximum) is not int or maximum < 1 or type(judge_reserve) is not int
                or not 0 <= judge_reserve < maximum):
            raise ValueError("invalid MiuLife model budget")
        counts = dict.fromkeys(("agent", "user", "judge"), 0) if used is None else used.copy()
        if (counts.keys() != {"agent", "user", "judge"}
                or any(type(n) is not int or n < 0 for n in counts.values())
                or counts["judge"] or counts["agent"] + counts["user"] > maximum - judge_reserve):
            raise ValueError("invalid MiuLife submission usage")
        self.maximum = maximum
        self.judge_reserve = judge_reserve
        self.agent_calls = lambda: counts["agent"]
        self.user = counts["user"]
        self.judge = 0
        self.denied = False
        self.attempt_log = attempt_log
        self.measurements = []
        self.model_mismatch = False
        self._lock = Lock()

    def evidence(self):
        with self._lock:
            counts = {"agent": self.agent_calls(), "user": self.user, "judge": self.judge}
            return {"model_calls": sum(counts.values()), "model_calls_by_role": counts,
                    "native_measurements": list(self.measurements),
                    "max_model_calls": self.maximum, "judge_reserve": self.judge_reserve}

    def measure(self, role, response, receipt):
        raw = response.get("usage") if isinstance(response, dict) else None
        usage = ModelNativeUsage.from_report("openai_chat", raw if isinstance(raw, dict) else None)
        with self._lock:
            self.measurements.append({"role": role, "native_usage": usage.model_dump(mode="json"),
                                      "model_receipt": receipt})

    @property
    def solve_limit(self):
        return self.maximum - self.judge_reserve

    def take(self, role):
        with self._lock:
            if self.model_mismatch:
                return False
            total = self.agent_calls() + self.user + self.judge
            if total >= (self.solve_limit if role == "user" else self.maximum):
                self.denied = True
                return False
            if self.attempt_log is not None:
                with self.attempt_log.open("ab") as stream:
                    stream.write(role.encode("ascii") + b"\n")
            if role == "user":
                self.user += 1
            else:
                self.judge += 1
            return True


@dataclass(frozen=True)
class NativeProcessRole:
    url: str
    token: str = field(repr=False)
    model: str
    host_timeout: int = 90

    def environment(self, operation):
        return {"PA_LLM": "openai", "PA_LLM_PARALLEL": "1", "PA_LLM_BASE_URL": self.url, "PA_LLM_API_KEY": self.token,
                "PA_LLM_EFFORT": FORMAL_EFFORT, ("PA_SIM" if operation == "say" else "PA_JUDGE"): self.model}


@contextmanager
def native_role(endpoint, variant, role, budget):
    """Count every native outbound attempt, including each vote and retry."""
    if role not in {"user", "judge"}:
        raise ValueError("unknown MiuLife role")
    endpoint.validate(variant)
    model = ROLE_MODELS.get(variant, UPSTREAM_ROLE_MODEL)
    token = secrets.token_urlsafe()
    failed = False

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass  # The private case facts and grading requests never enter logs.

        def respond(self, status, value):
            body = json.dumps(value).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            nonlocal failed
            started = monotonic()
            allowed = (self.path == "/v1/chat/completions"
                       and self.headers.get("Authorization") == f"Bearer {token}")
            # On Windows, closing with an unread POST body can reset the connection
            # before the client receives the refusal. Never decode or forward it.
            raw = None
            try:
                size = int(self.headers["Content-Length"])
                if 0 < size <= MAX_BODY:
                    self.connection.settimeout(5)
                    raw = self.rfile.read(size)
            except (TypeError, ValueError, OSError):
                raw = None
            if not allowed:
                return self.respond(403, {"error": {"message": "role route refused"}})
            try:
                request = json.loads(raw)
                if (not isinstance(request, dict) or request.get("model") != model
                        or request.get("reasoning_effort") != FORMAL_EFFORT):
                    raise ValueError
            except (TypeError, ValueError):
                return self.respond(400, {"error": {"message": "invalid native role request"}})
            # The upstream CLI polls again after errors. A failed or uncertain
            # outbound call must never be sent a second time.
            if failed or not budget.take(role):
                return self.respond(429, {"error": {"message": "shared MiuLife model budget exhausted"}})
            value = receipt = None
            failed = True
            try:
                headers = {"Authorization": f"Bearer {endpoint.api_key}"} if endpoint.api_key else {}
                if endpoint.base_url == paper_deepseek.BASE:
                    value = paper_deepseek.role_reply(client, endpoint.api_key, model, request["messages"], FORMAL_EFFORT)
                elif endpoint.base_url == paper_penguin.BASE:
                    value = paper_penguin.role_reply(client, endpoint.api_key, model, request["messages"], FORMAL_EFFORT)
                else:
                    response = client.post(endpoint.base_url.rstrip("/") + "/chat/completions",
                                           json=request, headers=headers)
                    response.raise_for_status()
                    value = response.json()
                    value["model_receipt"] = checked_model(model, value)
                receipt = value.pop("model_receipt")
            except ModelMismatch as exc:
                receipt = exc.receipt
                budget.model_mismatch = True
                return self.respond(502, {"error": {"message": "unconfirmed role model"}})
            except (ValueError, KeyError, IndexError, TypeError, httpx.HTTPError):
                return self.respond(502, {"error": {"message": "configured native role service failed"}})
            finally:
                budget.measure(role, value, receipt)
            # Keep the failure latch set if the native client has already given
            # up, or the reply cannot be delivered. A CLI poll must not replay it.
            if monotonic() - started >= _NATIVE_WAIT:
                return self.respond(504, {"error": {"message": "native vote window expired"}})
            try:
                self.respond(200, value)
            except OSError:
                return
            failed = False

    with httpx.Client(timeout=55, trust_env=endpoint.base_url == paper_penguin.BASE, follow_redirects=False) as client:
        with HTTPServer(("127.0.0.1", 0), Handler) as server:
            thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
            thread.start()
            try:
                # say runs three votes. score may run all remaining votes serially.
                # Extend only the host process wait; no tool, vote or simulation budget changes.
                votes = 3 if role == "user" else budget.maximum - budget.agent_calls() - budget.user
                yield NativeProcessRole(f"http://127.0.0.1:{server.server_port}/v1", token, model,
                                        host_timeout=90 + _NATIVE_WAIT * votes)
            finally:
                server.shutdown()
                thread.join()
