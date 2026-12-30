from hashlib import sha256
import json
from types import SimpleNamespace
from zipfile import ZipFile

import pytest

from environments.benchmarks.harness_product import appworld_official as app
from environments.benchmarks.harness_product import interactive_halo as halo
from environments.benchmarks.harness_product.extended_tau2_live import _check_release
from environments.benchmarks.harness_product.interactive_abstain import _solver_calls
from environments.benchmarks.harness_product.interactive_abstain_native import _verified_files
from environments.benchmarks.harness_product.interactive_generate import _PareHistory
from environments.benchmarks.harness_product.interactive_worker import enable_json
from environments.benchmarks.harness_product.personal_live import dara_text
from environments.benchmarks.harness_product.personal_live_native import _VisibleMail, _pare_write_events
from harness.runtime.messages import Message, ToolCallPart
from harness.runtime.models import result_step
from harness.runtime.models.base import ModelError
from harness.runtime.models.config import ModelConfig


def test_empty_mcp_arguments_survive_model_message_serialization():
    message = Message(role="assistant", tool_calls=[ToolCallPart(id="1", name="lookup", args={})]).to_dict()
    assert "args" not in message["tool_calls"][0]
    assert _solver_calls(message) == [{"name": "lookup", "id": "1", "args": {}}]
    message["tool_calls"][0]["invalid"] = "not JSON"
    with pytest.raises(ValueError):
        _solver_calls(message)


def test_pare_counts_successful_application_writes_separately_from_dialogue_and_errors():
    def event(actor, app="Shopping", op="WRITE", error=None):
        return {"event_type": actor, "action": {"app": app, "operation_type": op}, "metadata": {"exception": error}}

    events = [event("AGENT"), event("USER"), event("ENV"), event("AGENT", "PAREAgentUserInterface"),
              event("AGENT", op="READ"), event("AGENT", error="invalid arguments"), event("AGENT")]
    events[-1].pop("metadata")
    assert _pare_write_events({"completed_events": events}) == {
        "agent": 1, "user": 1, "environment": 1, "dialogue": 1, "other": 0, "failed": 1, "unverified": 1}
    assert _pare_write_events({"events": [event("AGENT")]})["agent"] == 0


def test_pare_ambiguous_mail_is_limited_to_assistant_receipts_in_the_same_app_and_folder():
    def read(sender, folder="INBOX", body=""):
        call = {"action": "Inbox__list_emails", "action_input": {"folder_name": folder}}
        value = f"Email(sender={sender!r}, email_id='m7', content={body!r})"
        reply = f"[OUTPUT OF STEP 2] Observation:\n***\nReturnedEmails(emails=[{value}])\n***\n"
        return [{"role": "assistant", "content": "Action: " + json.dumps(call)},
                {"role": "tool-response", "content": reply}]

    mail = _VisibleMail()
    write = SimpleNamespace(app_name="Inbox", action_name="reply_to_email", arguments={"email_id": "m7"})
    mail.record("observe", read("a", body="Email(sender='b', email_id='m7')"))
    mail.record("execute", read("a"))
    mail.record("execute", read("b", "SENT"))
    mail.record("user", read("b"))
    assert not mail.ambiguous(write)
    mail.record("execute", read("b", "inbox"))
    assert mail.ambiguous(write)
    assert not mail.ambiguous(SimpleNamespace(app_name="Other", action_name="reply_to_email", arguments="m7"))
    for name in ("forward_email", "delete_email", "download_attachments", "move_email"):
        write.action_name = name
        assert mail.ambiguous(write)
    write.arguments["source_folder_name"] = "SENT"
    assert not mail.ambiguous(write)
    write.action_name = "send_email"
    assert not mail.ambiguous(write)


def test_pare_same_sender_id_collision_requires_distinct_objects_in_one_receipt():
    def listing(*rows, folder="SENT"):
        call = {"action": "Mail__list_emails", "action_input": {"folder_name": folder}}
        result = f"ReturnedEmails(emails=[{', '.join(rows)}])"
        return [{"role": "assistant", "content": "Action: " + json.dumps(call)},
                {"role": "tool-response", "content": f"[OUTPUT OF STEP 2] Observation:\n***\n{result}\n***\n"}]

    original = "Email(sender='x', email_id='m7', timestamp=7.0, content='a long note')"
    preview = "Email(sender='x', email_id='m7', timestamp=7.0, content='a...')"
    other = "Email(sender='x', email_id='m7', timestamp=8.0, content='another note')"
    target = SimpleNamespace(app_name="Mail", action_name="forward_email",
                             arguments={"email_id": "m7", "folder_name": "sent"})
    mail = _VisibleMail()
    mail.record("execute", listing(original, preview, original))
    mail.record("execute", listing(other))
    mail.record("user", listing(original, other))
    mail.record("execute", listing(original, other, folder="INBOX"))
    assert not mail.ambiguous(target)
    mail.record("execute", listing(original, other))
    assert mail.ambiguous(target)
    target.action_name = "download_attachments"
    assert mail.ambiguous(target)
    target.arguments["email_id"] = "unique"
    assert not mail.ambiguous(target)


def test_pare_sent_mail_id_cannot_forward_a_different_recipients_message():
    def page(*recipients, folder="SENT"):
        call = {"action": "Mail__list_emails", "action_input": {"folder_name": folder}}
        rows = [f"Email(sender='warehouse', recipients={to!r}, email_id='batch', timestamp=7.0)" for to in recipients]
        reply = f"ReturnedEmails(emails=[{', '.join(rows)}])"
        return [{"role": "assistant", "content": "Action: " + json.dumps(call)},
                {"role": "tool-response", "content": f"Step Observation:\n***\n{reply}\n***\n"}]

    target = SimpleNamespace(app_name="Mail", action_name="forward_email",
                             arguments={"folder_name": "sent", "email_id": "batch", "recipients": ["audit"]})
    first, second = ["carrier", "store"], ["supplier"]
    mail = _VisibleMail()
    mail.record("observe", page(first))
    mail.record("execute", page(first[::-1]))
    mail.record("execute", page(second, folder="INBOX"))
    mail.record("user", page(second))
    assert not mail.ambiguous(target)
    mail.record("execute", page(second))
    assert mail.ambiguous(target)
    same_page = _VisibleMail()
    same_page.record("observe", page(second, first))
    assert same_page.ambiguous(target)


def test_pare_sent_reply_with_conflicting_inbox_parent_cannot_change_recipient():
    def view(folder, *values):
        call = {"action": "Mail__list_emails", "action_input": {"folder_name": folder}}
        reply = f"ReturnedEmails(emails=[{', '.join(values)}])"
        return [{"role": "assistant", "content": "Action: " + json.dumps(call)},
                {"role": "tool-response", "content": f"Step Observation:\n***\n{reply}\n***\n"}]

    sent = "Email(sender='store', recipients=['carrier'], email_id='dispatch', parent_id='shipping')"
    first = "Email(sender='carrier', email_id='shipping')"
    second = "Email(sender='supplier', email_id='shipping')"
    target = SimpleNamespace(app_name="Mail", action_name="reply_to_email",
                             arguments={"email_id": "dispatch", "folder_name": "sent"})
    for sent_first in (True, False):
        mail = _VisibleMail()
        if sent_first:
            mail.record("execute", view("SENT", sent))
        mail.record("observe", view("INBOX", first))
        mail.record("user", view("INBOX", second))
        mail.record("observe", view("TRASH", second))
        assert not mail.ambiguous(target)
        mail.record("execute", view("INBOX", second, first))
        if not sent_first:
            assert not mail.ambiguous(target)
            mail.record("execute", view("SENT", sent))
        assert mail.ambiguous(target)
    target.app_name = "Other"
    assert not mail.ambiguous(target)
    target.app_name = "Mail"
    for action in ("delete_email", "move_email", "download_attachments", "forward_email", "send_email"):
        target.action_name = action
        target.arguments["source_folder_name"] = "sent"
        assert not mail.ambiguous(target)
    target.action_name = "reply_to_email"
    mail.record("execute", view("SENT", "Email(sender='supplier', recipients=['store'], "
                                "email_id='moved', parent_id='shipping')"))
    target.arguments["email_id"] = "moved"
    assert not mail.ambiguous(target)


def test_pare_carries_only_own_attempts_no_prior_payload_or_authority():
    initial = [{"role": "user", "content": "Current event"}]
    history = _PareHistory()
    history.record("no action")
    assert history.observe(initial) is initial
    history.record('Action: {"action":"Files__move","action_input":{"id":"sensitive"}}')
    history.record('Action: {"action":"PAREAgentUserInterface__send_message_to_user","action_input":{}}')
    view = history.observe(initial)
    assert "1 application" in view[-1]["content"] and "attempts only" in view[-1]["content"]
    assert "sensitive" not in str(view) and "Files__move" not in str(view)
    assert _PareHistory().observe(initial) == initial and len(initial) == 1


def test_appworld_budget_and_transport_control_are_separate():
    assert "Last call" in app._budget_message(1) and "Last call" not in app._budget_message(15)
    assert app._request('{"_end_of_budget":true}') == {}
    assert app._request('not JSON') == {}
    action = {"app": "supervisor", "method": "complete_task", "arguments": {"answer": "fixture"}}
    assert app._request(json.dumps(action)) == action


@pytest.mark.asyncio
async def test_json_truncation_is_retryable_and_uses_same_token_budget():
    inputs = []

    async def next_step(context, *, max_output_tokens):
        inputs.append((context.messages, max_output_tokens))
        step = result_step("{}")
        marker = "length" if len(inputs) == 1 else "stop"
        adapter.calls.append({})
        return step.model_copy(update={"message": {"native": {"finish_reason": marker}}})

    config = ModelConfig(model="deepseek-flash", provider="deepseek", reasoning_effort="low",
                         max_output_tokens=4096, extra_body={"preserve": 1})
    adapter = SimpleNamespace(calls=[], next_step=next_step, adapter=SimpleNamespace(config=config))
    enable_json(adapter)
    assert adapter.adapter.config.extra_body == {"preserve": 1, "response_format": {"type": "json_object"}}
    assert adapter.adapter.config.max_output_tokens == config.max_output_tokens
    choose = dara_text(adapter, json_retry=True)
    view = {"role": "agent", "messages": [{"role": "user", "content": "JSON please"}]}
    with pytest.raises(ModelError) as error:
        await choose(view)
    assert error.value.retryable
    assert await choose(view) == "{}"
    assert [n for _, n in inputs] == [2048, 2048]
    assert len(view["messages"]) == 1 and len(inputs[-1][0]) == 2


def test_halo_resume_rejects_mutations_or_budget_overrun(tmp_path):
    view = {"role": "agent", "messages": [{"role": "user", "content": "checkpoint"}]}
    turn = {"verified": True, "role": "agent", "adapter_attempts": 1, "view_sha256": halo._digest(view)}
    fields = dict(dataset="halo", case="sample", intended_release="v1", model="model", effort="low",
                  max_calls=3, halo_revision=halo.HALO_REV)
    args = SimpleNamespace(out=tmp_path / "new", resume_from=tmp_path, max_calls=3)
    reply = '{"decision":"final","content":null}'
    audit = dict(fields, status="incomplete", native_protocol=True,
                 worker_turns=[turn, dict(turn, verified=False)],
                 calls={"agent": [{"candidate_summary_sha256": sha256(reply.encode()).hexdigest()}, {}]})
    path = tmp_path / "halo-replies.jsonl"
    row = dict(index=0, view_sha256=turn["view_sha256"], reply=reply)
    path.write_text(json.dumps(row))
    (tmp_path / "audit.json").write_text(json.dumps(audit))
    journal = halo.HaloJournal(args, dict(fields))
    assert journal.prior_calls == 2 and journal.replay(view) == reply
    with pytest.raises(ValueError, match="observation"):
        journal.replay(dict(view, messages=[]))
    assert journal.replay(view) is None and not journal.pending
    assert journal.report["replayed_turns"] == 1
    with pytest.raises(ValueError, match="observation"):
        halo.HaloJournal(args, dict(fields)).replay(dict(view, messages=[]))
    with pytest.raises(ValueError, match="incompatible"):
        halo.HaloJournal(args, dict(fields, case="another"))
    path.write_text(json.dumps(dict(row, reply="different")))
    with pytest.raises(ValueError, match="Worker evidence"):
        halo.HaloJournal(args, dict(fields))
    path.write_text(json.dumps(row))
    audit["max_calls"] = fields["max_calls"] = args.max_calls = 2
    (tmp_path / "audit.json").write_text(json.dumps(audit))
    with pytest.raises(ValueError, match="exhausted"):
        halo.HaloJournal(args, dict(fields))


def test_tau2_rejects_unpinned_code_and_data(tmp_path):
    runtime = tmp_path / "upstream-text"
    files = {"src/tau2/__init__.py": b"# pinned", "data/manifest.json": b"{}"}
    with ZipFile(tmp_path / "source.zip", "w") as archive:
        for name, body in files.items():
            path = runtime / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(body)
            archive.writestr("tau2-bench-main/" + name, body)
    assert _check_release(tmp_path)["verified_files"] == 2
    (runtime / "data/manifest.json").write_text("changed")
    with pytest.raises(ValueError, match="modified"):
        _check_release(tmp_path)
    (runtime / "src/extra.py").write_text("extra")
    with pytest.raises(ValueError, match="unreleased"):
        _check_release(tmp_path)


def test_notes_rejects_self_declared_hashes(tmp_path):
    (tmp_path / "origin.json").write_text('{"files":{}}')
    with pytest.raises(ValueError, match="manifest"):
        _verified_files(tmp_path / "hf", tmp_path / "hf/tasks/demo")
