"""Shared daily-product calls for personal benchmark adapters.

Benchmark parsing, selection, truth and judges belong to each adapter. These
helpers only handle owner-authorized product input and actual reply evidence.
"""
from contextlib import asynccontextmanager
from dataclasses import replace

from harness.runtime.models import create_adapter

from .product import FORMAL_MODEL, RecordingModel, formal_config, is_verified, record_task


async def new_conversation(api, title="Benchmark"):
    response = await api.post("/conversations", json={"title": title})
    return response.raise_for_status().json()["id"]


async def post_fact(api, text, *, summary, kind="fact"):
    response = await api.post("/memories", json={"kind": kind, "text": text, "summary": summary})
    return response.raise_for_status().json()


async def product_turn(system, api, cid, text, key):
    path = f"/conversations/{cid}/messages"
    response = await api.post(path, json={"text": text, "mode": "text"}, headers={"Idempotency-Key": key})
    receipt = response.raise_for_status().json()
    report = await system.worker().run_once()
    if report is None or report.task_id != receipt["task_id"]:
        raise RuntimeError("the Worker did not claim the submitted benchmark turn")
    task = await record_task(api, system, report)
    page = (await api.get(path, params={"around": receipt["reply_id"]})).raise_for_status().json()
    reply, = (item for item in page["items"] if item["id"] == receipt["reply_id"])
    return {"receipt": receipt, "reply": reply, "task": task, "verified": is_verified(task)}


@asynccontextmanager
async def formal_model(max_calls):
    """Formal CLI only. Keep the ordinary tools and preserve per-case limits."""
    if type(max_calls) is not int or max_calls < 1:
        raise ValueError("formal model calls require a positive limit")
    config = formal_config()
    if config.model != FORMAL_MODEL:
        raise ValueError("the formal model must be gpt-6.2-sol")
    adapter = create_adapter(replace(config, reasoning_effort="low"))
    try:
        yield RecordingModel(adapter, max_calls, ())
    finally:
        await adapter._client.close()
