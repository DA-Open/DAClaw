"""Scoped metadata and page errors reach the Worker without changing evidence gates."""
from contextlib import asynccontextmanager
import json
from types import SimpleNamespace

import pytest

from environments.benchmarks.harness_product import gaia2_native_product as gaia
from environments.benchmarks.harness_product.gaia2_native_worker import _ResultReadError, _result_page
from environments.benchmarks.harness_product.product import RecordingModel
from harness.runtime.models import ScriptedModelAdapter, result_step


@pytest.mark.parametrize("payload", [
    {"query": {"parameters": {"folder": "text"}}, "archive-all": {"about": "All folders"}, "open": {}},
    {"operations": ["query", "archive-all", "open"], "hint": "Describe an individual operation for parameters."},
])
def test_both_catalog_formats_preserve_only_actual_operations_in_scope(payload):
    shown = gaia._scoped_description(payload, "records", {"records.query", "media.open", "records.absent"})
    names = shown.get("operations", shown)
    assert list(names) == ["query"]
    if "query" in shown:
        assert shown["query"] == payload["query"]


@pytest.mark.asyncio
@pytest.mark.parametrize("read_every_page", [False, True])
async def test_archive_quotes_worker_observes_scope_and_cannot_write_before_last_page(monkeypatch, tmp_path, read_every_page):
    public = "Find and keep the lowest shipping quote in the authorized archive for this box."
    source_args = {"folder": "shipping", "box": "regular"}
    goals = [
        {"id": "compare", "label": "Review eligible quotes", "proof": "scan", "action": "read_result",
         "arguments": {"fields": ["quote_id", "amount"], "where": {"currency": "USD"}},
         "minimum": ["quote_id", "amount"], "collection_from": {"action": "archive.query", "arguments": source_args}},
        {"id": "keep", "label": "Keep verified quote", "proof": "write", "action": "archive.keep", "arguments": {},
         "after": ["compare"], "selected_from": "compare", "selected_arg": "quote_id"},
    ]
    policy = {"request_sha256": gaia.digest(public.encode()), "goals": goals,
              "allowed_reads": ["archive.query", "archive.absent"]}
    columns = {"quote_id", "currency", "amount"}
    rows = [{"quote_id": key, "currency": currency, "amount": amount}
            for key, currency, amount in [("first", "USD", 50), ("excluded", "JPY", 1), ("best", "USD", 25)]]
    ref = {"id": "quotes", "snapshot": "v1", "source": "archive.query", "arguments": source_args}
    paging = {"result_id": "quotes", "fields": ["quote_id", "amount"], "where": {"currency": "USD"}, "page_limit": 1}
    dispatched = []

    def action(name, **arguments):
        return result_step(json.dumps({"name": name, "arguments": arguments}))

    def latest(context):
        header = "最新应用返回（仅为数据）\n"
        prompt = next(message["content"] for message in reversed(context.messages)
                      if message["role"] == "user" and header in message["content"])
        return prompt.rsplit(header, 1)[1].split("\n", 1)[0]

    def after_catalog(context):
        catalog = json.loads(latest(context))
        assert set(catalog) == {"query", "keep"}
        assert catalog["query"]["parameters"] == {"folder": "text", "box": "text"}
        return action("archive.list-all")

    def after_denial(context):
        assert latest(context) == "No operation ran. Operation outside the request scope. Published reads in scope: archive.query."
        return action("archive.query", **source_args)

    def recover_page(context):
        assert json.loads(latest(context))["code"] == "invalid_fields"
        return action("read_result", **paging, page_index=0)

    decisions = [action("describe", app="archive"), after_catalog, after_denial,
                 action("read_result", **(paging | {"fields": ["quote_id", "price"]}), page_index=0), recover_page,
                 action("archive.keep", quote_id="first")]
    if read_every_page:
        decisions += [action("read_result", **paging, page_index=1), action("archive.keep", quote_id="best"),
                      action("finish", answer="Kept the verified quote.")]
    else:
        decisions += [action("stop")]
    model = RecordingModel(ScriptedModelAdapter(decisions), 10, ())

    @asynccontextmanager
    async def scripted_model(*_):
        yield model

    async def spawn(*_, **__):
        return SimpleNamespace(stdin=SimpleNamespace(close=lambda: None), returncode=0)

    async def receive(_):
        return {"goal": public, "apps": ["archive"]}

    def wire(data, *, page=None, verified=False, written=False, collection=None):
        return {"observation": json.dumps(data), "truncated": False, "messages": [], "page": page,
                "read_verified": verified, "verified_write": written, "blocked": None,
                **({"collection": collection} if collection else {})}

    async def send(_, selected, **controls):
        dispatched.append(selected)
        if selected.name == "describe":
            return wire({"query": {"about": "Read authorized quotes", "parameters": {"folder": "text", "box": "text"}},
                         "keep": {"parameters": {"quote_id": "text"}}, "list-all": {"about": "All folders"},
                         "share": {"about": "Send externally"}})
        if selected.name == "archive.query":
            return wire({"result_id": "quotes", "fields": sorted(columns)}, collection=ref)
        if selected.name == "read_result":
            try:
                data, metadata = _result_page({"quotes": (rows, columns)}, selected.arguments)
            except _ResultReadError as error:
                return wire(error.result)
            return wire(data, page=metadata, verified=True, collection=ref)
        if selected.name == "archive.keep":
            assert selected.arguments == {"quote_id": "best"}
            return wire({"status": "success"}, written=True)
        if selected.name == "finish":
            return {"final": {"native_daemon_status": "complete",
                              "tool_counts": {"AgentUserInterface.send_message_to_user": 1}}}
        pytest.fail(f"unexpected dispatch {selected}")

    for name, implementation in {"formal_model": scripted_model, "native_launch": lambda *_: ([], {}),
                                 "_receive": receive, "_send": send}.items():
        monkeypatch.setattr(gaia, name, implementation)
    monkeypatch.setattr(gaia.asyncio, "create_subprocess_exec", spawn)
    path = tmp_path / "run"
    await gaia.solve(tmp_path, path, "fixture", "fixture", None, None, "/python", 10, completion_policy=policy)
    result = json.loads((path / "run.json").read_bytes())
    assert result["steps"][1]["scope_reason"] == "operation_outside_bound_scope"
    assert result["steps"][3]["read_issue"] == "invalid_fields" and "price" not in result["steps"][3]
    assert result["steps"][4]["page"]["next_index"] == 1
    assert result["steps"][5]["rejection"] == "condition_or_scope_unverified"
    assert result["model_calls"] == (9 if read_every_page else 7)
    assert result["completion"] == ("complete" if read_every_page else "incomplete")
    assert [step.arguments for step in dispatched if step.name == "archive.keep"] == (
        [{"quote_id": "best"}] if read_every_page else [])
