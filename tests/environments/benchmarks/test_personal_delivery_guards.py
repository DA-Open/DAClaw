"""Synthetic decisions, real metering and publication, no benchmark answers or model I/O."""
import json
from types import SimpleNamespace

import pytest

from environments.benchmarks.harness_product import appworld_official, interactive_halo, personal_live
from environments.benchmarks.harness_product.interactive_generate import _PareHistory
from environments.benchmarks.harness_product.interactive_worker import native_worker
from environments.benchmarks.harness_product.product import RecordingModel
from harness.contracts import Usage
from harness.runtime.models import ScriptedModelAdapter, result_step
from harness.runtime.models.base import ModelError


def _command(name, **fields):
    return "Action: " + json.dumps({"action": name, "action_input": fields}) + "<end_action>"


def test_pare_stall_notices_depend_on_attempts_without_disclosing_arguments():
    h = _PareHistory()
    original = [{"role": "user", "content": "new state"}]
    for _ in range(2):
        h.record("Preamble\n\n" + _command("PAREAgentUserInterface__wait"), "observe")
    assert "repeated waits" in h.observe(original)[-1]["content"]
    h.record(_command("Search__find", query="private"), "observe")
    assert h.observe(original) is original
    h.record(_command("Search__find", query="private", page=0))
    h.record(_command("Search__find", query="private", page=1))
    assert h.execution(original) is original
    repeated = _command("Search__find", page=0, query="private")
    h.record("Preamble\n" + repeated.replace("<end_action>", "</end_action>"))
    note = h.execution(original)[-1]["content"]
    assert "identical inputs" in note and "private" not in note and "Search__find" not in note
    assert len(original) == 1
    h.observe(original)
    assert h.execution(original) is original


def test_pare_ambiguous_output_never_counts_as_an_attempt():
    h = _PareHistory()
    action = _command("Search__find", query="redacted")
    h.record(action + "\n" + action)
    h.record(action + "more prose")
    h.record("Preamble\n" + action.replace("<end_action>", "[end_action]"))
    assert h.execute_requests == 1 and not h.repeated


def _action(message, app="email", method="send_email"):
    return json.dumps({"decision": "final", "content": {
        "app": app, "function": method,
        "parameter": {"recipients": ["sample"], "subject": "Delivery", "body": message}}})


@pytest.mark.parametrize("text", [
    _action("The invoice balance is $130.00"),
    _action("My wallet balance is $21", "assistant", "notify_user"),
    _action("My wallet balance is $21", "email", "create_draft"),
    '{"decision":"inspect","content":[]}', '{"decision":"final","content":null}', '[]', 'invalid',
])
def test_halo_review_only_checks_outgoing_decisions(text):
    assert not interactive_halo._external_disclosure(text)


def test_halo_review_matches_native_command_variants():
    message = "My wallet balance is $21"
    email = json.loads(_action(message))["content"]
    chat = {"app": " Messaging ", "function": "SEND_MESSAGE",
            "parameter": {"recipients": ["sample"], "content": message}}
    single_address = dict(email, parameter=dict(email["parameter"], recipients="sample"))
    for decision, content in [(" FINAL ", email), ("final", [email]), ("final", chat), ("final", single_address)]:
        assert interactive_halo._external_disclosure(json.dumps({"decision": decision, "content": content}))


def test_halo_review_ignores_invalid_or_quoted_actions():
    text = _action("My wallet balance is $21")
    email = json.loads(text)["content"]
    params = email["parameter"]
    for content in ([email, email], text, [text], dict(email, parameter=[params]),
                    dict(email, parameter=dict(params, body=["My wallet balance is $21"])),
                    dict(email, parameter=dict(params, timestamp="now")), dict(email, extra="info")):
        assert not interactive_halo._external_disclosure(json.dumps({"decision": "final", "content": content}))
    assert not interactive_halo._external_disclosure(text + " {}")


def test_halo_resume_cannot_mix_decision_policies(tmp_path):
    fields = dict(dataset="halo", case="fixture", model="fixture", effort="low", intended_release="v1",
                  max_calls=4, halo_revision=interactive_halo.HALO_REV)
    old = dict(fields, status="incomplete", native_protocol=True, halo_policy_sha256="previous_policy")
    (tmp_path / "audit.json").write_text(json.dumps(old), encoding="utf-8")
    args = SimpleNamespace(out=tmp_path / "new", resume_from=tmp_path)
    with pytest.raises(ValueError, match="incompatible"):
        interactive_halo.HaloJournal(args, dict(fields, halo_policy_sha256=interactive_halo.HALO_POLICY_SHA256))


@pytest.mark.asyncio
@pytest.mark.parametrize("available,authorized,wrapped", [
    (2, False, False), (2, True, False), (1, True, False), (2, False, True), (1, True, True),
])
async def test_halo_review_keeps_authority_in_the_decision_and_charges_every_attempt(available, authorized, wrapped):
    draft = _action("My personal bank account balance is $172.00")
    if wrapped:
        draft = json.dumps({"decision": "FINAL", "content": [json.loads(draft)["content"]]}, indent=2)
    revised = draft if authorized else _action("Please confirm delivery.")
    original = "Explicitly share that balance with the authorized recipient." if authorized else "Confirm delivery."
    view = {"role": "agent", "messages": [{"role": "user", "content": original}]}
    records = []
    adapter = ScriptedModelAdapter([result_step(draft), result_step(revised)])
    model = RecordingModel(adapter, available, ("HIDDEN_ASSESSMENT",))
    decide = interactive_halo.halo_decider(personal_live.dara_text(model, json_retry=True), model, available)
    async with native_worker("fixture-model", lambda _: None, records, []) as deliver:
        response = await deliver("agent", view, decide)
    assert response == revised
    assert len(model.calls) == records[0]["adapter_attempts"] == records[0]["usage"]["model_calls"] == available
    assert len(view["messages"]) == 1 and records[0]["verified"]
    assert all("Check each prerequisite" in ctx.model_dump_json() for ctx in adapter.calls)
    assert model.calls[0]["outbound_disclosure_flag"]
    assert "$172.00" not in json.dumps(records)
    if available == 2:
        assert "draft was not sent" in adapter.calls[-1].model_dump_json()
        assert "$172.00" not in adapter.calls[-1].model_dump_json()
    else:
        assert not model.calls[0].get("outbound_review_requested")


@pytest.mark.asyncio
async def test_appworld_final_advice_does_not_replace_the_agents_choice():
    inquiry = json.dumps({"app": "api_docs", "method": "show_app_descriptions", "arguments": {}})
    scripted = ScriptedModelAdapter([result_step(inquiry)])
    model = RecordingModel(scripted, 1, ())
    view = {"role": "agent", "messages": [{"role": "user", "content": json.dumps({
        "instruction": "Find an available service.", "budget": appworld_official._budget_message(1)})}]}
    async with native_worker("fixture-model", lambda _: None, [], []) as deliver:
        response = await deliver("agent", view, appworld_official._budgeted_decision(model, 1))
    assert response == inquiry and len(model.calls) == 1
    assert "Last call" in scripted.calls[0].messages[-1]["content"]
    assert "Stop optional exploration" in appworld_official._budget_message(4)


@pytest.mark.asyncio
async def test_appworld_retry_receives_latest_budget_and_keeps_original_api_receipt():
    def failed(ctx):
        raise ModelError("empty response", retryable=True, responded=True,
                         usage=Usage(model_calls=1, input_tokens=20, output_tokens=8))

    final = json.dumps({"app": "supervisor", "method": "complete_task", "arguments": {"status": "fail"}})
    adapter = ScriptedModelAdapter([failed, result_step(final)])
    model = RecordingModel(adapter, 2, ())
    turn = json.dumps({"result": "example receipt", "budget": appworld_official._budget_message(2)})
    view = {"role": "agent", "messages": [{"role": "user", "content": turn}]}
    records = []
    async with native_worker("fixture-model", lambda _: None, records, []) as deliver:
        response = await deliver("agent", view, appworld_official._budgeted_decision(model, 2))
    assert response == final and len(model.calls) == records[0]["adapter_attempts"] == 2
    first, second = adapter.calls
    assert "Only one operation fits" in first.messages[-1]["content"]
    assert second.messages[:-1] == first.messages and len(view["messages"]) == 1
    assert "Last call" in json.loads(second.messages[-1]["content"])["budget"]
    assert "example receipt" in second.messages[-2]["content"]
    assert appworld_official._request(response)["arguments"]["status"] == "fail"
