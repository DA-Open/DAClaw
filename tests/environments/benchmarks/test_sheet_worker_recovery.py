"""Exercise the external XLSX controller without any network or verifier."""
import json
from contextlib import asynccontextmanager
from io import StringIO

import pytest
from openai.types.chat import ChatCompletion

from environments.benchmarks.harness_product import interactive_worker, personal_common, sheet_worker
from environments.benchmarks.harness_product.product import RecordingModel
from harness.contracts import Usage
from harness.runtime.models import ModelConfig, OpenAIChatAdapter, ScriptedModelAdapter, tool_step
from harness.runtime.models.base import ModelError


async def invoke(monkeypatch, script, messages, cap):
    @asynccontextmanager
    async def fixture(max_calls):
        yield RecordingModel(script, max_calls, ())

    monkeypatch.setattr(personal_common, "formal_model", fixture)
    monkeypatch.setenv("DARA_EVAL_FORMAL_KEY_ENV", "DEEPSEEK_KEY")
    monkeypatch.setenv("DEEPSEEK_KEY", "offline")
    output = StringIO()
    await sheet_worker.run([json.dumps(x) for x in messages], output, cap)
    return [json.loads(row) for row in output.getvalue().splitlines()]


@pytest.mark.asyncio
async def test_bounded_observations_preserve_instruction_count_retry_and_keep_tools(monkeypatch):
    def timed_out(_):
        raise ModelError("private diagnostic", retryable=True, responded=False)

    script = ScriptedModelAdapter([timed_out, tool_step(("view_xlsx", {"argv": ["input.xlsx", "list"]})),
                                   tool_step(("submit", {}))])
    text = "Instructions " + "x"*11000
    rows = await invoke(monkeypatch, script, [{"instruction": text}, {
        "stdout": "BEGIN" + "a"*9000 + "MIDDLE" + "b"*9000 + "END", "stderr": "", "exit_code": 0}], 3)
    first, second = rows
    assert first["turn"]["requests_used"] == 2 and second["turn"]["requests_used"] == 3
    assert [row["decision"]["name"] for row in rows] == ["view_xlsx", "submit"]
    assert all(c.tool_specs == script.calls[0].tool_specs for c in script.calls)
    assert all(any(m["content"] == text for m in c.messages) for c in script.calls)
    last = script.calls[-1].messages[-1]["content"]
    assert "BEGIN" in last and "END" in last and '"exit_code": 0' in last
    assert "MIDDLE" not in last and "elided" in last and "including this one: 1" in last
    assert "private diagnostic" not in str(rows) and "private diagnostic" not in last


@pytest.mark.asyncio
async def test_failed_worker_has_no_action_and_redacts_exception(monkeypatch):
    def failed(_):
        raise ModelError("private trace", retryable=True, usage=Usage(model_calls=1, output_tokens=2048))

    script = ScriptedModelAdapter([failed, tool_step(("submit", {}))])
    row, = await invoke(monkeypatch, script, [{"instruction": "Check workbook."}], 1)
    assert not row["verified"] and "decision" not in row and "private trace" not in str(row)
    assert len(script.calls) == row["turn"]["requests_used"] == 1
    assert row["turn"]["attempts"][0]["output_limit_reached"]


@pytest.mark.asyncio
async def test_real_wire_pairs_successful_tools_and_never_replays_rejected_action(monkeypatch):
    adapter = OpenAIChatAdapter(ModelConfig(provider="deepseek", model="offline"), client=object())
    reply = ChatCompletion.model_validate({
        "id": "synthetic", "object": "chat.completion", "model": "offline", "created": 0,
        "choices": [{"index": 0, "finish_reason": "tool_calls", "message": {
            "role": "assistant", "reasoning_content": "provider-only", "tool_calls": [
                {"id": "tool-1", "type": "function", "function": {
                    "name": "bash", "arguments": json.dumps({"command": "pwd"})}}]}}],
        "usage": {"prompt_tokens": 10, "completion_tokens": 8, "total_tokens": 18}})
    script = ScriptedModelAdapter([adapter.parse_response(reply), tool_step(("bash", {"wrong": "oops"})),
                                   tool_step(("submit", {}))])
    rows = await invoke(monkeypatch, script, [{"instruction": "Inspect a sheet."},
        {"stdout": "/work", "stderr": "", "exit_code": 0}, {"error": "No command ran."}], 3)
    wire = adapter.build_request(script.calls[2])["messages"]
    action, result, rejection = wire[-3:]
    assert action["role"] == "assistant" and action["reasoning_content"] == "provider-only"
    assert action["tool_calls"][0]["id"] == result["tool_call_id"] == "tool-1"
    assert result["role"] == "tool" and "/work" in result["content"]
    assert rejection["role"] == "user" and "No command ran" in rejection["content"]
    assert "oops" not in str(wire) and "provider-only" not in str(rows)


@pytest.mark.asyncio
async def test_compression_retains_original_and_newest_complete_tool_exchange(monkeypatch):
    native_context = interactive_worker.native_context

    def limited(context, messages, specs, goal):
        if sum(row["role"] == "tool" for row in messages) > 1:
            raise ModelError("transcript budget")
        return native_context(context, messages, specs, goal)

    monkeypatch.setattr(interactive_worker, "native_context", limited)
    script = ScriptedModelAdapter([tool_step(("bash", {"command": cmd})) for cmd in ("pwd", "ls", "date")])
    rows = await invoke(monkeypatch, script, [{"instruction": "Original task."},
                                               {"stdout": "old output"}, {"stdout": "latest output"}], 3)
    wire = script.calls[-1].messages
    assert "Original task." in str(wire) and "old output" not in str(wire) and "latest output" in str(wire)
    assert wire[-2]["tool_calls"][0]["id"] == wire[-1]["tool_call_id"]
    assert rows[-1]["turn"]["attempts"][0]["history_omitted"] == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("billed,retry_cap", [(2048, 8192), (300, 2048)])
async def test_only_actionless_billed_truncation_expands_existing_retry(monkeypatch, billed, retry_cap):
    adapter = OpenAIChatAdapter(ModelConfig(provider="deepseek", model="offline"), client=object())
    response = ChatCompletion.model_validate({
        "id": "synthetic", "object": "chat.completion", "model": "offline", "created": 0,
        "choices": [{"index": 0, "finish_reason": "length",
                     "message": {"role": "assistant", "content": "", "reasoning_content": "hidden"}}],
        "usage": {"prompt_tokens": 36989, "completion_tokens": billed, "total_tokens": 36989+billed}})
    script = ScriptedModelAdapter([lambda _: adapter.parse_response(response), tool_step(("bash", {"command": "pwd"})),
                                   tool_step(("submit", {}))], max_output_tokens=8192)
    first, last = await invoke(monkeypatch, script, [{"instruction": "Inspect workbook."}, {"stdout": "/work"}], 3)
    assert first["turn"]["attempts"][0]["error"] == "no_text_or_tool"
    assert script.max_tokens_seen == [2048, retry_cap, 2048]
    assert ("Nothing ran on that attempt" in script.calls[1].model_dump_json()) == (billed == 2048)
    assert sheet_worker.retry_reservation(adapter) == 8192
    assert adapter.build_request(script.calls[1], max_output_tokens=retry_cap)["max_tokens"] == retry_cap
    assert [row["decision"]["name"] for row in (first, last)] == ["bash", "submit"]
    assert last["turn"]["requests_used"] == 3 and interactive_worker.NativeWorkerModel.max_output_tokens == 2048
    assert "hidden" not in str((first, last)) and "hidden" not in script.calls[1].model_dump_json()


@pytest.mark.asyncio
@pytest.mark.parametrize("complete", [False, True])
async def test_length_retries_only_when_no_tool_arguments_are_usable(monkeypatch, complete):
    adapter = OpenAIChatAdapter(ModelConfig(provider="deepseek", model="offline"), client=object())
    raw = '{"command":"pwd"}' if complete else '{"command":"partial-sensitive'
    reply = ChatCompletion.model_validate({
        "id": "synthetic", "object": "chat.completion", "model": "offline", "created": 0,
        "choices": [{"index": 0, "finish_reason": "length", "message": {
            "role": "assistant", "tool_calls": [{"id": "t1", "type": "function",
                                                 "function": {"name": "bash", "arguments": raw}}]}}],
        "usage": {"prompt_tokens": 1200, "completion_tokens": 2048, "total_tokens": 3248}})
    actions = [adapter.parse_response(reply)]
    if not complete:
        actions.append(tool_step(("bash", {"command": "pwd"})))
    script = ScriptedModelAdapter([*actions, tool_step(("submit", {}))], max_output_tokens=8192)
    rows = await invoke(monkeypatch, script, [{"instruction": "Check location."}, {"stdout": "/work"}], 3)
    assert [r["decision"]["name"] for r in rows] == ["bash", "submit"]
    assert script.max_tokens_seen == ([2048, 2048] if complete else [2048, 8192, 2048])
    assert "partial-sensitive" not in str(rows) and "partial-sensitive" not in str(script.calls)


@pytest.mark.asyncio
async def test_measured_input_reserves_retry_before_context_estimator_would_compress(monkeypatch):
    measured = tool_step(("bash", {"command": "date"})).model_copy(
        update={"usage": Usage(model_calls=1, input_tokens=43000, output_tokens=80)})
    script = ScriptedModelAdapter([tool_step(("bash", {"command": "pwd"})), tool_step(("bash", {"command": "ls"})),
                                   measured, tool_step(("submit", {}))], max_output_tokens=8192)
    rows = await invoke(monkeypatch, script, [{"instruction": "Preserve task."}] + [
        {"stdout": label+"x"*8000} for label in ("oldest", "middle", "recent")], 5)
    last = rows[-1]["turn"]["attempts"][0]
    wire = script.calls[-1].messages
    assert last["history_omitted"] and last["estimate"] < last["projected"]
    assert 2*last["projected"] + 2048 + 8192 <= last["remaining_tokens"]
    assert "oldest" not in str(wire) and "recent" in str(wire) and "Preserve task." in str(wire)
    assert wire[-2]["tool_calls"][0]["id"] == wire[-1]["tool_call_id"]
    assert len(script.calls) == 4


@pytest.mark.asyncio
async def test_review_note_keeps_real_observation_and_never_submits_on_its_own(monkeypatch):
    script = ScriptedModelAdapter([tool_step(("bash", {"command": "pwd"})),
                                   tool_step(("bash", {"command": "ls"})), tool_step(("submit", {}))])
    rows = await invoke(monkeypatch, script, [{"instruction": "Verify a file."},
        {"stdout": "real observation", "exit_code": 0}, {"stdout": "saved", "exit_code": 0}], 3)
    note = script.calls[1].messages[-1]["content"]
    assert "Dara review reminder" in note and "real observation" in note
    assert "Dara review reminder" not in script.calls[-1].messages[-1]["content"]
    assert [x["decision"]["name"] for x in rows] == ["bash", "bash", "submit"]
    assert len(script.calls) == 3


def clipped(limit, *, broken_call=False, billed=None, inputs=1000):
    """Parse a genuinely actionless completion through the same adapter."""
    adapter = OpenAIChatAdapter(ModelConfig(provider="deepseek", model="offline"), client=object())
    message = {"role": "assistant", "content": "", "reasoning_content": "private-scratch"}
    if broken_call:
        message["tool_calls"] = [{"id": "partial", "type": "function",
                                  "function": {"name": "bash", "arguments": '{"command":"private-fragment'}}]
    used = limit if billed is None else billed
    reply = ChatCompletion.model_validate({
        "id": "synthetic", "object": "chat.completion", "model": "offline", "created": 0,
        "choices": [{"index": 0, "finish_reason": "length", "message": message}],
        "usage": {"prompt_tokens": inputs, "completion_tokens": used, "total_tokens": inputs + used}})
    return lambda _: adapter.parse_response(reply)


@pytest.mark.asyncio
async def test_workbook_review_once_on_successful_write_preserves_native_results(monkeypatch):
    commands = ("ls", "python3 -c 'book.save(path)'", "python3 -c 'df.to_excel(path)'",
                "python3 -c 'book.save(path)'", "ls")
    script = ScriptedModelAdapter([*(tool_step(("bash", {"command": cmd})) for cmd in commands),
                                    tool_step(("submit", {}))])
    rows = await invoke(monkeypatch, script, [{"instruction": "Update the inventory workbook."}] + [
        {"stdout": f"original {i}", "exit_code": int(i == 1)} for i in range(len(commands))], 6)
    assert [i for i, row in enumerate(rows) if row["turn"].get("workbook_review")] == [3]
    content = script.calls[3].messages[-1]["content"]
    assert "Dara workbook review" in content and "original 2" in content
    assert script.calls[-1].messages.count(script.calls[3].messages[-1]) == 1
    assert len(script.calls) == 6 and rows[-1]["decision"]["name"] == "submit"


def test_workbook_review_skips_final_slots_and_missing_receipts():
    from harness.runtime.messages import ToolCallPart
    write = ToolCallPart(id="w", name="bash", args={"command": "python -c 'data.save(dest)'"})
    assert not sheet_worker.workbook_review(write, {"exit_code": 0}, 2)
    assert not sheet_worker.workbook_review(write, {}, 8)
    assert not sheet_worker.workbook_review(None, {"exit_code": 0}, 8)


@pytest.mark.asyncio
async def test_script_review_waits_for_the_successful_execution_and_keeps_original_observations(monkeypatch):
    commands = [
        "cat >/tmp/stock.py <<'EOF'\nbook.save(target)\nEOF",
        "python3 /tmp/read.py", "python3 /tmp/stock.py", "python3 -u /tmp/stock.py",
        "python3 /tmp/stock.py", "python3 verify.py",
    ]
    script = ScriptedModelAdapter([*(tool_step(("bash", {"command": cmd})) for cmd in commands),
                                   tool_step(("submit", {}))])
    rows = await invoke(monkeypatch, script, [{"instruction": "Update stock."}] + [
        {"stdout": f"receipt {i}", "exit_code": int(i == 2)} for i in range(len(commands))], 7)
    assert [i for i, r in enumerate(rows) if r["turn"].get("workbook_review")] == [4]
    msg = script.calls[4].messages[-1]["content"]
    assert "receipt 3" in msg and "relative references" in msg
    assert rows[-1]["decision"]["name"] == "submit" and len(script.calls) == 7


def test_replaced_or_unexecuted_scripts_do_not_trigger_workbook_review():
    from harness.runtime.messages import ToolCallPart
    scripts = set()

    def cue(command, status=0):
        call = ToolCallPart(id="w", name="bash", args={"command": command})
        return sheet_worker.workbook_review(call, {"exit_code": status}, 12, scripts)

    assert not cue("cat > '/tmp/build 1.py' <<'EOF'\nbook.save(target)\nEOF", 1)
    assert not cue("python '/tmp/build 1.py'")
    assert not cue("cat >> '/tmp/build 1.py' <<'EOF'\nbook.save(target)\nEOF")
    assert cue("python '/tmp/build 1.py'")
    assert not cue("cat > '/tmp/build 1.py' <<'EOF'\nprint('hello')\nEOF")
    assert not cue("python '/tmp/build 1.py'")
    assert cue("python3 - <<'EOF'\nbook.save(target)\nEOF")


@pytest.mark.asyncio
@pytest.mark.parametrize("extra", [("bash", {"command": "date"}), ("view_xlsx", {"argv": ["file.xlsx"]}),
                                   ("submit", {"extra": "not allowed"})])
async def test_last_request_rejects_non_submit_without_auto_submission(monkeypatch, extra):
    script = ScriptedModelAdapter([tool_step(("bash", {"command": "pwd"})), tool_step(extra)])
    first, last = await invoke(monkeypatch, script, [{"instruction": "Inspect and save."},
                                                     {"stdout": "saved", "exit_code": 0}], 2)
    assert first["verified"] and not last["verified"] and "decision" not in last
    assert last["turn"]["attempts"][0]["error"] == "final_submit_required"
    assert script.calls[0].tool_specs == script.calls[1].tool_specs
    assert "only submit" in script.calls[-1].messages[-1]["content"]
    assert "saved" in script.calls[-1].messages[-1]["content"]


@pytest.mark.asyncio
@pytest.mark.parametrize("submit", [False, True])
async def test_final_slot_is_reserved_even_on_retry(monkeypatch, submit):
    last = tool_step(("submit", {})) if submit else tool_step(("bash", {"command": "pwd"}))
    script = ScriptedModelAdapter([tool_step(("bash", {"command": "ls"})), clipped(2048), last],
                                  max_output_tokens=8192)
    rows = await invoke(monkeypatch, script, [{"instruction": "Check workbook."},
                                               {"stdout": "saved and checked", "exit_code": 0}], 3)
    assert rows[-1]["verified"] is submit and ("decision" in rows[-1]) is submit
    assert rows[-1]["turn"]["requests_used"] == len(script.calls) == 3
    assert "only submit" in script.calls[-1].messages[-1]["content"]
    if submit:
        assert rows[-1]["decision"] == {"name": "submit", "args": {}}


@pytest.mark.asyncio
@pytest.mark.parametrize("broken", [False, True])
async def test_two_paid_truncations_keep_failed_receipt_then_resume_one_short_decision(monkeypatch, broken):
    script = ScriptedModelAdapter([
        tool_step(("bash", {"command": "pwd"})), clipped(2048), clipped(8192, broken_call=broken),
        tool_step(("view_xlsx", {"argv": ["output.xlsx", "list"]})), tool_step(("submit", {}))],
        max_output_tokens=8192)
    rows = await invoke(monkeypatch, script, [{"instruction": "Check workbook."},
        {"stdout": "file checkpoint", "exit_code": 0}, {"stdout": "checked", "exit_code": 0}], 5)
    assert [r["decision"]["name"] for r in rows] == ["bash", "view_xlsx", "submit"]
    assert all(row["verified"] for row in rows)
    failed = rows[1]["turn"]["aborted_turn"]
    assert failed["verified"] is False and failed["adapter_attempts"] == 2
    assert failed["usage"]["output_tokens"] == 10240 and failed["requests_used"] == 3
    assert rows[1]["turn"]["adapter_attempts"] == 1 and rows[-1]["turn"]["requests_used"] == 5
    assert script.max_tokens_seen == [2048, 2048, 8192, 2048, 2048]
    wire = script.calls[3].messages
    assert "Neither attempt ran" in wire[-1]["content"] and "file checkpoint" in str(wire)
    assert sum(msg["role"] == "tool" for msg in wire) == 1
    assert all(c.tool_specs == script.calls[0].tool_specs for c in script.calls)
    assert not any(x in str((rows, script.calls)) for x in ("private-scratch", "private-fragment"))


@pytest.mark.asyncio
@pytest.mark.parametrize("cap,second,requests", [(2, 8192, 2), (5, 512, 2), (5, 8192, 3)])
async def test_double_truncation_cannot_create_extra_retries_or_swallow_short_errors(monkeypatch, cap, second, requests):
    script = ScriptedModelAdapter([clipped(2048), clipped(8192, billed=second), clipped(2048),
                                   tool_step(("submit", {}))], max_output_tokens=8192)
    row, = await invoke(monkeypatch, script, [{"instruction": "Verify workbook."}], cap)
    assert len(script.calls) == row["turn"]["requests_used"] == requests
    assert not row["verified"] and "decision" not in row
    assert ("aborted_turn" in row["turn"]) == (requests == 3)


@pytest.mark.asyncio
@pytest.mark.parametrize("submit", [True, False])
async def test_pair_recovery_has_no_privilege_to_spend_the_final_slot(monkeypatch, submit):
    action = tool_step(("submit", {})) if submit else tool_step(("bash", {"command": "pwd"}))
    script = ScriptedModelAdapter([tool_step(("bash", {"command": "ls"})),
                                   clipped(2048), clipped(8192), action], max_output_tokens=8192)
    _, row = await invoke(monkeypatch, script, [{"instruction": "Check output."},
                                              {"stdout": "saved and verified", "exit_code": 0}], 4)
    turn = row["turn"]
    assert row["verified"] is submit and ("decision" in row) is submit
    assert turn["aborted_turn"]["requests_used"] == 3 and turn["requests_used"] == 4
    assert turn["attempts"][0]["remaining_tokens"] == 100000-12240
    assert "only submit" in script.calls[-1].messages[-1]["content"]


@pytest.mark.asyncio
async def test_billed_pair_does_not_reset_a_depleted_token_budget(monkeypatch):
    script = ScriptedModelAdapter([clipped(2048), clipped(8192, inputs=88700), tool_step(("submit", {}))],
                                  max_output_tokens=8192)
    row, = await invoke(monkeypatch, script, [{"instruction": "Verify workbook."}], 50)
    assert not row["verified"] and "decision" not in row
    assert len(script.calls) == row["turn"]["requests_used"] == 2
    assert row["turn"]["usage"]["total_tokens"] == 99940
    assert "aborted_turn" not in row["turn"]


@pytest.mark.asyncio
@pytest.mark.parametrize("finish,billed,declined,cap,expect", [
    ("length", 2048, False, 3, [2048, 8192]),
    ("length", 2048, True, 3, [2048]),
    ("length", 2047, False, 3, [2048]),
    ("length", None, False, 3, [2048]),
    ("stop", 2048, False, 3, [2048]),
    ("length", 2048, False, 1, [2048]),
])
async def test_real_deepseek_adapter_only_changes_action_after_receipted_length(
        monkeypatch, finish, billed, declined, cap, expect):
    from types import SimpleNamespace

    sent = []

    async def create(**request):
        sent.append(request)
        message = {"role": "assistant", "content": None, "reasoning_content": "not-an-action"}
        if declined:
            message["refusal"] = "unavailable"
        n = billed if len(sent) == 1 else 16
        if len(sent) == 2:
            message = {"role": "assistant", "tool_calls": [
                {"id": "new", "type": "function", "function": {"name": "submit", "arguments": "{}"}}]}
        return ChatCompletion.model_validate({
            "object": "chat.completion", "created": 0, "id": "offline", "model": "offline",
            "choices": [{"index": 0, "message": message, "finish_reason": finish if len(sent) == 1 else "tool_calls"}],
            "usage": {"prompt_tokens": 5313, "completion_tokens": n, "total_tokens": 5313+n} if n else None,
        })

    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    config = ModelConfig(provider="deepseek", model="offline", max_retries=0)
    adapter = OpenAIChatAdapter(config, client=client)
    row, = await invoke(monkeypatch, adapter, [{"instruction": "Inspect the worksheet."}], cap)
    assert [v["max_tokens"] for v in sent] == expect
    assert row["turn"]["requests_used"] == len(sent)
    if len(sent) == 2:
        assert sent[1]["messages"] != sent[0]["messages"]
        assert "Nothing ran" in str(sent[1]["messages"][-1])
        assert row["decision"] == {"name": "submit", "args": {}}
        assert row["turn"]["verified"] and row["turn"]["usage"]["output_tokens"] == billed + 16
    else:
        assert not row["turn"]["verified"]
    assert "not-an-action" not in str(row)
    assert not getattr(adapter, "describe_actionless_length", False)


@pytest.mark.asyncio
@pytest.mark.parametrize("command,exit_code,hint", [
    ("ls", 0, "one supported edit"),
    ("python -c 'stock.save(out)'", 1, "one supported edit"),
    ("cat >/tmp/update.py <<'EOF'\nstock.save(out)\nEOF", 0, "staged script"),
    ("python -c 'stock.save(out)'", 0, "possible save"),
])
async def test_stalled_decision_focuses_on_one_step_without_losing_prior_evidence(
        monkeypatch, command, exit_code, hint):
    script = ScriptedModelAdapter([
        tool_step(("bash", {"command": command})), tool_step(("bash", {"command": "pwd"})),
        tool_step(("view_xlsx", {"argv": ["stock.xlsx", "list"]})),
        clipped(2048), clipped(8192), tool_step(("bash", {"command": "ls output"})),
        tool_step(("submit", {}))], max_output_tokens=8192)
    rows = await invoke(monkeypatch, script, [
        {"instruction": "Update stock."}, {"exit_code": exit_code, "stdout": "earlier evidence"},
        {"exit_code": 0, "stdout": "latest path"}, {"exit_code": 0, "stdout": "latest sheet"},
        {"exit_code": 0, "stdout": "file listing"}], 9)
    before, expanded, focused, after = (call.messages for call in script.calls[-4:])
    assert "earlier evidence" in str(before) and "earlier evidence" in str(expanded)
    assert "earlier evidence" not in str(focused) and "earlier evidence" in str(after)
    assert "Update stock." in str(focused) and focused[-5:-1] == before[-4:]
    assert hint in focused[-1]["content"] and "Neither attempt ran" in focused[-1]["content"]
    assert "file listing" in str(after)
    assert rows[3]["turn"]["attempts"][0]["history_omitted"] == 2
    assert [r["decision"]["name"] for r in rows] == ["bash", "bash", "view_xlsx", "bash", "submit"]
    assert script.max_tokens_seen == [2048, 2048, 2048, 2048, 8192, 2048, 2048]
