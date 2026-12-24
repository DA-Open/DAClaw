"""Send an unlabelled case through authenticated Harness API and Workers."""
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
import ipaddress
import json
import os
import re
import time
from urllib.parse import urlsplit

import httpx
from openai import AsyncOpenAI

from harness.contracts import EventType, Limits
from harness.evaluation_profile import isolated_profile, solver_relay, solver_settings
from harness.runtime.models import ScriptedModelAdapter, create_adapter
from harness.runtime.models.base import ModelError
from harness.runtime.models.config import ModelConfig
from harness.runtime.models.openai_chat import OpenAIChatAdapter

from . import demo
from .session import ACTOR as ACTOR, SCOPE, product_session


LIMIT_TOOLS = 24
LIMIT_SECONDS = 90
LIMIT_TOKENS = 24_000

_attempt_log = ContextVar("formal_attempt_log", default=None)


@contextmanager
def track_attempts(out):
    """One solve can use several roles. Persist only request hashes across interruptions."""
    with (out / "attempts.txt").open("x", encoding="ascii", buffering=1) as stream:
        token = _attempt_log.set(stream)
        try:
            yield
        finally:
            _attempt_log.reset(token)


def digest(body):
    return sha256(body).hexdigest()


def loopback_url(value):
    parts = urlsplit(value)
    if (parts.scheme not in {"http", "https"} or not parts.hostname or
            parts.username is not None or parts.password is not None or parts.query or parts.fragment):
        raise ValueError("use a plain loopback HTTP(S) model base URL")
    try:
        allowed = ipaddress.ip_address(parts.hostname).is_loopback
    except ValueError:
        allowed = False
    if not allowed:
        raise ValueError("only a numeric loopback model address is allowed")
    if parts.port is None:
        raise ValueError("choose the model server's explicit loopback port")
    return value


class RecordingModel:
    """Bound the whole case across stages and capture what reached the adapter."""

    def __init__(self, adapter, cap, canaries):
        self.adapter = adapter
        self.cap = cap
        self.calls = []
        self.canaries = canaries
        self.workspace_actions = False

    def __getattr__(self, name):
        return getattr(self.adapter, name)

    async def next_step(self, context, *, max_output_tokens=None):
        if len(self.calls) >= self.cap:
            raise ModelError("benchmark case call cap reached")
        encoded = context.model_dump_json()
        leaked = any(canary in encoded for canary in self.canaries)
        record = {
            "sha256": digest(encoded.encode()), "roles": [message["role"] for message in context.messages],
            "tools": [spec.name for spec in context.tool_specs], "blocked_fixture_label": leaked,
        }
        self.calls.append(record)
        if leaked:
            raise ModelError("benchmark labels must not reach model input")
        if (stream := _attempt_log.get()) is not None:
            stream.write(record["sha256"] + "\n")
        try:
            step = await self.adapter.next_step(context, max_output_tokens=max_output_tokens)
        except ModelError as exc:
            record["retryable_error"] = exc.retryable
            record["http_status"] = exc.status_code
            if exc.usage and max_output_tokens and exc.usage.output_tokens >= max_output_tokens:
                record["output_limit_reached"] = True
            if exc.status_code == 429 and any(code in str(exc) for code in (
                    "insufficient_quota", "credit_balance_exhausted")):
                record["provider_failure"] = "insufficient_quota"
            raise
        if step.message and (native := step.message.get("native")):
            record["finish_reason"] = native.get("finish_reason")
        if step.candidate is not None:
            record["candidate_summary_sha256"] = digest(step.candidate.summary.encode())
            if step.candidate.evidence_refs:
                record["evidence_kinds"] = ["action" if ref.startswith("act_") else
                                            "lookup" if ref.startswith("memory:") else
                                            "artifact" if ref.startswith("art_") else "other"
                                            for ref in step.candidate.evidence_refs]
        return step


FORMAL_MODEL, FORMAL_EFFORT = solver_settings()


def selected_model():
    from . import paper_deepseek
    return paper_deepseek.MODEL if os.getenv("DARA_EVAL_FORMAL_KEY_ENV") == paper_deepseek.KEY else FORMAL_MODEL


def formal_config():
    # Same explicit choice as the managed runner. Never switch accounts on failure.
    key_env = os.environ.get("DARA_EVAL_FORMAL_KEY_ENV", "OPENAI_API_KEY")
    from . import paper_deepseek, paper_penguin
    if key_env == paper_deepseek.KEY:
        if solver_relay() or FORMAL_EFFORT != "low" or os.getenv("OPENAI_BASE_URL"):
            raise ValueError("DeepSeek evaluation requires its fixed effort and endpoint")
        return ModelConfig(provider="deepseek", base_url=paper_deepseek.BASE, api_key_env=key_env,
                           model=paper_deepseek.MODEL, timeout_sec=120, max_output_tokens=4096,
                           max_retries=0, reasoning_effort="low").resolved()
    if key_env == paper_penguin.KEY:
        if solver_relay() or (FORMAL_MODEL, FORMAL_EFFORT) != (paper_penguin.MODEL, "low"):
            raise ValueError("Penguin evaluation requires its fixed model and endpoint")
        return ModelConfig(provider="custom", protocol="openai_responses", base_url=paper_penguin.BASE,
                           api_key_env=key_env, model=FORMAL_MODEL, timeout_sec=120,
                           max_output_tokens=4096, max_retries=0, reasoning_effort=FORMAL_EFFORT).resolved()
    if key_env not in {"OPENAI_API_KEY", "OPENAI_OFFICIAL_KEY"}:
        raise ValueError("unsupported formal GPT credential selection")
    relay = solver_relay()
    return ModelConfig(provider="custom" if relay else "openai", base_url=relay,
                       api_key_env=key_env, model=FORMAL_MODEL, timeout_sec=60,
                       max_output_tokens=4096, max_retries=0, reasoning_effort=FORMAL_EFFORT).resolved()


@asynccontextmanager
async def model_for(url, name, limit, fixture, *, formal_gpt=False):
    if formal_gpt:
        if fixture or url is not None or name != FORMAL_MODEL:
            raise ValueError("formal GPT requires a non-fixture case and the preset endpoint")
        # The Responses adapter instruments transport only when it owns the SDK.
        adapter = create_adapter(formal_config())
        try:
            yield RecordingModel(adapter, limit, ())
        finally:
            await adapter._client.close()
        return
    if url is None:
        yield RecordingModel(ScriptedModelAdapter(), limit, demo.CANARIES if fixture else ())
        return
    config = ModelConfig(provider="custom", model=name, base_url=loopback_url(url),
                         timeout_sec=20, max_output_tokens=1024, max_retries=0)
    http = httpx.AsyncClient(trust_env=False, follow_redirects=False)
    async with AsyncOpenAI(api_key="loopback-only", base_url=config.base_url, max_retries=0,
                           timeout=config.timeout_sec, http_client=http) as sdk:
        yield RecordingModel(OpenAIChatAdapter(config, client=sdk), limit, ())


def _check_receipt(check):
    """Keep diagnostic positions, never raw checker messages, data or column names."""
    row = {"id": check.id, "status": check.status.value, "evidence_refs": check.evidence_refs}
    if check.status.value != "failed" or check.id not in {"report_numbers", "result_schema", "query_evidence"}:
        return row
    text = check.detail or ""
    if check.id == "query_evidence":
        row["reason"] = "no_query_reference" if text == "the result cites no query evidence" else "invalid_query_evidence"
        return row
    if check.id == "result_schema":
        field = re.match(r"result does not match the pack schema at "
                         r"(evidence_refs|artifact_refs|summary|time_intent|memory_refs)(?=[:/])", text)
        row["reason"] = field[1] if field else "unclassified"
        return row
    problem = re.sub(r"^evidence\[\d{1,5}\]: ", "", text)
    for prefix, reason in (
        ("CSV output requires exactly one final result query", "csv_query_count"),
        ("CSV output columns must be ", "csv_columns"),
        ("CSV output is capped", "csv_truncated"),
        ("CSV output column ", "csv_blank"),
        ("CSV stack could not be verified", "csv_stack"),
        ("CSV append is unverified", "csv_append"),
    ):
        if problem.startswith(prefix):
            row["reason"] = reason
            return row
    code = re.search(
        r"\[(uncited_(?:number|percentage|derived_statistic):(?:ambiguous_cell|no_same_period_cell|no_matching_value)"
        r"|(?:number|percentage|derived_statistic)_value_mismatch|period_mismatch|invalid_reference"
        r"|percentage_scale|rounding_difference)\]", text)
    subcode = re.search(
        r"\[(misplaced_reference|spelled_out_quantity|answer_section|placeholder_binding|query_evidence_unavailable"
        r"|reference_column|reference_row|reference_period_column|non_numeric_cell)\]", text)
    if subcode:
        row["cause"] = subcode[1]
    location = re.match(r"(analysis Answer|summary|evidence\[\d{1,5}\]|report)(?=:| )", text)
    position = re.search(r"\bline (\d{1,7})(?:, column (\d{1,7}))?:", text)
    row["reason"] = code[1] if code else "unclassified"
    if location:
        row["location"] = location[1]
    if position:
        row["line"] = int(position[1])
        if position[2]:
            row["column"] = int(position[2])
    return row


async def record_task(api, system, report):
    trace = (await api.get(f"/tasks/{report.task_id}/trace")).raise_for_status().json()
    record = trace["task"]
    verifications = await system.repos.verifications.list_for_task(report.task_id)
    # Public traces omit native usage. Copy counters only from this isolated task.
    measurements = []
    for event in await system.repos.events.list(SCOPE, task_id=report.task_id, limit=1000):
        if event.type == EventType.MODEL_CALL:
            metrics = event.payload.get("measurement") or {}
            measurements.append({key: metrics.get(key) for key in ("native_usage", "native_usage_attribution")})
    relevant = {"model_call", "tool_action", "tool_refused", "verification_recorded"}
    steps = [{k: v for k, v in step.items() if k != "error"} for step in trace["steps"] if step["type"] in relevant]
    error = record["error"]
    return {
        "id": report.task_id, "status": record["status"], "result_ref": record["result_ref"],
        "error": {"code": error["code"], "retryable": error["retryable"]} if error else None,
        "requested_capability": record["capability_ref"],
        "effective_capability": system.policy.effective_capability(
            SCOPE, record["agent_role"], record["capability_ref"]),
        "model_measurements": measurements,
        "attempts": trace["attempts"], "usage": trace["usage"], "steps": steps,
        "verification": [{"status": v.status.value, "result_ref": v.result_ref,
                          "checks": [_check_receipt(ck) for ck in v.checks]} for v in verifications],
    }


def is_verified(task):
    return any(v["status"] == "passed" and v["result_ref"] == task["result_ref"]
               for v in task["verification"])


async def published_reply_text(api, messages_url, reply, result_ref, *, force_full=False):
    if not force_full and not reply.get("preview_truncated"):
        return reply.get("text")
    path = f"{messages_url}/{reply['id']}/artifacts/{result_ref}/view"
    if reply.get("full_text_url") != path:
        raise RuntimeError("missing owner-authorized full reply")
    response = (await api.get(path)).raise_for_status()
    if response.headers.get("content-type", "").split(";", 1)[0] != "text/plain":
        raise RuntimeError("expected a plain-text full reply")
    return response.content.decode("utf-8")


async def upload_sources(api, pid, files):
    for number, (name, body) in enumerate(files):
        await_request = await api.post(f"/foreground/projects/{pid}/uploads", params={"filename": name},
                                      content=body, headers={"Idempotency-Key": f"input-{number}",
                                                             "Content-Type": "application/octet-stream"})
        await_request.raise_for_status()
    items = (await api.get(f"/projects/{pid}/sources")).raise_for_status().json()["items"]
    # The project only contains the authorized, just-uploaded copies.
    if len(items) != len(files) or not all(item["available"] for item in items):
        raise RuntimeError("not all authorized inputs were admitted")
    return items


class ProductCase:
    def __init__(self, case, api, system, model, out, *, fixture):
        self.case = case
        self.api = api
        self.system = system
        self.worker = system.worker()
        self.model = model
        self.out = out
        self.fixture = fixture
        self.tasks = []

    def script(self, steps):
        if self.fixture:
            self.model.adapter = ScriptedModelAdapter(steps)

    async def perform(self, stage, task_id):
        start = time.monotonic()
        report = await self.worker.run_once()
        if report is None or report.task_id != task_id:
            raise RuntimeError("Worker did not claim the expected product task")
        evidence = await record_task(self.api, self.system, report)
        evidence["stage"] = stage
        evidence["seconds"] = round(time.monotonic() - start, 4)
        self.tasks.append(evidence)
        return evidence

    async def workflow(self, endpoint, sources):
        workflow_url = endpoint + "/data-workflows"
        post = await self.api.post(workflow_url, json={"analysis": self.case.question,
                                   "transform": self.case.transform, "source_ids": [row["id"] for row in sources]},
                                   headers={"Idempotency-Key": "case-workflow"})
        initial = post.raise_for_status().json()
        status_url = f"{workflow_url}/{initial['id']}"
        if self.fixture:
            self.script(demo.transform_steps(sources[0]["path"]))
        await self.perform("transform", initial["transform_task_id"])
        # The scheduler uses this same continuation handler.
        await self.system.dialogue.workflows.advance_ready()
        workflow = (await self.api.get(status_url)).raise_for_status().json()
        if workflow.get("analysis_task_id"):
            if self.fixture:
                event = await self.system.repos.subscriptions.event(SCOPE, workflow["version_event"])
                self.script(demo.analysis_steps(self.case, event.subject_ref, prepared=True))
            await self.perform("analysis", workflow["analysis_task_id"])
            workflow = (await self.api.get(status_url)).raise_for_status().json()
        return workflow

    async def turn(self, endpoint, sources, retries):
        mode = "text" if self.case.suite in {"longmemeval", "trial-text"} else "analysis"
        post = await self.api.post(endpoint + "/messages", headers={"Idempotency-Key": "case-turn"},
                                   json={"mode": mode, "text": self.case.message(),
                                         "source_ids": [row["id"] for row in sources]})
        published = post.raise_for_status().json()
        if self.fixture:
            self.script(demo.text_steps(self.case) if mode == "text"
                        else demo.analysis_steps(self.case, sources[0]["path"]))
        task = await self.perform(mode, published["task_id"])
        for attempt in range(retries):
            if any(c.get("provider_failure") == "insufficient_quota" for c in self.model.calls):
                break
            if not task["error"] or task["error"]["code"] != "model_error" or not task["error"]["retryable"]:
                break
            retry_url = f"{endpoint}/messages/{published['reply_id']}/retry"
            submitted = await self.api.post(retry_url, headers={"Idempotency-Key": f"case-retry-{attempt}"})
            published = submitted.raise_for_status().json()
            if self.fixture:
                self.script(demo.text_steps(self.case, retry=True) if mode == "text"
                            else demo.analysis_steps(self.case, sources[0]["path"]))
            task = await self.perform(mode, published["task_id"])
        return {"reply_id": published["reply_id"], "retry_count": len(self.tasks) - 1}

    async def deliver(self, endpoint, link):
        items = (await self.api.get(endpoint + "/messages")).raise_for_status().json()["items"]
        last = self.tasks[-1]
        replies = [item for item in items if item["kind"] == "assistant" and item.get("task_id") == last["id"]]
        reply = next((item for item in replies if item["id"] == link.get("reply_id")),
                     replies[0] if replies else None)
        receipt = {"id": reply["id"], "status": reply["status"]} if reply else None
        delivered = (reply is not None and reply["status"] == "succeeded" and last["status"] == "succeeded"
                     and is_verified(last) and (not self.case.transform or link["phase"] == "succeeded"))
        if not delivered:
            return receipt, None, None
        text = await published_reply_text(self.api, endpoint + "/messages", reply, last["result_ref"],
                                          force_full=self.case.suite == "dacomp-da")
        if not isinstance(text, str) or not text.strip():
            raise RuntimeError("missing published reply text")
        if self.case.suite in {"longmemeval", "trial-text"}:
            return receipt, None, text
        visible = text.encode("utf-8")
        self.out.joinpath("answer.txt").write_bytes(visible)
        receipt["visible_answer"] = {"file": "answer.txt", "sha256": digest(visible), "bytes": len(visible)}
        receipt["grain_review_flagged"] = any(
            check["id"] == "join_grain_review" and check["evidence_refs"]
            for verdict in last["verification"] if verdict["status"] == "passed"
            for check in verdict["checks"]
        )
        result = (await self.api.get(f"/artifacts/{last['result_ref']}")).raise_for_status()
        self.out.joinpath("report.md").write_bytes(result.content)
        if self.case.export_csv:
            from .data_delivery import TableExportUnavailable, export_table

            try:
                receipt["export"] = await export_table(self.api, last, self.out)
            except TableExportUnavailable as error:
                receipt["export"] = {"status": "unavailable", "reason": str(error)}
        return receipt, {"ref": last["result_ref"], "file": "report.md",
                         "sha256": digest(result.content), "bytes": len(result.content)}, None

    async def execute(self, retries):
        if self.case.suite == "dacomp-da":
            project = (await self.api.post("/projects", json={"name": "Isolated benchmark project"}))
            project_id = project.raise_for_status().json()["id"]
            sources = await upload_sources(self.api, project_id, self.case.data)
            conversation = {"project_id": project_id}
        else:
            project_id, sources = None, []
            conversation = {"title": "Isolated benchmark" if self.case.suite == "trial-text"
                            else "Isolated timestamped history case"}
        opened = (await self.api.post("/conversations", json=conversation)).raise_for_status().json()
        endpoint = f"/conversations/{opened['id']}"
        link = await self.workflow(endpoint, sources) if self.case.transform else await self.turn(endpoint, sources, retries)
        reply, report, hypothesis = await self.deliver(endpoint, link)
        return {"conversation_id": opened["id"], "project_id": project_id, "receipt": reply,
                "link": link, "report": report, "hypothesis": hypothesis}


async def run_case(case, out, *, max_calls, retries, url, model_name, formal_gpt=False,
                   token_budget=LIMIT_TOKENS, time_budget=LIMIT_SECONDS):
    started = time.monotonic()
    out.mkdir()
    input_hash, sources = case.fingerprint()
    evidence = {"product_profile": isolated_profile().model_dump(mode="json"),
                "input_sha256": input_hash, "sources": sources, "cost_usd": None,
                "cost_status": "provider billing unavailable",
                "track": {"longmemeval": "reference-text", "trial-text": "benchmark-text"}.get(
                    case.suite, "authorized-project-data")}
    if formal_gpt:
        evidence.update(model=FORMAL_MODEL, reasoning_effort=FORMAL_EFFORT,
                        credential_env=formal_config().api_key_env)
    limits = Limits(max_model_calls=max_calls, max_total_tokens=token_budget,
                    max_tool_calls=LIMIT_TOOLS, timeout_sec=time_budget)
    evidence["limits"] = limits.model_dump(mode="json")
    with TemporaryDirectory(prefix="runtime-", dir=out) as directory:
        root = Path(directory).resolve()
        fixture = url is None and not formal_gpt
        async with model_for(url, model_name, max_calls, fixture, formal_gpt=formal_gpt) as model:
            async with product_session(root, model, limits=limits) as (system, api, routes):
                evidence["product_routes"] = routes
                runner = ProductCase(case, api, system, model, out, fixture=fixture)
                try:
                    evidence.update(await runner.execute(retries))
                except Exception as exc:
                    evidence["runner_error"] = type(exc).__name__
                    if isinstance(exc, httpx.HTTPStatusError):
                        evidence["runner_http_status"] = exc.response.status_code
                evidence["tasks"] = runner.tasks
                evidence["model_inputs"] = model.calls
    steps = [step for task in evidence["tasks"] for step in task["steps"]]
    refused = sum(step["type"] == "tool_refused" or
                  (step["type"] == "tool_action" and step.get("status") == "denied") for step in steps)
    evidence.update({
        "adapter_calls": len(evidence["model_inputs"]),
        "model_events": sum(step["type"] == "model_call" for step in steps),
        "tool_actions": sum(step["type"] == "tool_action" for step in steps),
        "tool_refusals": refused,
        "model_errors_observed": sum("retryable_error" in call for call in evidence["model_inputs"]),
        "elapsed_sec": round(time.monotonic() - started, 4),
    })
    evidence["status"] = result_status(evidence)
    return evidence


def result_status(evidence):
    if evidence.get("report") is not None or evidence.get("hypothesis") is not None:
        routes = set(evidence.get("product_routes", ()))
        submit = {"POST /conversations/{cid}/messages", "POST /conversations/{cid}/data-workflows"}
        readback = {"POST /conversations", "GET /conversations/{cid}/messages", "GET /tasks/{task_id}/trace"}
        tasks = evidence.get("tasks")
        if (not routes.intersection(submit) or not readback <= routes or not tasks
                or tasks[-1]["status"] != "succeeded" or not is_verified(tasks[-1])):
            return "failed"
        if ((evidence.get("receipt") or {}).get("export") or {}).get("status") == "unavailable":
            return "failed"
        return "delivered"
    last = evidence["tasks"][-1] if evidence["tasks"] else None
    if last and last["status"] == "cancelled":
        return "cancelled"
    if last and last["status"] == "failed":
        error = last.get("error") or {}
        return "refused" if error.get("code") in {"forbidden", "unauthenticated"} else "failed"
    return "refused" if evidence.get("runner_http_status") in {401, 403} else "failed"


def write_json(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
