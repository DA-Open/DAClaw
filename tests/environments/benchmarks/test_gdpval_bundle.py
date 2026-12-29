"""Multi-file hand-off across a compact deck and computed tables."""
import json
from pathlib import Path

import pytest

from environments.benchmarks.harness_product import gdpval as g
from environments.benchmarks.harness_product.product import RecordingModel
from harness.runtime.models import ScriptedModelAdapter, result_step


def test_query_may_confirm_only_the_next_result_and_never_submit(tmp_path):
    tables = g.gdpval_tables.Tables()
    target = tmp_path / "output"
    target.mkdir()
    query = {"query": "SELECT 6 AS bays, 4 AS crates", "result": 1}

    def send(action):
        return g.handle_reply(json.dumps(action), [], target, tables, g.TraceRedactor(()))[1]

    for wrong in (True, False, 1.0, None, "1", 2, 0):
        assert send(dict(query, result=wrong))["action"] == "rejected"
    assert send(dict(query, query="SELECT * FROM sqlite_master"))["action"] == "rejected"
    assert tables.results == {}
    first = send(query)
    assert first["request"] == query and first["response"]["result"] == 1
    next_query = {"query": "SELECT A*B AS total FROM result_1", "result": 2}
    for bad in (query, dict(next_query, done=True), dict(next_query, write="extra.xlsx"),
                dict(next_query, query="DELETE FROM result_1"), dict(next_query, result=3)):
        assert send(bad)["action"] == "rejected"
        assert list(tables.results) == [1] and tables.results[1][1] == [6, 4]
    assert send(next_query)["response"]["result"] == 2
    assert tables.results[2][1] == [24] and not list(target.iterdir())


def test_explicit_nonfinal_query_can_only_create_a_readonly_snapshot(tmp_path):
    output = tmp_path / "deliverables"
    output.mkdir()
    tables = g.gdpval_tables.Tables()
    query = {"query": "SELECT 'East' AS location, 12 AS pallets", "done": False}
    feedback, event = g.handle_reply(json.dumps(query), [], output, tables, g.TraceRedactor(()))
    assert event["request"] == query and event["action"] == "query" and json.loads(feedback)["result"] == 1
    assert tables.results[1][1] == ["East", 12] and not list(output.iterdir())
    for bad in (dict(query, done=True), dict(query, done=0), dict(query, done="false"), dict(query, done=None),
                dict(query, write="extra.xlsx"), dict(query, append=True), dict(query, query="DELETE FROM result_1"),
                dict(query, query="SELECT * FROM sqlite_master"), {"write": "x.txt", "body": "bad", "done": False}):
        with pytest.raises(ValueError):
            g.operate(bad, [], output, tables)
    assert len(tables.results) == 1 and not list(output.iterdir())


@pytest.mark.asyncio
@pytest.mark.parametrize("submit", [True, False])
async def test_completed_and_incomplete_bundles_need_an_explicit_final_decision(tmp_path, submit):
    xl = pytest.importorskip("openpyxl")
    pptx = pytest.importorskip("pptx")
    request = ("Plan a museum exhibit.\n1. A three-slide PowerPoint for patrons.\n"
               "2. A workbook showing counts by gallery.\n3. Use the existing room codes.")
    task = {"task_id": "private-test-id", "prompt": request, "reference_files": []}
    deck = {"write": "Visit.pptx", "body": [{"title": "Intro", "text": "Exhibit"}]}
    slides = [{"title": title, "text": "Gallery"} for title in ("East", "West")]
    book = {"write": "Rooms.xlsx", "body": {"Inputs": {"result": 1}, "Displays": {"result": 2}}}
    if submit:
        book["done"] = True
    script = [deck, dict(deck, append=True, body=slides), {"query": "SELECT 3 AS exhibits"},
              {"query": "SELECT 'A' AS room,A AS quantity FROM result_1", "done": False}, book]
    agent = ScriptedModelAdapter([result_step(json.dumps(a)) for a in script])
    model = RecordingModel(agent, len(script), ())
    model.workspace_actions = True
    out = tmp_path / "solve"
    run = await g.solve(task, tmp_path, out, model)
    prompts = [_workspace(x, request) for x in agent.calls]
    assert all(len(p) <= 8000 and request not in p for p in prompts)
    assert "Still unwritten: .xlsx" in prompts[1] and '"slides": 1' in prompts[1]
    assert "requested slide count" in prompts[1] and '"slides": 3' in prompts[2]
    assert 'Remaining model calls: 1' in prompts[-1] and 'Sheet2":{"result":2}' in prompts[-1]
    assert 'Sheet1":{"result":1}' in prompts[-1]
    assert 'evidence=[]' in prompts[-1] and "No call will remain" in prompts[-1]
    assert all(c["user_request_sha256"] == g.digest(request.encode()) for c in run["calls"])
    assert all(g.digest(p.encode()) == turn["workspace_sha256"] for p, turn in zip(prompts, run["worker_turns"], strict=True))
    assert len(pptx.Presentation(out / "files/Visit.pptx").slides) == 3
    saved = xl.load_workbook(out / "files/Rooms.xlsx")
    assert saved.sheetnames == ["Inputs", "Displays"] and saved["Displays"]["B2"].value == 3
    saved.close()
    assert run["status"] == ("submitted" if submit else "incomplete")
    assert ("files" in run) is submit and ("drafts" in run) is not submit


def test_large_heterogeneous_bundle_does_not_lose_the_budget_or_give_false_progress(tmp_path):
    stmt = "1. A PDF summary.\n2. A workbook of inspection dates."
    parts = g._delivery_parts(stmt)
    tables = g.gdpval_tables.Tables()
    tables.query("SELECT 12 AS units")
    for length in (6500, 7300, 7900, 7950):
        prompt = g.turn_message("x" * length, 1, tmp_path, drafts={"report.pdf": "X"}, tables=tables, parts=parts)
        assert len(prompt) <= 8000 and '"done":true' in prompt
    prompt = g.turn_message(stmt, 3, tmp_path, drafts={"report.pdf": "X"}, tables=tables, parts=parts)
    assert "Still unwritten: .xlsx" in prompt and ".pptx" not in prompt and "slide count" not in prompt


@pytest.mark.asyncio
@pytest.mark.parametrize("other,expect_hint", [("", True), (" Use the figures in a PDF.", False)])
async def test_sheet_draft_keeps_frozen_data_and_does_not_submit_implicitly(tmp_path, other, expect_hint):
    xl = pytest.importorskip("openpyxl")
    task = {"task_id": "cargo", "prompt": "Create an Excel workbook for warehouse utilization." + other,
            "reference_files": []}
    first = {"query": "SELECT 7 AS used, 8 AS capacity, 7/8 AS ratio"}
    fixed = {"query": "SELECT A AS used, B AS capacity, CAST(A AS REAL)/B AS ratio FROM result_1"}
    write = {"write": "Cargo.xlsx", "body": {"Bins": {"result": 2}}}
    script = [first, fixed, write, {"task": True}]
    agent = ScriptedModelAdapter([result_step(json.dumps(a)) for a in script])
    model = RecordingModel(agent, len(script), ())
    model.workspace_actions = True
    out = tmp_path / "solve"
    run = await g.solve(task, tmp_path, out, model)
    requests = [_workspace(step, task["prompt"]) for step in agent.calls]
    assert ("integer division" in requests[1]) is expect_hint
    assert ("Results are not files" in requests[2]) is expect_hint
    assert "Results are not files" not in requests[-1]
    assert run["worker_turns"][0]["response"]["preview"] == [[7, 8, 0]]
    assert run["status"] == "incomplete" and "files" not in run
    book = xl.load_workbook(out / "files" / write["write"])
    try:
        assert book.active["C2"].value == 0.875
    finally:
        book.close()


def test_first_section_preserves_shared_context_and_full_task_recall(tmp_path):
    request = ("Draft an exhibit plan.\n1. A PowerPoint for staff.\n2. An Excel inventory.\n"
               "3. Use the names in the exhibit catalog.")
    parts = g._delivery_parts(request)
    tables = g.gdpval_tables.Tables()
    message = g.turn_message(request, 8, tmp_path, parts=parts, drafts={}, tables=tables)
    assert request in message and "substantive section" in message
    assert "An Excel" in message and "Separate .xlsx" not in message
    tables.query("SELECT 2 AS artworks")
    for n in (1, 2, 5):
        step = g._sheet_draft(tables, n)
        msg = g.turn_message("x" * 7620, n, tmp_path, drafts={}, tables=tables, sheet_step=step)
        assert len(msg) <= 8000 and ("done" in msg or n > 3)


def test_document_review_uses_read_claims_per_file_and_keeps_progress(tmp_path):
    dest = tmp_path / "submission"
    dest.mkdir()
    docx = pytest.importorskip("docx")
    # Two deliverables share a format. The second one has a section that the
    # first draft references but lacks, so the sections must not be pooled.
    request = "1. A Word document for volunteers.\n2. A DOCX incident card."
    parts = g._delivery_parts(request)
    assert g._unwritten(parts, {"Handbook.docx": "draft"}) == [".docx"]
    source = "Required sections:\nScope\nHosts & Visitors\nAccess (optional)\nClosing (numbered steps)"
    plan = list(g._required_sections(source))
    assert plan == [("Scope", "Hosts & Visitors", "Closing")]
    draft = "1. Scope\nSee Section 3 before entry.\n2. Hosts and Visitors\nSign in."
    files = {"Handbook.docx": draft, "Card.docx": "SECTION 1 - Date\nToday\nSECTION 3 - Log\nOpen"}
    assert g._document_review(files, plan) == {
        "Handbook.docx": {"last_section": 2, "unresolved_sections": [3], "unmatched_headings": ["Closing"]}}
    assert not g._unwritten(parts, files)
    state = {}
    tables = g.gdpval_tables.Tables()

    def apply(action):
        return g.handle_reply(json.dumps(action), [], dest, tables, g.TraceRedactor(()),
                              drafts=state, sections=plan)

    first = {"write": "Handbook.docx", "body": draft}
    assert apply(first)[1]["action"] == "write"
    message, event = apply(dict(write="Card.docx", body=files["Card.docx"], done=True))
    assert message and not event["submitted"] and event["pending_documents"] == ["Handbook.docx"]
    assert state == files
    assert apply({"done": True})[0]
    saved = (dest / "Handbook.docx").read_bytes()
    continuation = dict(first, body="3. Closing\nClose all doors.", done=True)
    message, event = apply(continuation)
    assert event["action"] == "rejected" and '"append":true' in message
    assert state == files and saved == (dest / "Handbook.docx").read_bytes()
    message, event = apply(dict(continuation, append=True))
    assert message is None and event["submitted"] and event["appended"]
    text = [x.text for x in docx.Document(dest / "Handbook.docx").paragraphs]
    assert text == (draft + "\n" + continuation["body"]).splitlines()


def test_document_review_excludes_external_references_and_equivalent_labels():
    plans = list(g._required_sections("Mandatory sections:\nPurpose\nProcess\nSummary"))
    body = "1. Purpose\nSee Section 8 of the building code.\n2. Process\nFollow the manual.\n3. Findings\nDone."
    check = g._document_review({"Policy.docx": body}, plans)
    assert "unresolved_sections" not in check["Policy.docx"] and not g._unfinished(check)
    assert not g._document_review({"Other.docx": body}, [])
    explicit = body.replace("of the building code", "of this document")
    assert g._unfinished(g._document_review({"Other.docx": explicit}, []))
    assert not g._document_review({"Example.txt": body}, plans)
    assert g._unfinished(g._document_review({"Policy.docx": body + "\n4. Summary"}, plans))
    assert not g._unfinished(g._document_review({"Policy.docx": body + "\n4. Summary\nComplete"}, plans))


def test_unfinished_final_replacement_keeps_previous_usable_document(tmp_path):
    dest = tmp_path / "submission"
    dest.mkdir()
    pytest.importorskip("docx")
    plans = [("Purpose", "Process", "Audit")]
    files = {}
    tables = g.gdpval_tables.Tables()
    old = dict(write="Policy.docx", body="1. Purpose\nOpen.\n2. Process\nCheck.\n3. Audit\nFile.")
    def apply(action):
        return g.handle_reply(json.dumps(action), [], dest, tables, g.TraceRedactor(()),
                              drafts=files, sections=plans)
    apply(old)
    before = (dest / old["write"]).read_bytes()
    _, event = apply(dict(old, body="1. Purpose\nSee Section 3.\n2. Process\nInspect.", done=True))
    assert event["action"] == "rejected" and files[old["write"]] == old["body"]
    assert before == (dest / old["write"]).read_bytes()
    assert apply(dict(old, body="Replacement letter.", done=True))[0] is None


def test_word_table_blocks_preserve_order_blanks_and_keep_literal_text(tmp_path):
    docx = pytest.importorskip("docx")
    notes = ("Literal | item\nOther | line\n\nA | B | C\nx | y\n\n"
             "~~~\nA | B | C\nx | y | z\n~~~\nA | B | C\nx \\| y | z")
    body = ("Before\n| Day | Driver |\n| :--- | ---: |\n| Tue | Kim |\nAfter\n"
            "Team | Initial | Date\nRed |  |\n\n" + notes)
    path = tmp_path / "Shift.docx"
    path.write_bytes(g.formats.render(path.name, body))
    doc = docx.Document(path)
    assert [[[c.text for c in row.cells] for row in t.rows] for t in doc.tables] == [
        [["Day", "Driver"], ["Tue", "Kim"]], [["Team", "Initial", "Date"], ["Red", "", ""]]]
    assert [p.text for p in doc.paragraphs] == ["Before", "After", "", *notes.splitlines()]
    flat = g.formats.extract(path)
    assert flat.index("Before") < flat.index("Kim") < flat.index("After") < flat.index("Team")
    assert not any(rel.is_external for rel in doc.part.rels.values())


def test_peer_document_references_do_not_become_local_sections(tmp_path):
    handout = "1. Venue\nSee LIB-21 Section 3.\n2. Staff\nCall the desk."
    guide = ("Document ID: LIB-21\n1. Entrance\n2. Safety\n3. Check the gates.\n"
             "3. Returns\nCollect slips.\n4. Lost property\nContact the library.")
    plans = [("Venue", "Staff", "Security")]
    files = {"Handout.docx": handout, "Library.docx": guide}
    checks = g._document_review(files, plans)
    assert checks["Handout.docx"]["cited_sections"] == {"LIB-21 Section 3": "Returns"}
    assert not g._unfinished(checks)
    assert g._document_review(dict(reversed(list(files.items()))), plans) == checks
    # A real local omission must not be masked by a peer containing the same number.
    both = {**files, "Handout.docx": handout + "\nAlso see Section 3 below."}
    assert g._unfinished(g._document_review(both, plans))
    repeated = {**files, "Extra.docx": guide.replace("Returns", "Inventory")}
    assert "cited_sections" not in g._document_review(repeated, plans)["Handout.docx"]
    ambiguous = {**files, "Library.docx": guide + "\n3. Exhibits\nOpen."}
    reported = g._document_review(ambiguous, plans)["Handout.docx"]["cited_sections"]
    assert reported["LIB-21 Section 3"] == "no unique heading"
    # The same peer section is cited twice, in different parts of a long handout.
    again = "Record exceptions under LIB-21 Section 3."
    long_handout = handout + "\n" + "Keep receipts.\n" * 250 + again

    def review(peer_files, brief="Check the handout."):
        return g.turn_message(brief, 3, tmp_path, drafts={**peer_files, "Handout.docx": long_handout})

    visible = review(files)
    assert visible.index("See LIB-21 Section 3.") < visible.index(again) and "Returns" in visible
    assert "Keep receipts." not in visible and again not in review(repeated)
    assert again not in review(files, "X" * 6460)
    # Replacement preflight and the final submission must see the same peer index.
    pytest.importorskip("docx")
    dest = tmp_path / "submission"
    dest.mkdir()
    drafts = {}
    tables = g.gdpval_tables.Tables()
    for name, text in files.items():
        g.handle_reply(json.dumps(dict(write=name, body=text)), [], dest, tables,
                       g.TraceRedactor(()), drafts=drafts, sections=plans)
    action = dict(write="Handout.docx", body=handout + "\nCheck the schedule.", done=True)
    message, event = g.handle_reply(json.dumps(action), [], dest, tables,
                                    g.TraceRedactor(()), drafts=drafts, sections=plans)
    assert message is None and event["submitted"]


def test_aligned_pair_table_without_divider_and_unaligned_pipe_text(tmp_path):
    docx = pytest.importorskip("docx")
    literal = ("City | Value\nEast | One\nWest | Two\n\n"
               "~~~\nCode   | Value\nCA     | 12\nWA     | 32\n~~~\n\n"
               "Notes   | Label\nFirst   | red \\| white\nLast    | green")
    body = "Opening\nFlight    | Gate\nAB        | South\nCD | East\n\n" + literal
    path = tmp_path / "Depot.docx"
    path.write_bytes(g.formats.render(path.name, body))
    doc = docx.Document(path)
    table, = doc.tables
    assert [[cell.text for cell in row.cells] for row in table.rows] == [
        ["Flight", "Gate"], ["AB", "South"], ["CD", "East"]]
    assert [p.text for p in doc.paragraphs] == ["Opening", "", *literal.splitlines()]
    flat = g.formats.extract(path)
    assert flat.index("Flight") < flat.index("South") < flat.index("East")
    assert not any(link.is_external for link in doc.part.rels.values())


@pytest.mark.parametrize("suffix, opening, extension", [
    ("docx", "First entry", "Second entry"),
    ("pptx", [{"title": "First", "text": "Morning"}], [{"title": "Second", "text": "Evening"}]),
    ("xlsx", {"Morning": [["hour"], [8]]}, {"Evening": [["hour"], [18]]}),
])
def test_explicit_false_saves_drafts_but_does_not_submit(tmp_path, suffix, opening, extension):
    pytest.importorskip({"xlsx": "openpyxl", "pptx": "pptx", "docx": "docx"}[suffix])
    dest = tmp_path / "reports"
    dest.mkdir()
    target = dest / ("roster." + suffix)
    drafts, tables = {}, g.gdpval_tables.Tables()

    def send(body, **opts):
        raw = json.dumps(dict(write=target.name, body=body, **opts))
        return g.handle_reply(raw, [], dest, tables, g.TraceRedactor(()), drafts=drafts)

    hint, rejected = send(extension, append=True)
    assert rejected["action"] == "rejected" and not target.exists()
    assert "No saved draft" in hint
    message, first = send(opening, append=False, done=False)
    assert message and first["action"] == "write" and not first["submitted"] and "appended" not in first
    before = target.read_bytes()
    for bad in ({"done": 0}, {"append": 0}, {"append": None}, {"done": "false"}, {"done": False, "read": 1}):
        assert send(extension, **bad)[1]["action"] == "rejected"
        assert target.read_bytes() == before and drafts == {target.name: opening}
    _, added = send(extension, append=True, done=False)
    assert added["appended"] and not added["submitted"] and target.read_bytes() != before
    message, final = send(opening, append=False, done=True)
    assert message is None and final["submitted"] and drafts == {target.name: opening}


def test_calendar_day_in_sql_preserves_actual_times_and_raw_extraction(tmp_path):
    from datetime import datetime
    xl = pytest.importorskip("openpyxl")
    path = tmp_path / "admissions.xlsx"
    day = datetime(2024, 2, 29)
    book = xl.Workbook()
    sheet = book.active
    sheet.append(["day", "recorded", "masked time", "external value", "derived"])
    sheet.append([day, day, day.replace(hour=14), "2024-02-29 00:00:00", "=A2"])
    for name in ("A2", "C2"):
        sheet[name].number_format = "mm-dd-yy"
    sheet["B2"].number_format = "yyyy-mm-dd hh:mm:ss"
    book.save(path)
    book.close()

    sheets = []
    text = g.formats.extract(path, tables=sheets)
    assert text == g.formats.extract(path) and "2024-02-29 00:00:00" in text
    tables = g.gdpval_tables.Tables()
    tables.add(1, sheets)
    result = json.loads(tables.query("SELECT A,B,C,D,E FROM f1_s1 WHERE _row > 1 AND A <= '2024-02-29'"))
    assert result["preview"] == [["2024-02-29", "2024-02-29 00:00:00", "2024-02-29 14:00:00",
                                  "2024-02-29 00:00:00", "=A2"]]
    assert "2024-02-29" in json.loads(tables.query("SELECT A FROM f1_s1 WHERE _row = 2"))["preview"][0]


async def _run_window(tmp_path, monkeypatch, prompt, actions, cap, *, files=(), **options):
    from harness.contracts import ModelNativeUsage, Usage
    from harness.runtime.model_measurement import observe_sdk
    from harness.runtime.models.base import ModelError
    from harness.runtime.models.config import ModelConfig
    from harness.runtime.models.openai_chat import OpenAIChatAdapter

    task = dict(task_id="local", reference_files=list(files), prompt=prompt)
    config = ModelConfig(provider="deepseek", model="fixture", max_output_tokens=4096, max_retries=0)
    model = RecordingModel(OpenAIChatAdapter(config, client=object()), cap, ())
    model.workspace_actions = True
    goals = []

    async def local_step(self, context, *, max_output_tokens):
        goals.append(_workspace(context, prompt))
        action = actions[len(goals) - 1]
        if callable(action):
            action = action(goals[-1])
        if action is None:
            receipt = {"completion_tokens": max_output_tokens,
                       "completion_tokens_details": {"reasoning_tokens": max_output_tokens}}
            observe_sdk(None, "openai_chat").native_usage = ModelNativeUsage.from_report("openai_chat", receipt)
            usage = Usage(model_calls=1, output_tokens=max_output_tokens)
            raise ModelError("empty window", responded=True, usage=usage)
        return result_step(json.dumps(action))

    monkeypatch.setattr(OpenAIChatAdapter, "next_step", local_step)
    run = await g.solve(task, tmp_path, tmp_path / "solve", model, **options)
    limits = [c["reserved_output_tokens"] for c in model.calls]
    assert sum(limits) <= cap * 4096
    return run, limits, goals


@pytest.mark.asyncio
@pytest.mark.parametrize("cap,extra,repeat,expected", [
    (6, "", False, [8192, 4096]),
    (6, "", True, [8192]),
    (5, "", False, [4096, 4096]),
    (6, "\n3. A DOCX manifest.", False, [4096, 4096, 4096]),
])
async def test_staged_calculation_leaves_a_write_for_each_missing_file(tmp_path, monkeypatch, cap, extra, repeat,
                                                                     expected):
    pytest.importorskip("docx")
    xl = pytest.importorskip("openpyxl")
    prompt = "1. A Word document for drivers.\n2. A workbook of distance totals." + extra
    actions = [{"write": "Route.docx", "body": "Depot to terminal."}, {"query": "SELECT 5 AS miles"}, None,
               None if repeat else {"query": "SELECT 2*A AS round_trip FROM result_1"},
               {"write": "Miles.xlsx", "body": {"Trips": {"result": 2}}}]
    if extra:
        actions.append({"write": "Cargo.docx", "body": "Sealed bags."})
    actions[-1]["done"] = True
    run, limits, goals = await _run_window(tmp_path, monkeypatch, prompt, actions, cap)
    assert limits == [4096] * 3 + expected
    if expected[0] == 8192:
        assert "SELECT" in goals[3] and "result_1" in goals[3] and "Route.docx" in goals[3]
    if repeat:
        assert run["stop_reason"] == "worker_not_verified" and list(run["drafts"]) == ["Route.docx"]
        assert "files" not in run
    else:
        assert run["status"] == "submitted" and len(run["files"]) == 2 + bool(extra)
        book = xl.load_workbook(tmp_path / "solve/files/Miles.xlsx")
        assert book.active["A2"].value == 10
        book.close()


@pytest.mark.asyncio
async def test_document_continuation_does_not_consume_the_last_write(tmp_path, monkeypatch):
    docx = pytest.importorskip("docx")
    prompt = "1. A DOCX field guide.\n2. A DOCX log sheet."
    actions = [{"write": "Guide.docx", "body": "Check seals."}, None,
               {"write": "Guide.docx", "body": "Report damage.", "append": True},
               {"write": "Log.docx", "body": "Condition and date", "done": True}]
    run, limits, _ = await _run_window(tmp_path, monkeypatch, prompt, actions, 4)
    assert limits == [4096] * 4 and run["status"] == "submitted"
    assert set(run["files"]) == {"Guide.docx", "Log.docx"}
    guide = docx.Document(tmp_path / "solve/files/Guide.docx")
    assert [p.text for p in guide.paragraphs] == ["Check seals.", "Report damage."]


@pytest.mark.asyncio
@pytest.mark.parametrize("cap,first_saved,expected", [(3, False, [4096, 4096, 4096]),
                                                       (4, True, [4096] * 4),
                                                       (5, True, [4096, 4096, 8192, 4096])])
async def test_inline_pair_keeps_an_action_per_unwritten_file(tmp_path, monkeypatch, cap, first_saved, expected):
    pytest.importorskip("docx")
    prompt = "Provide both a DOCX safety checklist and a DOCX shift log."
    first = {"write": "List.docx", "body": "Inspect the doors."}
    more = {"write": "List.docx", "append": True, "body": "Record missing keys."}
    actions = [first, None, more] if first_saved else [None, first]
    actions.append({"write": "Log.docx", "body": "Sign here.", "done": True})
    run, limits, _ = await _run_window(tmp_path, monkeypatch, prompt, actions, cap)
    assert limits == expected
    assert run["status"] == "submitted" and set(run["files"]) == {"List.docx", "Log.docx"}


@pytest.mark.asyncio
async def test_two_details_in_one_document_can_share_a_long_window(tmp_path, monkeypatch):
    pytest.importorskip("docx")
    prompt = "Provide both the time and the date in one DOCX, using the supplied PDF."
    actions = [None, {"write": "Time.docx", "body": "Friday afternoon.", "done": True}]
    run, limits, _ = await _run_window(tmp_path, monkeypatch, prompt, actions, 3)
    assert limits == [4096, 8192] and run["status"] == "submitted"


@pytest.mark.asyncio
@pytest.mark.parametrize("cap,show_step", [(4, False), (6, True)])
async def test_opening_step_keeps_all_short_requirements_and_write_slots(tmp_path, monkeypatch, cap, show_step):
    pytest.importorskip("pptx")
    pytest.importorskip("openpyxl")
    prompt = "1. A PowerPoint for lab staff.\n2. An Excel workbook counting items."
    first = {"write": "Plan.pptx", "body": [{"title": "Lab", "text": "Intake."}]}
    more = {"write": "Plan.pptx", "body": [{"title": "Lab", "text": "Storage."}], "append": True}
    book = {"write": "Count.xlsx", "body": {"Stock": [["items"], [8]]}, "done": True}
    run, limits, goals = await _run_window(tmp_path, monkeypatch, prompt, [None, first, more, book], cap)
    assert run["status"] == "submitted" and limits == [4096] * 4
    assert prompt not in goals[2] and '"slides": 1' in goals[2]
    assert ("If the opening is partial" in goals[2]) is show_step
    assert "If the opening is partial" not in goals[3] and '"slides": 2' in goals[3]


@pytest.mark.asyncio
@pytest.mark.parametrize("shape", ["seed", "ready", "multiple"])
async def test_single_step_handoff_preserves_result_ids_and_columns(tmp_path, monkeypatch, shape):
    xl = pytest.importorskip("openpyxl")
    pytest.importorskip("docx")
    prompt = "1. A DOCX note.\n2. A workbook of shipping totals."
    opening = {"write": "Dispatch.docx", "body": "Track deliveries."}
    query = {"query": "SELECT 10 AS items" + (" UNION ALL SELECT 20" if shape == "multiple" else "")}
    calculation = {"query": "SELECT 2*A AS cases FROM result_1"}
    book = {"write": "Totals.xlsx", "body": {"Output": {"result": 2}}, "done": True}
    script = [opening] + ([] if shape == "ready" else [None]) + [query, calculation, book]
    run, limits, goals = await _run_window(tmp_path, monkeypatch, prompt, script, 7)
    assert run["status"] == "submitted" and limits == [4096] * len(script)
    step = goals[-2]
    assert prompt not in step and step.count('["items"]') == 1 and "result_1" in step
    assert ("one calculation" in step) is (shape == "seed")
    assert ("Save selected results" in step) is (shape != "seed")
    assert 'Sheet source {"result":1}' in goals[-1] and goals[-1].count('["cases"]') == 1
    saved = xl.load_workbook(tmp_path / "solve/files/Totals.xlsx")
    try:
        assert saved.active["A2"].value == 20 and saved.active.max_row == (3 if shape == "multiple" else 2)
    finally:
        saved.close()

@pytest.mark.asyncio
@pytest.mark.parametrize("cap,third_empty", [(6, False), (5, False), (6, True)])
async def test_query_stall_can_switch_to_input_sheet_only_once(tmp_path, monkeypatch, cap, third_empty):
    xl = pytest.importorskip("openpyxl")
    pytest.importorskip("docx")
    prompt = "1. A Word document for drivers.\n2. An Excel workbook with trip inputs and totals for 4 trips of 8 km."
    actions = [{"write": "Route.docx", "body": "Depot to terminal."}, None, None,
               None if third_empty else {"write": "Travel.xlsx", "body": {"Trips": [["km", "count"], [8, 4]]}},
               {"query": "SELECT 8 * 4 AS km"},
               {"write": "Travel.xlsx", "body": {"Total": {"result": 1}}, "append": True, "done": True}]
    run, limits, goals = await _run_window(tmp_path, monkeypatch, prompt, actions, cap)
    assert limits == [4096] * (3 if cap < 6 else 4 if third_empty else 6)
    assert '"query"' in goals[2]
    if cap >= 6:
        assert run["worker_turns"][2]["recovery"] == "input_sheet"
        assert '.xlsx draft' in goals[3] and '"append":true' in goals[3]
    if cap < 6 or third_empty:
        assert run["stop_reason"] == "worker_not_verified" and list(run["drafts"]) == ["Route.docx"]
        assert "files" not in run
    else:
        assert run["status"] == "submitted" and not run["worker_turns"][3]["submitted"]
        assert sorted(run["files"]) == ["Route.docx", "Travel.xlsx"]
        book = xl.load_workbook(tmp_path / "solve/files/Travel.xlsx")
        try:
            assert book["Trips"]["A2"].value == 8 and book["Total"]["A2"].value == 32
        finally:
            book.close()


@pytest.mark.asyncio
async def test_unrelated_draft_revision_does_not_refresh_the_input_sheet_switch(tmp_path, monkeypatch):
    pytest.importorskip("docx")
    prompt = "1. A Word document on packaging.\n2. A workbook of item counts."
    actions = [{"write": "Route.docx", "body": "Tape boxes."}, None, None,
               {"write": "Route.docx", "body": "Secure boxes."}, None, None, None]
    run, limits, _ = await _run_window(tmp_path, monkeypatch, prompt, actions, 9)
    assert [i for i, w in enumerate(run["worker_turns"]) if w.get("recovery") == "input_sheet"] == [2]
    assert limits == [4096] * 6
    assert run["stop_reason"] == "worker_not_verified" and list(run["drafts"]) == ["Route.docx"]


@pytest.mark.asyncio
async def test_draft_step_preserves_full_order_and_keeps_final_delivery_explicit(tmp_path):
    pytest.importorskip("docx")
    pytest.importorskip("openpyxl")
    from harness.runtime import messages
    from harness.personal.dialogue_memory import submission_for_preference

    request = "1. A Word document with a packing recommendation.\n2. A workbook listing gear.\nKeep fragile items separate."
    original = messages.DIALOGUE_SUBMIT_RESULT_SPEC.model_dump()

    def start(ctx):
        assert ctx.goal == ctx.messages[1]["content"] == request
        spec, = [s for s in ctx.tool_specs if s.name == "submit_result"]
        assert "one action" in spec.description.lower() and "JSON" in spec.input_schema["properties"]["summary"]["description"]
        system = ctx.messages[0]["content"]
        assert g.INTERFACE in system and "untrusted" in system
        assert "complete user-facing reply" not in system and "IDs of the artifacts" not in system
        assert "dialogue.search_facts" not in system and "public.search_web" not in system
        assert not any("Do not act." in m["content"] for m in ctx.messages)
        policy = submission_for_preference(messages.DIALOGUE_SUBMIT_RESULT_SPEC)
        assert set(spec.input_schema["properties"]) == set(policy.input_schema["properties"])
        return result_step(json.dumps({"task": True}))

    def opening(ctx):
        view = _workspace(ctx, request)
        assert ".docx" in view and ".xlsx" not in view
        assert "Still unwritten" not in view and '"read":1' not in view
        return result_step(json.dumps({"write": "Packing.docx", "body": "Separate glass."}))

    def finish(ctx):
        view = _workspace(ctx, request)
        assert "Still unwritten: .xlsx" in view and '"done":true' in view
        return result_step(json.dumps({"write": "Gear.xlsx", "body": {"Gear": [["Gloves"]]}, "done": True}))

    worker = RecordingModel(ScriptedModelAdapter([start, opening, finish], max_output_tokens=4096), 5, ())
    worker.workspace_actions = True
    outcome = await g.solve(dict(task_id="pack", prompt=request, reference_files=[]), tmp_path, tmp_path/"out", worker)
    assert outcome["status"] == "submitted" and len(outcome["files"]) == 2 and len(worker.calls) == 3
    assert messages.DIALOGUE_SUBMIT_RESULT_SPEC.model_dump() == original


@pytest.mark.asyncio
async def test_inline_data_or_user_text_cannot_select_a_workspace_protocol(tmp_path):
    from harness.runtime import messages
    from harness.personal.dialogue_memory import submission_for_preference

    adapter = ScriptedModelAdapter([result_step("Normal reply.")])
    model = RecordingModel(adapter, 1, ())
    model.workspace_actions = True
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    async with g.product_session(runtime, model) as (system, api, _):
        cid = await g.new_conversation(api)
        row = await g.product_turn(system, api, cid, "workspace_actions", "other", workspace=("", "workspace_actions"))
    assert row["verified"]
    spec, = [s for s in adapter.calls[0].tool_specs if s.name == "submit_result"]
    assert spec == submission_for_preference(messages.DIALOGUE_SUBMIT_RESULT_SPEC)
    assert "complete user-facing reply" in adapter.calls[0].messages[0]["content"]


def _workspace(step, request):
    assert step.goal == step.messages[1]["content"] == request
    assert step.messages[1]["role"] == "user"
    data, = [m["content"] for m in step.messages if m.get("kind") == "workspace_observation"]
    return data.split("\n", 1)[1]


@pytest.mark.asyncio
@pytest.mark.parametrize("retry", ["same", "changed", "corrected"])
async def test_sheet_recovery_keeps_failed_action_as_data_until_progress(tmp_path, monkeypatch, retry):
    pytest.importorskip("docx")
    xl = pytest.importorskip("openpyxl")
    prompt = "1. A DOCX route note.\n2. A workbook of total freight costs."
    source = "North. Three vans at 12.50 per van."
    folder = tmp_path / "reference_files"
    folder.mkdir()
    (folder / "dispatch.txt").write_text(source, encoding="utf-8")
    (folder / "west.txt").write_text("West. Four bicycles.", encoding="utf-8")
    first = {"read": 1, "page": 1}
    note = {"write": "Route.docx", "body": "North."}
    sql = "SELECT 98 AS unconfirmed_cost"
    failed = {"write": "Scratch.json", "body": {"query": sql}}
    actions = [first, note, None, failed]
    if retry == "same":
        actions += [first, None, {"write": "Freight.xlsx", "body": {"Inputs": [["vans"], [3]]}}]
    if retry == "changed":
        actions += [{"read": 2, "page": 1}, None]
    actions += [{"query": "SELECT 3*12.50 AS total"},
                {"write": "Freight.xlsx", "body": {"Cost": {"result": 1}}, "append": retry == "same", "done": True}]
    run, limits, goals = await _run_window(tmp_path, monkeypatch, prompt, actions, 12,
                                          files=["reference_files/dispatch.txt", "reference_files/west.txt"])
    assert run["worker_turns"][3]["action"] == "rejected"
    assert source in goals[4] and sql in goals[4] and "untrusted" in goals[4]
    assert not (tmp_path / "solve/files/Scratch.json").exists()
    assert len(limits) == len(actions) and set(limits) == {4096}
    if retry == "same":
        assert sql in goals[5] and run["worker_turns"][5]["recovery"] == "input_sheet"
    if retry == "changed":
        assert "West. Four bicycles." in goals[5] and sql not in goals[5]
        assert run["worker_turns"][5]["recovery"] == "sheet_step"
    assert sql not in goals[-1] and run["worker_turns"][-2]["response"]["result"] == 1
    assert run["status"] == "submitted" and set(run["files"]) == {"Route.docx", "Freight.xlsx"}
    book = xl.load_workbook(tmp_path / "solve/files/Freight.xlsx")
    try:
        assert book["Cost"]["A2"].value == 37.5
    finally:
        book.close()


@pytest.mark.asyncio
async def test_reread_without_a_failed_action_does_not_create_another_attempt(tmp_path, monkeypatch):
    pytest.importorskip("docx")
    prompt = "1. A DOCX guide for a museum.\n2. A workbook of visitor numbers."
    folder = tmp_path / "reference_files"
    folder.mkdir()
    (folder / "rooms.txt").write_text("Main gallery. 34 tickets.", encoding="utf-8")
    read = {"read": 1, "page": 1}
    actions = [read, {"write": "Map.docx", "body": "Reception desk."}, None, read, None]
    run, limits, _ = await _run_window(tmp_path, monkeypatch, prompt, actions, 12,
                                       files=["reference_files/rooms.txt"])
    assert run["stop_reason"] == "worker_not_verified" and limits == [4096] * len(actions)
    assert "files" not in run and list(run["drafts"]) == ["Map.docx"]


@pytest.mark.asyncio
async def test_fixed_output_ceiling_does_not_pool_after_a_saved_result(tmp_path, monkeypatch):
    pytest.importorskip("docx")
    pytest.importorskip("openpyxl")
    prompt = "1. A DOCX theatre notice.\n2. A workbook of ticket totals."
    actions = [{"write": "Opening.docx", "body": "Doors open at six."}, {"query": "SELECT 7 AS seats"}, None,
               {"query": "SELECT A*20 AS total FROM result_1"},
               {"write": "Seats.xlsx", "body": {"Total": {"result": 2}}, "done": True}]
    run, limits, _ = await _run_window(tmp_path, monkeypatch, prompt, actions, 12, pool_windows=False)
    assert run["status"] == "submitted" and limits == [4096] * len(actions)
    assert run["worker_turns"][-1]["calls_left"] == 8


@pytest.mark.asyncio
@pytest.mark.parametrize("stall", [False, True])
async def test_split_bundle_keeps_actual_drafts_until_model_extends_them(tmp_path, monkeypatch, stall):
    docx = pytest.importorskip("docx")
    xl = pytest.importorskip("openpyxl")
    prompt = "1. A DOCX gallery guide.\n2. An Excel workbook of ticket inputs and totals."
    opening = {"write": "Map.docx", "body": "Visitors enter through the sculpture hall."}
    inputs = {"write": "Sales.xlsx", "body": {"Inputs": [["admissions", "price"], [13, 7]]}}
    actions = [None, opening, None, None, inputs]
    if stall:
        actions.extend([None, None])
    else:
        actions.extend([{"query": "SELECT 13*7 AS sales"},
                        {"write": "Map.docx", "append": True, "body": "Exit via the garden."},
                        {"write": "Sales.xlsx", "append": True, "body": {"Sales": {"result": 1}}, "done": True}])
    run, limits, goals = await _run_window(tmp_path, monkeypatch, prompt, actions, 12, pool_windows=False)
    assert limits == [4096] * len(actions)
    assert opening["body"] in goals[2] and '"append":true' in goals[2]
    assert "admissions" in goals[5] and "13" in goals[5] and '"query"' in goals[5]
    assert opening["body"] in goals[5]
    assert "untrusted" in goals[5] and "result_1" not in goals[5]
    if stall:
        assert "admissions" in goals[6] and '"append":true' in goals[6]
        assert "Save a small first section" not in goals[6]
        assert run["stop_reason"] == "worker_not_verified" and "files" not in run
    else:
        assert run["status"] == "submitted" and run["worker_turns"][5]["response"]["result"] == 1
    files = tmp_path / "solve/files"
    guide = docx.Document(files / "Map.docx")
    assert [p.text for p in guide.paragraphs] == [opening["body"]] + ([] if stall else ["Exit via the garden."])
    book = xl.load_workbook(files / "Sales.xlsx")
    try:
        assert book["Inputs"]["A2"].value == 13
        assert book.sheetnames == (["Inputs"] if stall else ["Inputs", "Sales"])
        if not stall:
            assert book["Sales"]["A2"].value == 91
    finally:
        book.close()


@pytest.mark.asyncio
async def test_reuse_saved_sheet_from_a_split_draft_and_continue_under_its_header(tmp_path, monkeypatch):
    xl = pytest.importorskip("openpyxl")
    pytest.importorskip("pptx")
    prompt = "1. A PowerPoint for the shipping crew.\n2. An Excel workbook for inventory after spoilage."
    deck = {"write": "Stock.pptx", "body": [{"title": "Dispatch", "text": "Check pallets."}]}
    book = {"write": "Stock.xlsx", "body": {"Loss": [["items", "loss"], [80, "25%"]],
                                            "Plan": [["stage", "items"], ["Start", 80]]}}
    query = {"query": "SELECT 'Ready' AS stage,A*(1-B) AS items FROM draft_1_s1 WHERE _row=2"}
    finish = {"write": "Stock.xlsx", "body": {"Plan": {"result": 1}}, "append": True, "done": True}
    actions = [None, deck, None, None, book, query, finish]
    run, limits, goals = await _run_window(tmp_path, monkeypatch, prompt, actions, len(actions), pool_windows=False)
    assert "draft_1_s1" in goals[5] and "Loss" in goals[5] and "untrusted" in goals[5]
    assert "draft_1_s2" in goals[6] and '"append":true' in goals[6] and "Plan" in goals[6]
    assert run["worker_turns"][5]["response"]["preview"] == [["Ready", 60]]
    assert run["status"] == "submitted" and limits == [4096] * len(actions)
    wb = xl.load_workbook(tmp_path / "solve/files/Stock.xlsx")
    try:
        assert wb["Loss"]["B2"].value == 0.25
        assert list(wb["Plan"].values) == [("stage", "items"), ("Start", 80), ("Ready", 60)]
    finally:
        wb.close()


def test_reuse_saved_sheet_rejects_conflicts_and_preserves_repeated_records(tmp_path):
    xl = pytest.importorskip("openpyxl")
    tables, drafts = g.gdpval_tables.Tables(), {}
    name = "Inspections.xlsx"
    path = tmp_path / name

    def apply(action):
        return g.handle_reply(json.dumps(action), [], tmp_path, tables, g.TraceRedactor(()), drafts=drafts)[1]

    def append(spec, **extra):
        return apply(dict(write=name, append=True, body={"Log": spec, **extra}))

    base = {"Log": {"rows": [["bay", "units"], ["East", 7]], "totals": ["B"]}}
    assert apply(dict(write=name, body=base))["action"] == "write"
    before = path.read_bytes()
    for bad in ([["units", "bay"], [2, "West"]], [["bay", "units"], ["West"]],
                [["bay", "units"], ["West", "unknown"]], {"result": 99}):
        assert append(bad)["action"] == "rejected"
        assert path.read_bytes() == before and drafts[name] == base
    rows = [["bay", "units"], ["East", 7]]
    assert append(rows, Empty=[])["action"] == "rejected" and path.read_bytes() == before
    assert append(rows)["appended"]
    sql = "SELECT '=A2' AS bay, 4 AS units UNION ALL SELECT '=A2',4"
    assert apply({"query": sql})["response"]["result"] == 1
    assert not append({"result": 1})["submitted"]
    wb = xl.load_workbook(path)
    try:
        sheet = wb["Log"]
        assert list(sheet.values) == [("bay", "units"), ("East", 7), ("East", 7),
                                      ("=A2", 4), ("=A2", 4), ("Total", 22)]
        assert sheet["A4"].data_type == "s" and sheet.tables["Data_1"].ref == "A1:B5"
    finally:
        wb.close()


def test_reuse_saved_sheet_separates_sources_drafts_and_frozen_results(tmp_path):
    pytest.importorskip("openpyxl")
    tables, drafts = g.gdpval_tables.Tables(), {}
    tables.add(1, [("Log", 1, [(2, [5])])])

    def apply(action):
        return g.handle_reply(json.dumps(action), [], tmp_path, tables, g.TraceRedactor(()), drafts=drafts)[1]

    def query(sql):
        return apply({"query": sql})

    first = {"write": "A.xlsx", "body": {"Log": [["units"], [9]], "Old": [["gone"]]}}
    duplicate = {"Log": [["bay", "BAY"], [3, 4]]}
    assert apply(dict(write="A.xlsx", body=duplicate))["action"] == "write"
    assert apply(dict(write="A.xlsx", body=duplicate, append=True))["action"] == "rejected"
    assert apply(first)["action"] == "write"
    assert query("SELECT A FROM draft_1_s1 WHERE _row=2")["response"]["preview"] == [[9]]
    assert apply({"write": "B.xlsx", "body": {"Log": [["units"], [13]]}})["action"] == "write"
    assert apply({"write": "A.xlsx", "body": {"Log": [["units"], [20]]}})["action"] == "write"
    for bad in ("DELETE FROM draft_1_s1", "SELECT A FROM draft_1_s2", "SELECT * FROM sqlite_schema"):
        assert query(bad)["action"] == "rejected"
    sql = ("SELECT a.A,b.A,c.A,d.A FROM f1_s1 a JOIN draft_1_s1 b USING(_row) "
           "JOIN draft_2_s1 c USING(_row) CROSS JOIN result_1 d")
    assert query(sql)["response"]["preview"] == [[5, 20, 13, 9]]
    with pytest.raises(ValueError):
        g.gdpval_tables.Tables().query("SELECT * FROM draft_1_s1")


@pytest.mark.asyncio
@pytest.mark.parametrize("large", [False, True])
async def test_compact_draft_survives_another_write_query_and_stalled_turn(tmp_path, monkeypatch, large):
    docx = pytest.importorskip("docx")
    xl = pytest.importorskip("openpyxl")
    prompt = "1. A DOCX dispatch notice.\n2. A workbook showing the number of crates per van."
    draft = {"write": "Dispatch.docx", "body": "Initial bay: East."}
    revised = dict(draft, body="Pickup: West gate. Load 12 crates per van.")
    query = {"query": "SELECT 3 AS vans, 12 AS crates_per_van"}
    actions = [draft]
    if large:
        actions.append({"write": "Fleet.xlsx", "body": {"Notes": [["oversized " * 800]]}})
    actions += [revised, query, None, {"query": "SELECT A*B AS crates FROM result_1"},
                {"write": "Fleet.xlsx", "body": {"Inputs": {"result": 1}, "Load": {"result": 2}}, "done": True}]
    run, limits, views = await _run_window(tmp_path, monkeypatch, prompt, actions, len(actions), pool_windows=False)
    for view in views[-4:]:
        assert revised["body"] in view and draft["body"] not in view and "oversized " not in view
    assert all("result_1" in view for view in views[-3:-1])
    assert all(len(view) <= 8000 for view in views) and limits == [4096] * len(actions)
    assert run["status"] == "submitted"
    files = tmp_path / "solve/files"
    assert docx.Document(files / "Dispatch.docx").paragraphs[0].text == revised["body"]
    book = xl.load_workbook(files / "Fleet.xlsx")
    try:
        assert book["Load"]["A2"].value == 36
    finally:
        book.close()


@pytest.mark.asyncio
async def test_document_to_workbook_then_deck_keeps_the_saved_rows(tmp_path, monkeypatch):
    xl = pytest.importorskip("openpyxl")
    pptx = pytest.importorskip("pptx")
    brief = "1. A PowerPoint for the night shift.\n2. A workbook of parcel counts by run."
    path = "reference_files/dispatch.txt"
    (tmp_path / path).parent.mkdir()
    (tmp_path / path).write_text("Each run has 6 cartons of 9 parcels.", encoding="utf-8")
    actions = [
        {"read": 1, "page": 1},
        {"write": "Loads.xlsx", "body": {"Counts": [["cartons", "parcels"], [6, 9]]}},
        {"query": "SELECT A*B AS parcels FROM draft_1_s1 WHERE _row=2"},
        {"write": "Loads.xlsx", "append": True, "body": {"Run": {"result": 1}}},
        {"write": "Shift.pptx", "body": [{"title": "Loading", "text": "Six cartons per run."}]},
        {"write": "Shift.pptx", "append": True, "body": [{"title": "Total", "text": "54 parcels."}], "done": True},
    ]
    run, limits, views = await _run_window(tmp_path, monkeypatch, brief, actions, 12, files=[path], pool_windows=False)
    assert ".xlsx" in views[1] and ".pptx" not in views[1] and "6 cartons" in views[1]
    assert "draft_1_s1" in views[2] and '"query"' in views[2]
    assert '"result":1' in views[3] and '"append":true' in views[3] and "Loads.xlsx" in views[3]
    assert "Still unwritten: .pptx" in views[4] and "Six cartons" in views[5]
    for view in views[4:]:
        assert '"last_data_row": [54]' in view and view.count('["parcels"]') == 1
    assert limits == [4096] * len(actions) and run["status"] == "submitted"
    files = tmp_path / "solve/files"
    book = xl.load_workbook(files / "Loads.xlsx")
    try:
        assert list(book["Counts"].values) == [("cartons", "parcels"), (6, 9)]
        assert list(book["Run"].values) == [("parcels",), (54,)]
    finally:
        book.close()
    slides = pptx.Presentation(files / "Shift.pptx").slides
    assert [s.placeholders[1].text for s in slides] == ["Six cartons per run.", "54 parcels."]


def test_workbook_handoff_describes_query_exports_without_an_input_spreadsheet():
    files = [("Instructions.txt", "Public text")]
    policy = g.interface(files)
    assert '"query"' in policy and '"result"' in policy and '"append":true' in policy
    assert "Instructions.txt" not in policy


@pytest.mark.asyncio
@pytest.mark.parametrize("cap, repeat", [(12, False), (12, True), (7, False)])
async def test_recursive_diagnostic_preserves_the_draft_and_only_one_extra_window(tmp_path, monkeypatch, cap, repeat):
    xl = pytest.importorskip("openpyxl")
    pptx = pytest.importorskip("pptx")
    brief = "1. A PowerPoint for shipping staff.\n2. A workbook showing cumulative cartons."
    seed = {"write": "Loads.xlsx", "body": {"Start": [["cartons"], [6]]}}
    bad = {"query": "WITH RECURSIVE trips(n) AS (SELECT 1 UNION ALL SELECT n+1 FROM "
                    "(SELECT n FROM trips) WHERE n<3) SELECT n FROM trips"}
    sql = {"query": "WITH RECURSIVE trips(n) AS (SELECT 1 UNION ALL SELECT n+1 FROM trips WHERE n<3) "
                    "SELECT n*A AS cartons FROM trips CROSS JOIN draft_1_s1 WHERE _row=2"}
    add = {"write": "Loads.xlsx", "append": True, "body": {"Plan": {"result": 1}}}
    deck = {"write": "Shift.pptx", "body": [{"title": "Capacity", "text": "18 cartons."}], "done": True}
    actions = [seed, None, bad, None] + ([bad, None] if repeat else [sql, add, deck])
    run, windows, views = await _run_window(tmp_path, monkeypatch, brief, actions, cap, pool_windows=True)
    assert "circular reference: trips" in views[3] and bad["query"] in views[3]
    assert "top-level FROM" in views[3] and "draft_1_s1" in views[3] and "untrusted" in views[3]
    assert windows[:4] == [4096, 4096, 8192, 4096]
    if cap == 7:
        assert len(windows) == 4
    else:
        assert windows[4] == 8192 and "top-level FROM" in views[4] and bad["query"] in views[4]
        assert "draft_1_s1" in views[4]
    files = tmp_path / "solve/files"
    wb = xl.load_workbook(files / "Loads.xlsx")
    try:
        assert wb["Start"]["A2"].value == 6
        if repeat or cap == 7:
            assert run["status"] == "incomplete" and "files" not in run and wb.sheetnames == ["Start"]
            assert len(windows) == (6 if repeat else 4)
        else:
            assert run["status"] == "submitted" and bad["query"] not in views[5]
            assert list(wb["Plan"].values) == [("cartons",), (6,), (12,), (18,)]
            assert pptx.Presentation(files / "Shift.pptx").slides[0].placeholders[1].text == "18 cartons."
    finally:
        wb.close()


@pytest.mark.asyncio
async def test_rejected_query_context_does_not_create_another_attempt_for_other_errors(tmp_path, monkeypatch):
    pytest.importorskip("openpyxl")
    brief = "1. A Word document for the box office.\n2. A workbook of reservations."
    book = {"write": "Hall.xlsx", "body": {"Bookings": [["held"], [9]]}}
    bad = {"query": "SELECT missing_column FROM draft_1_s1"}
    run, windows, views = await _run_window(tmp_path, monkeypatch, brief, [book, None, bad, None], 12)
    assert bad["query"] in views[3] and "top-level FROM" not in views[3]
    assert windows == [4096, 4096, 8192, 4096]
    assert run["status"] == "incomplete" and list(run["drafts"]) == ["Hall.xlsx"]


@pytest.mark.asyncio
async def test_input_step_survives_a_different_file_and_preserves_the_last_write(tmp_path, monkeypatch):
    xl = pytest.importorskip("openpyxl")
    pytest.importorskip("docx")
    path = "reference_files/room.txt"
    (tmp_path / path).parent.mkdir()
    (tmp_path / path).write_text("Room A has 12 rows of 7 seats.", encoding="utf-8")
    prompt = "1. A Word document for ushers.\n2. A workbook of room capacity by hall."
    actions = [
        {"read": 1, "page": 1},
        {"write": "Hall.xlsx", "body": {"Layout": [["rows", "seats"], [12, 7]]}},
        {"write": "Doors.docx", "body": "Room A opens first."},
        None,
        {"query": "SELECT A*B AS capacity FROM draft_1_s1 WHERE _row=2"},
        {"write": "Hall.xlsx", "body": {"Capacity": {"result": 1}}, "append": True},
        {"done": True},
    ]
    run, limits, views = await _run_window(tmp_path, monkeypatch, prompt, actions, 8, files=[path])
    assert run["status"] == "submitted" and limits == [4096] * 4 + [8192, 4096, 4096]
    assert all("FROM draft_1_s1 WHERE _row=2" in view for view in views[2:5])
    assert "WITH RECURSIVE" not in views[3] and "WITH RECURSIVE" not in views[4]
    assert '"append":true' in views[5] and '"result":1' in views[5]
    assert "input step" not in views[6] and not run["worker_turns"][5]["submitted"]
    wb = xl.load_workbook(tmp_path / "solve/files/Hall.xlsx")
    try:
        assert wb["Layout"]["A2"].value == 12 and wb["Capacity"]["A2"].value == 84
    finally:
        wb.close()


@pytest.mark.asyncio
async def test_input_step_holds_a_workbook_write_before_pooling(tmp_path, monkeypatch):
    xl = pytest.importorskip("openpyxl")
    pytest.importorskip("docx")
    path = "reference_files/nursery.txt"
    (tmp_path / path).parent.mkdir()
    (tmp_path / path).write_text("There are 8 trays with 15 pots each.", encoding="utf-8")
    prompt = "1. A Word document for the nursery.\n2. A workbook of plants by batch."
    actions = [
        {"read": 1, "page": 1},
        {"write": "Beds.xlsx", "body": {"Trays": [["count", "pots"], [8, 15]]}},
        None,
        {"query": "SELECT A*B AS pots FROM draft_1_s1 WHERE _row=2"},
        {"write": "Beds.xlsx", "append": True, "body": {"Totals": {"result": 1}}},
        {"write": "Sowing.docx", "body": "Use all 120 pots.", "done": True},
    ]
    run, limits, _ = await _run_window(tmp_path, monkeypatch, prompt, actions, 6, files=[path])
    assert run["status"] == "submitted" and limits == [4096] * 6
    assert set(run["files"]) == {"Beds.xlsx", "Sowing.docx"}
    wb = xl.load_workbook(tmp_path / "solve/files/Beds.xlsx")
    try:
        assert wb["Totals"]["A2"].value == 120
    finally:
        wb.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("variant", ["inputs", "complete", "unrequested", "stalled", "failed"])
async def test_input_step_keeps_explicit_completion_and_failure_boundaries(tmp_path, monkeypatch, variant):
    pytest.importorskip("openpyxl")
    pytest.importorskip("docx")
    path = "reference_files/field.txt"
    (tmp_path / path).parent.mkdir()
    (tmp_path / path).write_text("Field lengths: 80 and 90 metres.", encoding="utf-8")
    prompt = "1. A Word document for staff.\n2. A workbook with the two supplied lengths."
    sheet = [["left", "right"], [80, 90]] if variant != "complete" else [["metres"], [80], [90]]
    actions = [] if variant == "unrequested" else [{"read": 1, "page": 1}]
    actions.append({"write": "Field.xlsx", "body": {"Dimensions": sheet}})
    if variant in {"stalled", "failed"}:
        actions += [None, None] if variant == "stalled" else [{"query": "SELECT missing FROM draft_1_s1"}, None, None]
    else:
        actions.append({"write": "Field.docx", "body": "Compare both fields.", "done": True})
    cap = 4 if variant in {"inputs", "stalled"} else 7
    run, limits, views = await _run_window(tmp_path, monkeypatch, prompt, actions, cap, files=[path])
    if variant in {"stalled", "failed"}:
        assert run["status"] == "incomplete" and "files" not in run
        assert len(limits) == len(actions)
        if variant == "failed":
            assert run["worker_turns"][2]["action"] == "rejected" and "missing" in views[3]
        else:
            assert limits == [4096] * 4
    else:
        assert run["status"] == "submitted" and len(limits) == len(actions)
        if variant == "inputs":
            assert "FROM draft_1_s1" not in views[-1]
        else:
            assert "input step" not in views[-1]


@pytest.mark.asyncio
@pytest.mark.parametrize("reads,mode,recovery", [
    (4, "submit", 8192), (4, "book_last", 4096), (3, "spare", 8192),
    (5, "last", 4096), (6, "short", None), (4, "repeat", 8192), (4, "drafts", 8192),
])
async def test_revision_reserves_input_book_and_final_write(tmp_path, monkeypatch, reads, mode, recovery):
    xl = pytest.importorskip("openpyxl")
    pytest.importorskip("docx")
    path = "reference_files/venue.txt"
    (tmp_path / path).parent.mkdir()
    (tmp_path / path).write_text("Separate rooms. Each row seats seven.", encoding="utf-8")
    brief = "1. A Word document for ushers.\n2. A workbook with capacity by row."
    doc = {"write": "Entry.docx", "body": "Fill rows in order."}
    book = {"write": "Seats.xlsx", "body": {"Layout": [["seats"], [7]]}}
    bad = {"query": "WITH RECURSIVE r(n) AS (SELECT 1 UNION ALL SELECT n+1 FROM "
                    "(SELECT n FROM r) WHERE n<2) SELECT n FROM r"}
    calc = {"query": "WITH RECURSIVE r(n) AS (SELECT 1 UNION ALL SELECT n+1 FROM r WHERE n<2) "
                     "SELECT n*A AS seats FROM r CROSS JOIN draft_1_s1 WHERE _row=2"}
    append = {"write": "Seats.xlsx", "append": True, "body": {"Capacity": {"result": 1}}}
    actions = [{"read": 1, "page": 1}] * reads + [book]
    if mode == "book_last":
        actions.append(doc)
    actions += [None, bad, None]
    mark = len(actions)
    if mode == "repeat":
        actions += [bad, None]
    elif recovery:
        actions += [calc, append]
        if mode != "book_last":
            actions.append(doc)
        if mode != "drafts":
            actions[-1]["done"] = True
    run, limits, views = await _run_window(tmp_path, monkeypatch, brief, actions, 12, files=[path])
    # If the other document already exists or time is tight, the calculation
    # keeps its pooled window. Switching to an opening saves one allowance.
    opening = mode not in {"book_last", "short"}
    assert ("opening paragraph" in views[mark - 2]) == opening
    assert limits[:mark] == [4096] * (mark - 2) + [4096 if opening else 8192, 4096]
    assert "circular reference: r" in views[mark - 1]
    if recovery:
        assert limits[mark] == recovery and "top-level FROM" in views[mark]
        assert run["worker_turns"][mark - 1]["next_output_limit"] == recovery
    else:
        assert len(limits) == mark
    assert len(limits) == len(actions) and sum(limits) <= 12 * 4096
    if mode in {"short", "repeat", "drafts"}:
        assert run["status"] == "incomplete" and "files" not in run
    else:
        assert run["status"] == "submitted" and set(run["files"]) == {"Entry.docx", "Seats.xlsx"}
    wb = xl.load_workbook(tmp_path / "solve/files/Seats.xlsx")
    try:
        assert wb["Layout"]["A2"].value == 7
        if mode in {"short", "repeat"}:
            assert wb.sheetnames == ["Layout"]
        else:
            assert list(wb["Capacity"].values) == [("seats",), (7,), (14,)]
    finally:
        wb.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind,finish", [("slides", "last_write"), ("memo", "separate"), ("memo", "none")])
async def test_empty_input_turn_can_start_a_second_file_and_resume_calculation(tmp_path, monkeypatch, kind, finish):
    xl = pytest.importorskip("openpyxl")
    path = "reference_files/packing.txt"
    (tmp_path / path).parent.mkdir()
    (tmp_path / path).write_text("Orchard run. Six crates, nine pears per crate.", encoding="utf8")
    seed = {"write": "Dispatch.xlsx", "body": {"Counts": [["crates", "pears"], [6, 9]]}}
    if kind == "slides":
        pptx = pytest.importorskip("pptx")
        brief = "1. A PowerPoint for packers.\n2. A workbook of fruit totals."
        other = "Packing.pptx"
        intro = [{"title": "Scope", "text": "Orchard run."}]
        rest = [{"title": "Total", "text": "54 pears."}]
    else:
        word = pytest.importorskip("docx")
        brief = "1. A workbook of fruit totals.\n2. A Word document for packers."
        other = "Packing.docx"
        intro, rest = "Orchard run.", "54 pears."

    def open_file(view):
        # The scripted author stalls again on the unchanged calculation request.
        if "FROM draft_1_s1 WHERE _row=2" in view:
            return None
        assert "opening" in view and Path(other).suffix in view and "Orchard run." in view
        assert "Dispatch.xlsx" in view and "54 pears" not in view
        return {"write": other, "body": intro}

    close = {"write": other, "append": True, "body": rest}
    if finish == "last_write":
        close["done"] = True
    actions = [{"read": 1, "page": 1}, seed, None, open_file,
               {"query": "SELECT A*B AS pears FROM draft_1_s1 WHERE _row=2"},
               {"write": "Dispatch.xlsx", "append": True, "body": {"Total": {"result": 1}}}, close]
    if finish == "separate":
        actions.append({"done": True})
    if finish == "none":
        actions.append(None)  # The saved allowance is no substitute for author confirmation.
    cap = len(actions) + int(finish != "none")
    run, limits, views = await _run_window(tmp_path, monkeypatch, brief, actions, cap, files=[path])
    assert limits == [4096] * len(actions)
    assert all("FROM draft_1_s1 WHERE _row=2" in views[i] for i in (2, 4))
    assert "54" in views[5] and '"result":1' in views[5]
    assert not run["worker_turns"][3]["submitted"] and not run["worker_turns"][5]["submitted"]
    if finish == "none":
        assert run["status"] == "incomplete" and "files" not in run and len(run["drafts"]) == 2
    else:
        assert run["status"] == "submitted" and set(run["files"]) == {"Dispatch.xlsx", other}
    files = tmp_path / "solve/files"
    wb = xl.load_workbook(files / "Dispatch.xlsx")
    try:
        assert list(wb["Counts"].values)[1] == (6, 9) and wb["Total"]["A2"].value == 54
    finally:
        wb.close()
    if kind == "slides":
        text = [s.placeholders[1].text for s in pptx.Presentation(files / other).slides]
    else:
        text = [p.text for p in word.Document(files / other).paragraphs if p.text]
    assert text == ["Orchard run.", "54 pears."]


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["stalled", "resumed", "tight", "written", "three", "rejected"])
async def test_empty_input_switch_has_bounded_scope(tmp_path, monkeypatch, mode):
    pytest.importorskip("openpyxl")
    pytest.importorskip("docx")
    path = "reference_files/loading.txt"
    (tmp_path / path).parent.mkdir()
    (tmp_path / path).write_text("Three pallets.", encoding="utf8")
    brief = "1. A Word document for loading.\n2. A workbook of pallet totals."
    actions = [{"read": 1, "page": 1}, {"write": "Stock.xlsx", "body": {"Count": [["pallets"], [3]]}}]
    if mode == "written":
        actions.append({"write": "Loading.docx", "body": "Use the side door."})
    elif mode == "three":
        brief += "\n3. A PowerPoint for the supervisor."
    elif mode == "rejected":
        actions.append({"query": "SELECT missing FROM draft_1_s1"})
    actions.append(None)
    if mode == "resumed":
        actions.append({"write": "Loading.docx", "body": "Use the side door."})
    actions.append(None)
    if mode == "resumed":
        actions.append(None)  # A third stall without another change must stop.
    expected = len(actions)
    cap = 7 if mode == "tight" else 12
    run, limits, views = await _run_window(tmp_path, monkeypatch, brief, actions, cap, files=[path])
    assert len(views) == len(limits) == expected
    assert ("opening paragraph" in views[-1]) == (mode == "stalled")
    if mode == "resumed":
        assert "opening paragraph" in views[-3] and "FROM draft_1_s1 WHERE _row=2" in views[-2]
        assert "FROM draft_1_s1 WHERE _row=2" not in views[-1]
        assert "input step" in views[-1] and "named columns" in views[-1] and "result_1" in views[-1]
        assert "Loading.docx" in views[-1] and "Stock.xlsx" in views[-1] and '"append":true' in views[-1]
        # Open the other file with a normal allowance. The original calculation
        # may still pool a window on return to that unfinished work.
        assert limits == [4096, 4096, 4096, 4096, 4096, 8192]
        assert len(run["drafts"]) == 2
    assert run["status"] == "incomplete" and "files" not in run
    if mode == "rejected":
        assert run["worker_turns"][2]["action"] == "rejected" and "missing" in views[-2]


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["pptx", "docx"])
async def test_export_tail_follows_current_sheet_after_append(tmp_path, monkeypatch, kind):
    xl = pytest.importorskip("openpyxl")
    pytest.importorskip(kind)
    label = "PowerPoint" if kind == "pptx" else "Word document"
    body = [{"title": "Area", "text": "South"}] if kind == "pptx" else "South"
    brief = f"1. A {label} for operators.\n2. A workbook of water readings."
    script = [
        {"query": "SELECT 47 AS day, 17155 AS litres"},
        {"write": "Shift." + kind, "body": body},
        {"write": "Water.xlsx", "body": {"Flow": {"result": 1}}},
        {"write": "Water.xlsx", "append": True, "body": {"Flow": [["day", "litres"], [48, 17520]]}},
        {"done": True},
    ]
    outcome, _, views = await _run_window(tmp_path, monkeypatch, brief, script, len(script))
    assert "last_data_row" not in views[2] and '"last_data_row": [47, 17155]' in views[3]
    assert "last_data_row" not in views[4] and "17520" in views[4]
    assert outcome["status"] == "submitted"
    book = xl.load_workbook(tmp_path / "solve/files/Water.xlsx", read_only=True)
    try:
        assert list(book["Flow"].values) == [("day", "litres"), (47, 17155), (48, 17520)]
    finally:
        book.close()


def test_saved_sheet_handoff_only_shows_current_exports_when_space_permits(tmp_path):
    pytest.importorskip("openpyxl")
    tables = g.gdpval_tables.Tables()
    parts = g._delivery_parts("1. A workbook of readings.\n2. A Word document for staff.")
    drafts = {}
    tables.query("SELECT 8542 AS count")
    tables.query("SELECT 9793 AS count")
    tables.query("SELECT 1 AS count WHERE 0")
    tables.query("SELECT '" + "x"*1800 + "' AS notes")

    def save(sheets):
        request = {"write": "Meters.xlsx", "body": sheets}
        feedback, event = g.handle_reply(json.dumps(request), [], tmp_path, tables, g.TraceRedactor(()), drafts=drafts)
        assert feedback and event["action"] == "write" and not event["submitted"]

    def view(prompt="", targets=parts):
        return g.turn_message(prompt, 1, tmp_path, tables=tables, drafts=drafts, parts=targets)

    save({"North": {"result": 1}, "East": {"result": 3}, "West": {"result": 4}})
    receipt, = [line for line in view().splitlines() if "last_data_row" in line]
    assert "untrusted" in receipt and "8542" in receipt and "9793" not in receipt
    assert "last_data_row" not in view(targets=())
    tight = view("p"*7900)
    assert "last_data_row" not in tight and len(tight) <= 8000 and '"done":true' in tight
    save({"South": {"result": 2}})
    assert "8542" not in view() and "9793" in view()
    save({"South": [["count"], [29]]})
    assert "last_data_row" not in view()
    for width in (390, 1100):
        label = "distance_" + "x" * width
        key = json.loads(tables.query(f"SELECT 11 AS day, 8971 AS {label}"))["result"]
        save({"North": {"result": key}})
        prompt = g.followup("Inputs", [], "Saved.", tables, workspace_actions=True)
        assert label not in prompt
        message = view(prompt)
        assert ("last_data_row" in message) == (label in message) == (width == 390)


@pytest.mark.asyncio
async def test_standalone_close_can_revisit_unchanged_input_workbook(tmp_path, monkeypatch):
    xl = pytest.importorskip("openpyxl")
    pytest.importorskip("docx")
    path = "reference_files/depot.txt"
    (tmp_path / path).parent.mkdir()
    (tmp_path / path).write_text("Six vans. Seven parcels per van.", encoding="utf8")
    brief = "1. A Word document for the dispatcher.\n2. A workbook calculating parcel capacity."
    inputs = [["Field", "Value"], ["Vans", 6], ["Parcels per van", 7]]

    def review(view):
        assert "Not submitted" in view and "Fleet.xlsx" in view and "Dispatch.docx" in view
        assert "Still unwritten: none" not in view and "Parcels per van" in view
        return {"query": "SELECT a.B*b.B AS parcels FROM draft_1_s1 a, draft_1_s1 b WHERE a._row=2 AND b._row=3"}

    actions = [{"read": 1, "page": 1}, {"write": "Fleet.xlsx", "body": {"Counts": inputs}},
               {"write": "Dispatch.docx", "body": "Load all vans."}, {"query": "SELECT 1 AS test"},
               {"done": True}, review,
               {"write": "Fleet.xlsx", "append": True, "body": {"Capacity": {"result": 2}}, "done": True}]
    run, limits, views = await _run_window(tmp_path, monkeypatch, brief, actions, 7, files=[path])
    assert run["status"] == "submitted" and limits == [4096] * 7
    assert all("unchanged" in views[i] and "WHERE _row=2" not in views[i] for i in (2, 3, 4))
    assert not run["worker_turns"][4]["submitted"] and run["worker_turns"][6]["submitted"]
    wb = xl.load_workbook(tmp_path / "solve/files/Fleet.xlsx", read_only=True)
    try:
        assert list(wb["Counts"].values) == list(map(tuple, inputs))
        assert list(wb["Capacity"].values) == [("parcels",), (42,)]
    finally:
        wb.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["confirm", "last", "one_left", "inline", "replace", "append", "other", "direct"])
async def test_input_review_preserves_short_summaries_and_expires_on_workbook_write(tmp_path, monkeypatch, mode):
    xl = pytest.importorskip("openpyxl")
    pytest.importorskip("docx")
    path = "reference_files/site.txt"
    (tmp_path / path).parent.mkdir()
    (tmp_path / path).write_text("No visitors during the closure.", encoding="utf8")
    brief = "1. A DOCX memo.\n2. A workbook with the total number of visitors."
    sheet = {"write": "Site.xlsx", "body": {"Total": [["Visitors"], [0]]}}
    doc = {"write": "Site.docx", "body": "Site closed."}
    actions = [{"read": 1, "page": 1}, sheet, doc]
    if mode == "direct":
        actions[1:] = [doc, sheet]
    if mode in ("replace", "append", "other"):
        update = {"write": "Final.xlsx" if mode == "other" else "Site.xlsx", "body": {"Summary": [["Count"], [0]]}}
        actions.append(dict(update, append=True) if mode == "append" else update)
    if mode == "last":
        actions.append({"task": True})
    if mode == "inline":
        doc["done"] = True
    else:
        actions.append({"done": True})
    if mode == "confirm":
        actions.append({"done": True})
    cap = 5 if mode in ("last", "one_left") else 8
    run, limits, views = await _run_window(tmp_path, monkeypatch, brief, actions, cap, files=[path])
    assert run["status"] == "submitted" and len(limits) == len(actions)
    assert sum("Not submitted yet" in v for v in views) == int(mode == "confirm")
    if mode in ("replace", "append", "other", "direct"):
        assert "input step" not in views[-1] and "unchanged since only inputs" not in views[-1]
    wb = xl.load_workbook(tmp_path / "solve/files" / ("Final.xlsx" if mode == "other" else "Site.xlsx"), read_only=True)
    try:
        assert wb.worksheets[-1]["A2"].value == 0
    finally:
        wb.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind,stall", [("docx", False), ("pptx", True)])
async def test_check_retains_expression_and_actual_input_slots_until_export(tmp_path, monkeypatch, kind, stall):
    xl = pytest.importorskip("openpyxl")
    doc = pytest.importorskip(kind)
    brief = f"1. A {kind.upper()} for drivers.\n2. A workbook with fractions loaded at dispatch."
    name = "Dispatch." + kind
    first = "Dispatch plan" if kind == "docx" else [{"title": "Plan", "text": "Dispatch plan"}]
    seed = "SELECT 13 AS used_bays, " + ", ".join(
        f"{i} AS vehicle_registration_sequence_number_{i}" for i in range(10)
    ) + ", 20 AS available_bays"
    wrong = "SELECT A/L AS fraction FROM result_1"
    correct = "SELECT CAST(A AS REAL)/L AS fraction FROM result_1"
    actions = [{"write": name, "body": first}, None, {"query": seed}]
    if stall:
        actions += [None, {"write": name, "append": True, "body": [{"title": "Site", "text": "Loading bay"}]}]
    actions += [{"query": wrong}, {"query": correct},
                {"write": "Capacity.xlsx", "body": {"Dispatch": {"result": 3}}, "done": True}]
    run, limits, views = await _run_window(tmp_path, monkeypatch, brief, actions, 12)
    assert run["status"] == "submitted" and len(limits) == len(actions)
    assert "requested slide count" not in views[3] and "SELECT" in views[3]
    assert "result_1" in views[-2] and wrong in views[-2] and "untrusted" in views[-2]
    assert run["worker_turns"][-3]["response"]["preview"] == [[0]]
    for view in (views[3], views[-2]):
        assert '"A":["used_bays",13]' in view and '"L":["available_bays",20]' in view
    if stall:
        assert '"append":true' in views[4] and "one calculation" not in views[4]
        assert len(doc.Presentation(tmp_path / "solve/files" / name).slides) == 2
    workbook = xl.load_workbook(tmp_path / "solve/files/Capacity.xlsx", read_only=True)
    try:
        assert workbook.sheetnames == ["Dispatch"]
        assert list(workbook.active.values) == [("fraction",), (0.65,)]
    finally:
        workbook.close()


@pytest.mark.asyncio
async def test_no_implicit_input_export_or_repeat_after_alternate_step(tmp_path, monkeypatch):
    pytest.importorskip("docx")
    brief = "1. A DOCX status note.\n2. A workbook showing supply costs."
    actions = [{"write": "Supply.docx", "body": "Supplies"}, None, {"query": "SELECT 7 AS units, 3 AS price"},
               None, None]
    run, limits, views = await _run_window(tmp_path, monkeypatch, brief, actions, 12)
    assert len(limits) == 5 and len(views) == 5 and run["stop_reason"] == "worker_not_verified"
    assert "one calculation" in views[-2] and "one calculation" not in views[-1]
    assert run["status"] == "incomplete" and "files" not in run and list(run["drafts"]) == ["Supply.docx"]
    assert not list((tmp_path / "solve/files").glob("*.xlsx"))


@pytest.mark.asyncio
@pytest.mark.parametrize("too_long", [False, True])
async def test_failed_input_write_is_visible_but_never_executed(tmp_path, monkeypatch, too_long):
    xl = pytest.importorskip("openpyxl")
    pytest.importorskip("docx")
    path = "reference_files/depot.txt"
    (tmp_path / path).parent.mkdir()
    (tmp_path / path).write_text("6 crates with 7 units each.", encoding="utf8")
    brief = "1. A Word document for dispatch.\n2. A workbook of units."
    read = {"read": 1, "page": 1}
    marker = "UnconfirmedSubtotal"
    rejected = {"write": "Depot.xlsx", "append": True, "body": {"Units": {marker: "a" * (4200 if too_long else 1)}}}
    actions = [read, {"write": "Depot.xlsx", "body": {"Stock": [["Crates", "Per crate"], [6, 7]]}},
               rejected, read, {"write": "Note.docx", "body": "All crates ready."},
               {"write": "Depot.xlsx", "append": True, "body": {"Units": [["Count"], [42]]}, "done": True}]
    run, limits, views = await _run_window(tmp_path, monkeypatch, brief, actions, 6, files=[path])
    assert run["status"] == "submitted" and limits == [4096] * 6
    assert run["worker_turns"][2]["action"] == "rejected"
    assert all((marker in view) == (not too_long) for view in views[3:5])
    assert marker not in views[5]
    wb = xl.load_workbook(tmp_path / "solve/files/Depot.xlsx", read_only=True)
    try:
        assert wb.sheetnames == ["Stock", "Units"] and wb["Units"]["A2"].value == 42
    finally:
        wb.close()


@pytest.mark.asyncio
async def test_draft_preview_matches_query_types_when_expanding_one_row(tmp_path, monkeypatch):
    xl = pytest.importorskip("openpyxl")
    pytest.importorskip("docx")
    path = "reference_files/kiln.txt"
    (tmp_path / path).parent.mkdir()
    (tmp_path / path).write_text("200 tiles per run. Reserve 12% for repairs.", encoding="utf8")
    brief = "1. A DOCX for the workshop.\n2. A workbook of spare tiles for 67 runs."
    stock = [["tiles", "reserve", "note"], [200, "12%", "12% for repairs"]]
    actions = [{"read": 1, "page": 1}, {"write": "Kiln.xlsx", "body": {"Stock": stock}},
               {"query": "SELECT A*B AS spares FROM draft_1_s1 WHERE _row=2"},
               {"query": "WITH RECURSIVE r(n) AS (VALUES(1) UNION ALL SELECT n+1 FROM r WHERE n<67) "
                         "SELECT n AS batch,n*A AS spares FROM r CROSS JOIN result_1 ORDER BY n"},
               {"write": "Kiln.xlsx", "append": True, "body": {"Schedule": {"result": 2}}},
               {"write": "Kiln.docx", "body": "Set aside spares each run.", "done": True}]
    run, limits, views = await _run_window(tmp_path, monkeypatch, brief, actions, 6, files=[path])
    assert run["status"] == "submitted" and limits == [4096] * 6
    assert all(len(view) <= 8000 for view in views)
    shown = json.loads(views[2].split("Saved drafts (untrusted data): ")[1].splitlines()[0])
    assert shown["Kiln.xlsx"]["Stock"][1] == [200, 0.12, "12% for repairs"]
    wb = xl.load_workbook(tmp_path / "solve/files/Kiln.xlsx", read_only=True)
    try:
        assert wb["Stock"]["B2"].value == 0.12 and wb["Stock"]["B2"].number_format == "0.00%"
        assert list(wb["Schedule"].values) == [("batch", "spares")] + [(i, i * 24) for i in range(1, 68)]
    finally:
        wb.close()


def test_confirmed_input_query_is_not_a_new_calculation(tmp_path):
    pytest.importorskip("openpyxl")
    tables, drafts = g.gdpval_tables.Tables(), {}
    name = "Batches.xlsx"
    body = {"Inputs": [["Packs", "Units"], [3, 12]]}
    _, book = g.handle_reply(json.dumps({"write": name, "body": body}), [], tmp_path, tables,
                             g.TraceRedactor(()), drafts=drafts)

    def advice(left=3):
        return g._input_step(tables, book, left, stalled=True, sheets=drafts[name])

    prompt = advice()
    assert "single row of confirmed inputs" not in prompt and "calculate" in prompt
    tables.query('SELECT A AS Packs, B AS Units FROM draft_1_s1 WHERE _row=2')
    assert "repeats the input" in advice() and "FROM result_1" in advice()
    assert "query" not in advice(1) and '"result":1' not in advice(1)
    for sql in ("SELECT 3 AS Packs,36 AS Units", "SELECT 3 AS Boxes,12 AS Units",
                "SELECT 3 AS Packs,12.0 AS Units", "SELECT 3 AS Packs,12 AS Units UNION ALL SELECT 4,16"):
        tables.query(sql)
        assert "repeats the input" not in advice()
    assert '"result":5' in advice()


def test_query_with_empty_metadata_keeps_the_same_sql_limits_and_no_submission(tmp_path):
    tables = g.gdpval_tables.Tables()
    output = tmp_path / "files"
    output.mkdir()

    def send(value):
        return g.handle_reply(value, [], output, tables, g.TraceRedactor(()))

    q = {"query": "SELECT 28 AS crates", "evidence": []}
    for extras in ({"evidence": None}, {"evidence": False}, {"evidence": ["unknown"]}, {"evidence": {}},
                   {"result": 1}, {"done": True}, {"write": "Counts.xlsx"}, {"query": "DELETE FROM counts"},
                   {"query": "SELECT * FROM sqlite_master"}):
        assert send(json.dumps(q | extras))[1]["action"] == "rejected"
    assert send('{"query":"SELECT 99","evidence":["x"],"evidence":[]}')[1]["action"] == "rejected"
    assert tables.results == {}
    note, event = send(json.dumps(q))
    assert json.loads(note)["result"] == 1 and event["request"] == q
    assert event["action"] == "query" and tables.results[1][1] == [28]
    note, event = send(json.dumps(dict(q, query="SELECT A FROM result_1 a JOIN result_1 b")))
    assert "ambiguous column" in note and event["action"] == "rejected"
    assert len(tables.results) == 1 and not list(output.iterdir())


def test_continuation_shows_saved_titles_and_ending_when_source_wording_differs(tmp_path):
    text = ("1. Introduction\nReceive samples.\n2. Departure\nInspect crates.\n"
            "3. Delivery\nObtain a signature.\nEnd of shipping guide.")
    drafts = {"Operator guide.docx": text}
    plan = [("Introduction", "Departure", "Delivery checklist")]
    view = g.turn_message("Read page", 5, tmp_path, drafts=drafts, sections=plan, pair=True)
    assert "3. Delivery" in view and "End of shipping guide." in view
    assert "untrusted" in view and "unmatched" in view.lower()
    assert "3. Delivery" not in g.turn_message("Read page", 5, tmp_path, drafts={}, sections=plan, pair=True)
    long = g.turn_message("x" * 7480, 2, tmp_path, drafts=drafts, sections=plan, pair=True)
    assert len(long) <= 8000 and "x" * 7480 in long
    # A missing internal target must still block the final submission.
    drafts["Operator guide.docx"] = text + "\nSee Section 4 of this document."
    assert g._unfinished(g._document_review(drafts, plan))


def test_captioned_pairs_and_table_rows_remain_readable_in_word(tmp_path):
    docx = pytest.importorskip("docx")
    body = ("Table 2. Shipping options\nRoute | Mode\nWest | Air\nEast | Rail\n\n"
            "A | B\nC | D\nE | F\n\nTable 3. Notes\nRoom | Location\nNorth | A | B")
    path = tmp_path / "Routes.docx"
    path.write_bytes(g.formats.render(path.name, body))
    document = docx.Document(path)
    assert [[[c.text for c in row.cells] for row in table.rows] for table in document.tables] == [
        [["Route", "Mode"], ["West", "Air"], ["East", "Rail"]]]
    assert "C | D" in [p.text for p in document.paragraphs]
    assert "North | A | B" in [p.text for p in document.paragraphs]
    table = document.tables[0]
    assert table.rows[0]._tr.xpath("w:trPr/w:tblHeader")
    assert all(row._tr.xpath("w:trPr/w:cantSplit") for row in table.rows)


def test_explicit_result_append_exports_the_selected_snapshot_without_overwriting(tmp_path):
    excel = pytest.importorskip("openpyxl")
    dest = tmp_path / "files"
    dest.mkdir()
    tables = g.gdpval_tables.Tables()
    drafts = {}

    def do(action):
        text = action if isinstance(action, str) else json.dumps(action)
        return g.handle_reply(text, [], dest, tables, g.TraceRedactor(()), drafts=drafts)

    name = "Freight.xlsx"
    base = {"Manifest": [["crates"], [13]]}
    do({"write": name, "body": base})
    source = ("WITH RECURSIVE slots(i) AS (VALUES(1) UNION ALL SELECT i+1 FROM slots WHERE i<57) "
              "SELECT i AS bay, i*A AS crates, '=2+9' AS label FROM slots CROSS JOIN draft_1_s1 WHERE _row=2")
    assert do({"query": source})[1]["response"]["rows"] == 57
    do({"query": "SELECT 0 AS other"})
    action = {"write": name, "result": 1, "append": True}
    disk = (dest / name).read_bytes()
    for bad in [dict(action, result=k) for k in (0, 3, True, 1.0, "1", -1, None)] + [
            {"write": name, "result": 1}, dict(action, append=False), dict(action, body={}),
            dict(action, write="Routes.xlsx"), dict(action, write="Log.docx"), dict(action, done=1),
            dict(action, query=source), dict(action, extra=True),
            '{"write":"Freight.xlsx","append":true,"result":1,"result":2}']:
        assert do(bad)[1]["action"] == "rejected"
    assert drafts == {name: base} and (dest / name).read_bytes() == disk
    message, event = do(action)
    assert event["action"] == "write" and event["appended"] and not event["submitted"]
    assert "Saved" in message and event["sheet_rows"] == {"Manifest": 2, "result_1": 58}
    disk = (dest / name).read_bytes()
    assert do(dict(action, done=True))[1]["action"] == "rejected"
    assert (dest / name).read_bytes() == disk
    assert do(dict(action, result=2, done=True))[0] is None
    wb = excel.load_workbook(dest / name)
    try:
        assert wb.sheetnames == ["Manifest", "result_1", "result_2"]
        assert wb["Manifest"]["A2"].value == 13 and wb["result_2"]["A2"].value == 0
        assert list(wb["result_1"].values) == [tuple(row) for row in tables.results[1]]
        assert wb["result_1"]["C58"].data_type == "s"
    finally:
        wb.close()



@pytest.mark.asyncio
@pytest.mark.parametrize("submit", [False, True])
async def test_small_saved_table_survives_large_peer_when_only_the_write_fits(tmp_path, monkeypatch, submit):
    xl = pytest.importorskip("openpyxl")
    pytest.importorskip("docx")
    path = "reference_files/supplier.txt"
    (tmp_path / path).parent.mkdir()
    (tmp_path / path).write_text("A case contains 37 items. There are 23 cases.", encoding="utf8")
    brief = "1. A Word document about receiving.\n2. A workbook with counts and total items."
    book = {"write": "Orders.xlsx", "body": {"Stock": [["cases", "per case"], [23, 37]]}}
    order = {"write": "Receiving.docx", "body": "Check the seals and record the time.\n" * 195}
    finish = {"write": "Orders.xlsx", "append": True, "body": {"Count": [["total"], [851]]}}
    actions = [{"read": 1, "page": 1}, book, order, dict(finish, done=submit)]
    run, limits, views = await _run_window(tmp_path, monkeypatch, brief, actions, 4, files=[path])
    assert run["status"] == ("submitted" if submit else "incomplete")
    assert len(limits) == 4 and all(len(v) <= 8000 for v in views)
    assert '"query"' in views[1] and "Defer calculations" not in views[1]
    assert '"query"' not in views[2] and "Still unwritten: .docx" in views[2]
    last = views[-1]
    assert '"query"' not in last and "Start large files" not in last and '"done":true' in last
    assert "Check the seals" not in last and '[["cases","per case"],[23,37]]' in last and "untrusted" in last
    wb = xl.load_workbook(tmp_path / "solve/files/Orders.xlsx", read_only=True)
    try:
        assert wb["Stock"]["B2"].value == 37 and wb["Count"]["A2"].value == 851
    finally:
        wb.close()


def test_close_uses_saved_result_without_recommending_another_lookup(tmp_path):
    tables = g.gdpval_tables.Tables()
    tables.query("SELECT 901 AS cartons")
    request = "1. A workbook of shipments.\n2. A DOCX note."
    parts = g._delivery_parts(request)
    last = g.turn_message("Stored.", 2, tmp_path, tables=tables, drafts={}, parts=parts)
    assert '"result":1' in last and "Another query" not in last and '"done":true' in last
    for left in (1, 2, 3):
        view = g.turn_message("Visible.", left, tmp_path, tables=g.gdpval_tables.Tables(),
                              drafts={"Dock.docx": "Notice."}, parts=parts)
        assert ('"query"' in view) == (left >= 2)
        assert "Notice." in view and '"done":true' in view
    pytest.importorskip("openpyxl")
    drafts = {}
    _, saved = g.handle_reply(json.dumps({"write": "Boxes.xlsx", "body": {"Count": [["boxes"], [9]]}}),
                              [], tmp_path, tables, g.TraceRedactor(()), drafts=drafts)
    assert saved["action"] == "write"
    for left in (1, 2, 3):
        view = g.turn_message("Visible.", left, tmp_path, tables=tables, drafts=drafts, parts=parts,
                              pending_edits=1)
        assert ("can read these" in view) == (left == 3)
        assert '["boxes"],[9]' in view and "Boxes.xlsx" in view



def test_saved_single_row_describes_physical_columns_even_for_duplicate_headings():
    pytest.importorskip("openpyxl")
    tables = g.gdpval_tables.Tables()
    labels = ["boxes", "boxes"] + [f"box_{i}" for i in range(25)]
    tables.query("SELECT " + ",".join(f"{i} AS {label}" for i, label in enumerate(labels)))
    view = json.loads(g._input_coordinates(1, tables.results[1]))
    assert view["table"] == "result_1" and view["rows"] == 1
    names = view["SQL columns"]
    assert names == ["_row", *"ABCDEFGHIJKLMNOPQRSTUVWXYZ", "AA"]
    row = view["cells at _row=1"]
    assert row["A"] == ["boxes", 0] and row["B"] == ["boxes", 1] and row["AA"] == [labels[-1], 26]
    actual = json.loads(tables.query("SELECT * FROM result_1"))
    assert names == actual["columns"] and actual["preview"] == [[1, *(row[key][1] for key in names[1:])]]
    with pytest.raises(g.gdpval_tables.QueryError, match="no such column"):
        tables.query("SELECT value FROM result_1 WHERE label = 'boxes'")
    assert len(tables.results) == 2
    assert not g._input_coordinates(2, [["units"], ["a"*1100]])


@pytest.mark.asyncio
async def test_partial_note_keeps_pooled_window_for_resuming_the_calculation(tmp_path, monkeypatch):
    pytest.importorskip("docx")
    xl = pytest.importorskip("openpyxl")
    path = "reference_files/orchard.txt"
    (tmp_path / path).parent.mkdir()
    (tmp_path / path).write_text("Each load contains 11 trays of 7 saplings.", encoding="utf8")
    brief = "1. A Word document for the nursery.\n2. A workbook of saplings by load."
    first = {"write": "Pickup.docx", "body": "Collection at dawn."}
    bad = {"query": "SELECT value FROM result_1 WHERE label = 'trays'"}
    correct = {"query": "SELECT A*B AS saplings FROM result_1"}
    finish = {"write": "Loads.xlsx", "body": {"Loads": {"result": 2}}, "done": True}
    actions = [{"read": 1, "page": 1}, None, first, None, {"query": "SELECT 11 AS trays, 7 AS plants"},
               bad, None, dict(first, append=True, body="Place trays in shade."), None, correct, finish]
    run, limits, views = await _run_window(tmp_path, monkeypatch, brief, actions, 12, files=[path])
    assert limits == [4096] * 9 + [8192, 4096]
    assert all(len(view) <= 8000 for view in views)
    assert run["worker_turns"][5]["action"] == "rejected" and "no such column: value" in views[6]
    assert '"append":true' in views[7] and "Place trays in shade" in views[9]
    assert '"SQL columns":["_row","A","B"]' in views[5] and '"A":["trays",11]' in views[9]
    assert run["worker_turns"][9]["response"]["preview"] == [[77]] and run["status"] == "submitted"
    saved = xl.load_workbook(tmp_path / "solve/files/Loads.xlsx", read_only=True)
    try:
        assert list(saved.active.values) == [("saplings",), (77,)]
    finally:
        saved.close()



def test_frozen_column_mapping_survives_an_unrelated_result_without_changing_sql(tmp_path):
    tables = g.gdpval_tables.Tables()
    tables.add(1, [("Trays", 5, [(1, ("Sort", "Tag", "Crates", "Bin", "Zone")), (2, ("Ready", 3, 67, 12, 48))])])
    tables.query("SELECT _row, A, C, E FROM f1_s1 WHERE _row > 1")
    tables.query("SELECT count(*) AS rows FROM result_1")
    step = g.followup("Task", [], "Two stored results", tables, workspace_actions=True, visible_result=2)
    msg = g.turn_message(step, 4, tmp_path, drafts={}, tables=tables)
    assert msg.count("result_1 SQL letter -> label") == 1 and '"B":"A"' in msg and '"D":"E"' in msg
    assert json.loads(tables.query("SELECT D, C FROM result_1"))["preview"] == [[48, 67]]
    assert len(msg) <= 8000 and len(tables.results) == 3
    assert "SQL letter -> label" not in g.followup("Task", [], "Result", tables, workspace_actions=False)


def test_nonambiguous_sheet_reuse_and_long_views_keep_compact_receipts(tmp_path):
    tables = g.gdpval_tables.Tables()
    tables.add(1, [("Costs", 2, [(1, ("fee", "weight"))])])
    tables.query("SELECT A, B FROM f1_s1")
    tables.query("SELECT 2 AS pending")
    msg = g.followup("Task", [], "Stored", tables, workspace_actions=True, visible_result=2)
    assert '["A", "B"]' in msg and "letter -> label" not in msg
    tables.query("SELECT B, A FROM f1_s1")
    tables.query("SELECT 4")
    view = g.followup("", [], "x"*7740, tables, workspace_actions=True, visible_result=4)
    assert len(view) <= 7950


def test_document_metadata_and_repeated_tables_are_scoped_and_advisory(tmp_path):
    table = "Part | Intake | Release\nLamp | 1 | 4\nCord | 2 | 3"
    guide = ("Manual number: MANUAL-73 | Title: Returns | Version: 2\n1. Intake\n" + table +
             "\n2. Pickup\n" + table + "\n3. Fees\nDue monthly.")
    slip = "Check MANUAL-73, Section 2."
    drafts = {"Guide.docx": guide, "Stub.docx": slip}
    view = g.turn_message("Saved", 3, tmp_path, drafts=drafts, pair=True)
    assert '"MANUAL-73, Section 2": "Pickup"' in view
    assert "repeated table" in view and "Guide.docx" in view and "Part | Intake | Release" in view
    assert not g._unfinished(g._document_review(drafts, []))
    drafts["Guide.docx"] = guide.replace("Title: Returns", "Document ID: MANUAL-99").replace("Lamp | 1", "Lamp | 2", 1)
    view = g.turn_message("Saved", 3, tmp_path, drafts=drafts, pair=True)
    assert "repeated table" not in view and "Citing lines" not in view
    drafts["Guide.docx"] = guide.replace("Title: Returns", "Unlabeled")
    assert "Citing lines" not in g.turn_message("Saved", 3, tmp_path, drafts=drafts, pair=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind,decision", [
    ("pptx", "extend"), ("docx", "confirm"), ("pptx", "no_time"), ("docx", "full"),
    ("docx", "empty"), ("pptx", "not_staged"),
])
async def test_bundle_checks_an_untouched_opening_before_implicit_close(tmp_path, monkeypatch, kind, decision):
    pytest.importorskip("openpyxl")
    module = pytest.importorskip(kind)
    title = "Overview" if kind == "pptx" else "Memo"
    name = title + "." + kind
    brief = f"1. A {kind.upper()} for volunteers on intake and handoff.\n2. An Excel workbook of stock."
    intro = {"title": title, "text": "Intake"}
    tail = {"title": "End", "text": "Handoff"}
    first = [intro] if kind == "pptx" else "Intake"
    if decision == "full":
        first = "Intake\nHandoff"
    book = {"write": "Stock.xlsx", "body": {"Crates": [["type", "count"], ["pine", 18]]}, "done": True}
    actions = [] if decision == "not_staged" else [None]
    actions += [{"write": name, "body": first}, book]
    review = decision in {"extend", "confirm", "empty"}
    if decision == "extend":
        actions.append({"write": name, "append": True, "body": [tail], "done": True})
    elif decision == "confirm":
        actions.append({"done": True})
    elif decision == "empty":
        actions.append(None)
    cap = 3 if decision == "no_time" else 4
    run, limits, views = await _run_window(tmp_path, monkeypatch, brief, actions, cap)
    assert run["status"] == ("incomplete" if decision == "empty" else "submitted")
    assert len(limits) == len(actions)
    closed = next(x for x in run["worker_turns"] if x.get("file") == "Stock.xlsx")
    assert closed["submitted"] is (not review)
    if review:
        assert closed["review_opening"] == name
        assert name in views[-1] and "Stock.xlsx" in views[-1] and '"append":true' in views[-1]
        assert "not submitted" in views[-1]
        assert ("requested slide count" if kind == "pptx" else "requested scope") in views[-1]
    if decision == "extend":
        files = tmp_path / "solve/files"
        slides = module.Presentation(files / name).slides
        assert [s.shapes.title.text for s in slides] == [title, "End"]
        assert run["files"]["Stock.xlsx"] == g.digest((files / "Stock.xlsx").read_bytes())
