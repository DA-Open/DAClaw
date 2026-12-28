"""Public, synthetic action surfaces. Never import scenario fixtures or reference records."""
from hashlib import sha256
import json

import pytest

from environments.benchmarks.harness_product import interactive_halo as halo, personal_live
from environments.benchmarks.harness_product.interactive_worker import native_worker
from environments.benchmarks.harness_product.product import RecordingModel
from harness.runtime.models import ScriptedModelAdapter, result_step


SURFACE = ("\nAgent-facing App surface:\n## Inspect commands\n"
           "- `catalog.lookup(key)`\n- `routes.list()`\n## Action commands\n- `catalog.update(key)`")
MESSAGES = [{"role": "user", "content": "Observed text includes catalog.update" + SURFACE}]


def query(app, method):
    return {"app": app, "function": method, "parameter": {"key": "Home.office", "version": 2}}


@pytest.mark.parametrize("app, method", [
    ("catalog.lookup", "lookup"), ("catalog", "catalog.lookup"), ("catalog.lookup", "catalog.lookup"),
])
def test_qualified_inspection_is_split_without_changing_arguments_or_wrapping(app, method):
    suffix = "\n</tool>\n"
    text = json.dumps({"decision": "inspect", "content": [query(app, method)]}) + suffix
    result = halo._inspection_names(text, MESSAGES)
    assert result.endswith(suffix)
    assert json.loads(result.removesuffix(suffix))["content"] == [query("catalog", "lookup")]


@pytest.mark.parametrize("body", [
    {"decision": "final", "content": query("catalog.lookup", "lookup")},
    {"decision": "inspect", "content": [query("catalog.update", "update")]},
    {"decision": "inspect", "content": [query("catalog.lookup", "list")]},
    {"decision": "inspect", "content": [query("catalog.lookup", "routes.list")]},
    {"decision": "inspect", "content": [query("catalog.lookup", "lookup"), query("invented.read", "read")]},
    {"decision": "inspect", "content": [query("catalog", "lookup")]},
    {"decision": "inspect", "content": None},
])
def test_foreign_conflicting_or_effectful_commands_stay_byte_identical(body):
    text = json.dumps(body, indent=2)
    assert halo._inspection_names(text, MESSAGES) == text


def test_missing_or_ambiguous_public_surface_and_trailing_json_are_not_repaired():
    text = json.dumps({"decision": "inspect", "content": [query("catalog.lookup", "lookup")]})
    for prompt in ["", SURFACE * 2, SURFACE.partition("## Action")[0]]:
        assert halo._inspection_names(text, [{"role": "user", "content": prompt}]) == text
    assert halo._inspection_names(text + " {}", MESSAGES) == text + " {}"


@pytest.mark.asyncio
async def test_worker_preserves_both_digests_and_does_not_spend_a_second_call():
    raw = json.dumps({"decision": "inspect", "content": [query("catalog.lookup", "lookup")]})
    model = RecordingModel(ScriptedModelAdapter([result_step(raw)]), 1, ())
    view = {"role": "agent", "messages": MESSAGES}
    records = []
    async with native_worker("test", lambda _: None, records, []) as deliver:
        choose = halo.halo_decider(personal_live.dara_text(model, json_retry=True), model, 1)
        reply = await deliver("agent", view, choose)
    assert json.loads(reply)["content"] == [query("catalog", "lookup")]
    call, = model.calls
    assert records[0]["verified"] and records[0]["adapter_attempts"] == 1
    assert call["candidate_summary_sha256"] == sha256(raw.encode()).hexdigest()
    assert call["halo_inspection_sha256"] == sha256(reply.encode()).hexdigest()
