"""Use the real SDK, including its usage hooks, with an offline HTTP transport."""
import json

import httpx
import pytest

from environments.benchmarks.harness_product import gdpval
from environments.benchmarks.harness_product.product import RecordingModel
from harness.runtime.models import ModelConfig, OpenAIChatAdapter


async def _write_note(tmp_path, monkeypatch, outcomes, *, budget=6,
                      prompt="Create a short dispatch note for the receiving crew.", **options):
    requests = []

    async def send(transport, request):
        packet = json.loads(request.content)
        i = len(requests)
        requests.append(packet)
        limit = packet["max_tokens"]
        state = outcomes[i]
        if state == "transport":
            raise httpx.ReadError("no receipt", request=request)
        text = json.dumps(state) if isinstance(state, dict) else ""
        count = 33 if text else limit
        reasoning = (0 if text else limit) - (state == "partial")
        usage = dict(prompt_tokens=100, completion_tokens=count, total_tokens=100 + count)
        if state != "unknown":
            usage["completion_tokens_details"] = {"reasoning_tokens": reasoning}
        reply = dict(index=0, message={"role": "assistant", "content": text}, finish_reason="stop" if text else "length")
        if state == "refusal":
            reply["message"]["refusal"] = "Cannot complete."
        if state == "stop":
            reply["finish_reason"] = "stop"
        return httpx.Response(200, json=dict(id=f"offline-{i}", object="chat.completion", created=0,
                                             model="fixture", choices=[reply], usage=usage),
                              headers={"x-request-id": f"req-{i}"})

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", send)
    task = dict(task_id="dispatch", reference_files=[], prompt=prompt)
    cfg = ModelConfig(provider="deepseek", model="fixture", max_output_tokens=4096, max_retries=0,
                      reasoning_effort="low", base_url="https://example.invalid/v1")
    adapter = OpenAIChatAdapter(cfg, env={"DEEPSEEK_API_KEY": "offline"})
    model = RecordingModel(adapter, budget, ())
    model.workspace_actions = True
    try:
        result = await gdpval.solve(task, tmp_path, tmp_path / "work", model, **options)
    finally:
        await adapter._client.close()
    assert sum(p["max_tokens"] for p in requests) <= 4096 * budget
    assert all(p["model"] == "fixture" and p["messages"][1]["content"] == prompt for p in requests)
    assert model.adapter is adapter and adapter.config.reasoning_effort == "low"
    assert not adapter.describe_actionless_length
    return result, requests


@pytest.mark.asyncio
async def test_merged_window_preserves_real_usage_even_when_direct_recovery_is_off(tmp_path, monkeypatch):
    report, requests = await _write_note(tmp_path, monkeypatch, ["empty", "empty"])
    assert [p["max_tokens"] for p in requests] == [4096, 8192]
    assert report["status"] == "incomplete"
    for turn, packet in zip(report["worker_turns"], requests, strict=True):
        receipt, = turn["model_measurements"]
        assert receipt["native_usage_attribution"] == "terminal_attempt"
        usage = receipt["native_usage"]
        assert usage["status"] == "observed"
        assert usage["fields"]["completion_tokens_details.reasoning_tokens"]["value"] == packet["max_tokens"]


@pytest.mark.asyncio
async def test_confirmed_double_stall_can_finish_in_remaining_ordinary_calls(tmp_path, monkeypatch):
    edits = [{"write": "dispatch.txt", "body": "Dock closes at 17:00."}, {"done": True}]
    result, packets = await _write_note(tmp_path, monkeypatch, ["empty", "empty", *edits], budget=5,
                                        recover_actions=True)
    assert result["status"] == "submitted"
    assert (tmp_path / "work/files/dispatch.txt").read_text() == edits[0]["body"]
    assert [q["max_tokens"] for q in packets] == [4096, 8192, 4096, 4096]
    assert all(q["reasoning_effort"] == "low" and "thinking" not in q for q in packets[:2])
    assert all(q["thinking"] == {"type": "disabled"} and "reasoning_effort" not in q for q in packets[2:])
    assert len({json.dumps(q["tools"]) for q in packets}) == 1
    assert result["worker_turns"][1]["recovery"] == "direct_actions"
    assert len(result["calls"]) == len(packets)
    assert all(w["model_measurements"][0]["native_usage"]["status"] == "observed" for w in result["worker_turns"])


@pytest.mark.asyncio
@pytest.mark.parametrize("second", ["partial", "unknown", "transport", "stop", "refusal"])
async def test_inconclusive_second_window_cannot_change_mode(tmp_path, monkeypatch, second):
    result, packets = await _write_note(tmp_path, monkeypatch, ["empty", second], recover_actions=True)
    assert len(packets) == 2 and result["status"] == "incomplete"
    assert not result["drafts"]
    assert all(t.get("recovery") != "direct_actions" for t in result["worker_turns"])


@pytest.mark.asyncio
async def test_success_in_the_larger_window_keeps_the_selected_mode(tmp_path, monkeypatch):
    actions = [None, {"write": "note.txt", "body": "Scheduled."}, {"done": True}]
    result, packets = await _write_note(tmp_path, monkeypatch, actions, recover_actions=True)
    assert result["status"] == "submitted"
    assert [q["max_tokens"] for q in packets] == [4096, 8192, 4096]
    assert all(q["reasoning_effort"] == "low" and "thinking" not in q for q in packets)



@pytest.mark.asyncio
@pytest.mark.parametrize("second", ["empty", "partial", "unknown", "transport", "stop", "refusal", "disabled"])
async def test_empty_handoff_can_return_to_calculation_once_without_spending_last_write(tmp_path, monkeypatch, second):
    pytest.importorskip("docx")
    xl = pytest.importorskip("openpyxl")
    prompt = "1. A DOCX for the orchard.\n2. A workbook showing saplings needed."
    first = {"write": "Plan.docx", "body": "Plant before Friday."}
    actions = [first, None, {"query": "SELECT 7 AS beds, 9 AS plants"}, None,
               "empty" if second == "disabled" else second]
    if second == "empty":
        actions += [{"query": "SELECT A*B AS count FROM result_1"},
                    {"write": "Order.xlsx", "body": {"Totals": {"result": 2}}, "done": True}]
    run, packets = await _write_note(tmp_path, monkeypatch, actions, prompt=prompt, budget=8,
                                     recover_actions=second != "disabled")
    assert run["worker_turns"][3]["recovery"] == "extend_text"
    assert len({json.dumps(p["tools"]) for p in packets}) == 1
    assert all("thinking" not in p for p in packets)
    if second != "empty":
        assert len(packets) == 5 and run["status"] == "incomplete" and "files" not in run
        return
    assert [p["max_tokens"] for p in packets] == [4096] * 5 + [8192, 4096]
    assert run["worker_turns"][4]["next_output_limit"] == 8192
    assert run["worker_turns"][5]["request"] == actions[5] and run["status"] == "submitted"
    book = xl.load_workbook(tmp_path / "work/files/Order.xlsx", read_only=True)
    try:
        assert list(book.active.values) == [("count",), (63,)]
    finally:
        book.close()



@pytest.mark.asyncio
@pytest.mark.parametrize("finish_deck", [True, False])
async def test_opening_from_first_recovery_survives_queries_until_the_author_extends_it(tmp_path, monkeypatch, finish_deck):
    pptx = pytest.importorskip("pptx")
    xl = pytest.importorskip("openpyxl")
    prompt = "1. A three-slide PowerPoint for ushers.\n2. A workbook of evening tickets by performance."
    start = {"write": "Theatre.pptx", "body": [{"title": "Guide", "text": "Doors at 7."}]}
    rest = dict(start, append=True, body=[{"title": "Front", "text": "Use the main aisle."},
                                         {"title": "Rear", "text": "Keep access clear."}])
    book = {"write": "Sales.xlsx", "body": {"Results": {"result": 2}}}
    actions = [None, start, None, {"query": "SELECT 12 AS rows, 8 AS seats"},
               {"query": "SELECT 1 AS show,A*B AS tickets FROM result_1 UNION ALL SELECT 2,A*B FROM result_1"},
               None, None, rest, dict(book, done=finish_deck)]
    run, packets = await _write_note(tmp_path, monkeypatch, actions, prompt=prompt, budget=10, recover_actions=True)
    assert [p["max_tokens"] for p in packets] == [4096]*6 + [8192, 4096, 4096]
    assert run["worker_turns"][0]["recovery"] == "first_section"
    assert run["worker_turns"][6]["recovery"] == "direct_actions"
    views = ["\n".join(str(m.get("content")) for m in p["messages"] if m["role"] == "user") for p in packets]
    assert "Leave further rows" not in views[4] and "result_1" in views[4]
    assert "opening only" in views[7] and "Start large files" not in views[7]
    assert "opening only" not in views[8] and '"slides": 3' in views[8]
    assert run["status"] == ("submitted" if finish_deck else "incomplete")
    assert len(pptx.Presentation(tmp_path / "work/files/Theatre.pptx").slides) == 3
    wb = xl.load_workbook(tmp_path / "work/files/Sales.xlsx", read_only=True)
    try:
        assert list(wb.active.values) == [("show", "tickets"), (1, 96), (2, 96)]
    finally:
        wb.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("second,budget", [("empty", 6), ("empty", 5), ("partial", 6), ("transport", 6)])
async def test_opening_stall_reserves_both_files_before_pooling_once(tmp_path, monkeypatch, second, budget):
    docx = pytest.importorskip("docx")
    xl = pytest.importorskip("openpyxl")
    prompt = "1. A DOCX note for library volunteers.\n2. A workbook listing books received."
    actions = ["empty", second, "empty", {"write": "Hours.docx", "body": "Open at noon."},
               {"write": "Intake.xlsx", "body": {"Books": [["Date", "Count"], ["Friday", 7]]}, "done": True}]
    run, packets = await _write_note(tmp_path, monkeypatch, actions, prompt=prompt, budget=budget, recover_actions=True)
    assert run["worker_turns"][0]["recovery"] == "first_section"
    if budget < 6 or second != "empty":
        assert len(packets) == 2 and run["status"] == "incomplete" and not run["drafts"]
        return
    assert [p["max_tokens"] for p in packets] == [4096, 4096, 8192, 4096, 4096]
    assert run["worker_turns"][2]["recovery"] == "direct_actions"
    assert run["status"] == "submitted"
    assert docx.Document(tmp_path / "work/files/Hours.docx").paragraphs[0].text == "Open at noon."
    book = xl.load_workbook(tmp_path / "work/files/Intake.xlsx", read_only=True)
    try:
        assert list(book.active.values) == [("Date", "Count"), ("Friday", 7)]
    finally:
        book.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["submit", "draft", "unknown", "partial", "disabled", "transport", "stop"])
async def test_one_pending_file_can_use_last_write_after_both_output_windows(tmp_path, monkeypatch, mode):
    pytest.importorskip("docx")
    xl = pytest.importorskip("openpyxl")
    prompt = "1. A DOCX note on seed inventory.\n2. An Excel workbook with germination counts."
    workbook = {"write": "Beds.xlsx", "body": {"Stock": {"result": 1}}, "done": mode == "submit"}
    complete = mode in {"submit", "draft"}
    script = [{"write": "Brief.docx", "body": "North bed seed inventory."}, None,
              {"query": "SELECT 'north' AS bed, 38 AS seedlings"}, None, None,
              "empty" if complete or mode == "disabled" else mode, workbook]
    run, packets = await _write_note(tmp_path, monkeypatch, script, budget=8, prompt=prompt,
                                     recover_actions=mode != "disabled")
    if mode == "disabled":
        assert len(packets) == 5 and not run.get("files")
        return
    assert [p["max_tokens"] for p in packets[:6]] == [4096] * 5 + [8192]
    if not complete:
        assert len(packets) == 6 and not run.get("files")
        assert all("thinking" not in p for p in packets)
        return
    assert len(packets) == 7 and packets[-1]["thinking"] == {"type": "disabled"}
    assert run["worker_turns"][-1]["calls_left"] == 1
    assert run["status"] == ("submitted" if mode == "submit" else "incomplete")
    assert ("Beds.xlsx" in run.get("files", {})) == (mode == "submit")
    book = xl.load_workbook(tmp_path / "work/files/Beds.xlsx", read_only=True)
    try:
        assert list(book.active.values) == [("bed", "seedlings"), ("north", 38)]
    finally:
        book.close()


@pytest.mark.asyncio
async def test_last_slot_recovery_is_not_a_general_extra_attempt(tmp_path, monkeypatch):
    run, packets = await _write_note(tmp_path, monkeypatch, ["empty", "empty"], budget=4,
                                     recover_actions=True)
    assert [p["max_tokens"] for p in packets] == [4096, 8192]
    assert run["status"] == "incomplete" and not run.get("files")


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["compute", "bad_query", "draft", "other_query", "more_time", "off"])
async def test_staged_inputs_survive_a_pooled_edit_to_the_other_document(tmp_path, monkeypatch, path):
    pytest.importorskip("docx")
    xl = pytest.importorskip("openpyxl")
    prompt = "1. A Word document for warehouse staff.\n2. Excel workbook showing inventory by week."
    note = {"write": "Shift.docx", "body": "Rotation guide."}
    inputs = {"query": "SELECT 15 AS initial, 4 AS weekly"}
    calc = {"query": "SELECT A AS stock FROM result_1 UNION ALL SELECT A+B FROM result_1"}
    write = {"write": "Bins.xlsx", "body": {"Stock": {"result": 2}}, "done": path != "draft"}
    if path == "draft":
        del write["done"]
    extra = path == "more_time"
    actions = [None, note, None, inputs, None, None]
    if path == "other_query":
        actions += [calc, dict(note, append=True, body="Use labels."), write]
    else:
        actions += [dict(note, append=True, body="Use labels.")]
        if path == "bad_query":
            actions += [{"query": "SELECT no_such_field FROM result_1"},
                        {"write": "Bins.xlsx", "body": {"Initial": {"result": 1}}}]
        else:
            actions += [calc, write]
    run, packets = await _write_note(tmp_path, monkeypatch, actions, budget=10 + extra,
                                     prompt=prompt, recover_actions=path != "off")
    if path == "off":
        assert all("thinking" not in packet for packet in packets)
        assert run["status"] == "incomplete"
        return
    assert [p["max_tokens"] for p in packets] == [4096]*6 + [8192, 4096, 4096]
    assert len({json.dumps(p["tools"]) for p in packets}) == 1
    assert all("thinking" not in p for p in packets[:7])
    pending = path not in {"other_query", "more_time"}
    assert all((p.get("thinking") == {"type": "disabled"}) == pending for p in packets[7:])
    if pending:
        assert run["worker_turns"][6]["recovery"] == "resume_calculation"
        assert all(p["max_tokens"] == 4096 for p in packets[7:])
    if path == "bad_query":
        assert run["worker_turns"][-2]["action"] == "rejected"
        assert run["status"] == "incomplete" and "files" not in run
        return
    assert run["status"] == ("incomplete" if path == "draft" else "submitted")
    book = xl.load_workbook(tmp_path / "work/files/Bins.xlsx", read_only=True)
    try:
        assert list(book.active.values) == [("stock",), (15,), (19,)]
    finally:
        book.close()


@pytest.mark.asyncio
async def test_gdpval_paper_entry_recovers_two_billed_stalls(tmp_path, monkeypatch):
    from environments.benchmarks.harness_product import paper_eval

    monkeypatch.setenv("DEEPSEEK_KEY", "offline-only")
    monkeypatch.setenv("DARA_EVAL_FORMAL_KEY_ENV", "DEEPSEEK_KEY")
    for key in ("DARA_EVAL_DESKTOP_RELAY", "OPENAI_BASE_URL"):
        monkeypatch.delenv(key, raising=False)
    prompt = "Create a short dispatch note for the receiving crew."
    task = dict(task_id="dispatch", reference_files=[], prompt=prompt)
    monkeypatch.setattr(gdpval, "rows", lambda root: {"dispatch": task})
    monkeypatch.setattr(gdpval, "grade", lambda *args: {"votes": []})
    packets = []
    actions = [None, None, {"write": "dispatch.txt", "body": "Dock closes at 17:00."}, {"done": True}]

    def reply(request):
        assert str(request.url) == "https://api.deepseek.com/v1/chat/completions"
        assert request.headers["Authorization"] == "Bearer offline-only"
        packet = json.loads(request.content)
        action = actions[len(packets)]
        packets.append(packet)
        count = 33 if action else packet["max_tokens"]
        message = {"role": "assistant", "content": json.dumps(action) if action else ""}
        choice = dict(index=0, message=message, finish_reason="stop" if action else "length")
        usage = dict(prompt_tokens=100, completion_tokens=count, total_tokens=100 + count,
                     completion_tokens_details={"reasoning_tokens": 0 if action else count})
        return httpx.Response(200, json=dict(id="offline", object="chat.completion", created=0,
                                             model=packet["model"], choices=[choice], usage=usage))

    route = httpx.AsyncClient._transport_for_url
    mock = httpx.MockTransport(reply)
    monkeypatch.setattr(httpx.AsyncClient, "_transport_for_url",
                        lambda client, url: route(client, url) if url.host == "product-benchmark.invalid" else mock)
    out = tmp_path / "trial"
    report = await paper_eval.execute(tmp_path, "gdpval", "dispatch", out, False, 5, 1,
                                      "deepseek-flash", deepseek=True)
    run = json.loads((out / "solve/run.json").read_bytes())
    assert run["status"] == "submitted" and report["calls"]["agent"] == 4
    assert run["worker_turns"][1]["recovery"] == "direct_actions"
    assert [p["max_tokens"] for p in packets] == [4096, 8192, 4096, 4096]
    assert all(p["reasoning_effort"] == "low" and "thinking" not in p for p in packets[:2])
    assert all(p["thinking"] == {"type": "disabled"} and "reasoning_effort" not in p for p in packets[2:])
    assert all(p["model"] == "deepseek-flash" and p["messages"][1]["content"] == prompt for p in packets)
    assert all(p["tools"] == packets[0]["tools"] for p in packets)
    assert (out / "solve/files/dispatch.txt").read_text() == actions[2]["body"]
