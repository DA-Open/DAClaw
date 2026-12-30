"""Bounded handoffs between drafts and unambiguous peer references."""
import json

import pytest

from environments.benchmarks.harness_product import gdpval as g


def test_conflicting_captions_include_grid_titles_but_not_an_ordinary_reference(tmp_path):
    body = ("1. Handling\n(Table 3: Duty roster) Name | Role | Backup\nA | B | C\n"
            "2. Inspection\nSee Table 3.\nTable 3. Return criteria\nItem | Colour | Disposition")
    drafts = {"Guide.docx": body}
    original = g._document_review(drafts, ())
    assert original["Guide.docx"]["duplicate_captions"] == {"table 3": ["Duty roster", "Return criteria"]}
    msg = g.turn_message("Reference font: Verdana 12", 3, tmp_path, drafts=drafts, pair=True)
    assert "conflicting table" in msg and "line_spacing" in msg
    drafts["Guide.docx"] = body.replace("3. Return", "4. Return")
    assert "duplicate_captions" not in g._document_review(drafts, ()).get("Guide.docx", {})


def test_draft_page_is_scoped_to_saved_text_and_keeps_source_ids_separate(tmp_path):
    drafts = {"Dispatch.docx": "x" * g.PAGE + "pending sign-off"}
    (tmp_path / "Other.docx").write_text("not a draft", encoding="utf8")

    def read(name, page):
        return g.handle_reply(json.dumps({"read": name, "page": page}), [("Original.docx", "brief")],
                              tmp_path, None, g.TraceRedactor(()), drafts=drafts)

    data, event = read("Dispatch.docx", 2)
    assert event["action"] == "read_draft"
    assert json.loads(data) == {"draft": "Dispatch.docx", "page": 2, "more": False, "text": "pending sign-off"}
    assert json.loads(read("Dispatch.docx", 1)[0])["more"]
    assert json.loads(read(1, 1)[0])["text"] == "brief"
    for name, page in [("Original.docx", 1), ("Other.docx", 1), ("../Dispatch.docx", 1),
                       ("Dispatch.docx", 3), ("Dispatch.docx", True), ("Dispatch.docx", 0)]:
        assert read(name, page)[1]["action"] == "rejected"


def test_introductory_comparison_creates_a_real_word_grid(tmp_path):
    docx = pytest.importorskip("docx")
    body = ("Review the following comparison for vendor routing.\n\nRoad | Rail\n"
            "Same day | Book a slot\nPer case | Per load\n")
    file = tmp_path / "Lanes.docx"
    file.write_bytes(g.formats.render(file.name, body))
    table, = docx.Document(file).tables
    assert table.cell(2, 1).text == "Per load"


def test_handoff_keeps_ids_and_latest_page_without_a_last_action_read_hint(tmp_path):
    name = "Freight.docx"
    drafts = {}
    def send(action):
        return g.handle_reply(json.dumps(action), [], tmp_path, None, g.TraceRedactor(()), drafts=drafts)

    send({"write": name, "body": ("The warehouse must log every consignment on arrival.\n" * 45)
          + ("The dock must log returns before the next shift.\n" * 40)})
    tail = ("New instructions.\n" * 100) + "Use Form QP-44.\nRecord the reference (format SH-YYYY-NNN)."
    text, event = send({"write": name, "append": True, "body": tail})
    assert "draft pages 1–2" in text and not event["submitted"]
    for left in (4, 1):
        view = g.turn_message("Draft saved.", left, tmp_path, drafts=drafts, pair=True)
        assert "QP-44" in view and "SH-YYYY-NNN" in view
        assert ('"read":"exact filename"' in view) == (left == 4)
        if left == 4:
            assert '"Freight.docx": 2' in view
    msg, _ = send({"read": name, "page": 2})
    assert json.loads(msg)["text"].endswith("SH-YYYY-NNN).")


def test_column_pairs_respect_explicit_table_instruction_and_negation(tmp_path):
    docx = pytest.importorskip("docx")
    for lead, count in (("This table lists shipment classes.", 1),
                        ("Do not use the following columns as a table.", 0),
                        ("Do not exceed the limits in the following table.", 1),
                        ("Do not include cancelled consignments in the following table.", 1),
                        ("This table must remain pipe-delimited text.", 0)):
        file = tmp_path / "Routes.docx"
        file.write_bytes(g.formats.render(file.name, lead + "\n\nRoute | Destination\nA | North\nB | South"))
        output = docx.Document(file)
        assert len(output.tables) == count
        if count:
            assert output.tables[0].cell(2, 1).text == "South"
        else:
            assert output.paragraphs[-1].text == "B | South"


def test_handoff_keeps_joint_signoff_with_many_reference_codes():
    approval = "Both agents must sign before releasing exceptions."
    codes = [f"Form WH-{i:03d} contains the details for the dispatch team." for i in range(12)]
    view = g._peer_excerpt("Routing.docx", "\n".join([*codes, approval]), 440)
    assert approval in view and "WH-000" in view and len(view) <= 440


def test_single_line_prose_with_escaped_layout_becomes_one_consistent_draft(tmp_path):
    docx = pytest.importorskip("docx")
    paragraphs = ["Dispatch guide", "", "1. Scope", "Handle timed loads.", "", "2. Routing",
                  "Lane | Window | Owner", "East | 2pm | Warehousing", "West | 4pm | Freight"]
    name, drafts = "Dispatch.docx", {}
    dest = tmp_path / "files"
    dest.mkdir()

    def send(item):
        return g.handle_reply(json.dumps(item), [], dest, None, g.TraceRedactor(()), drafts=drafts)

    body = r"\n".join(paragraphs)
    _, event = send({"write": name, "body": body})
    assert event["action"] == "write" and drafts[name] == "\n".join(paragraphs)
    message, _ = send({"read": name, "page": 1})
    assert json.loads(message)["text"] == drafts[name]
    text, final = send({"write": name, "append": True, "body": "3. Audit\nRetain logs.", "done": True})
    assert text is None and final["submitted"]
    output = docx.Document(dest / name)
    assert output.tables[0].cell(2, 2).text == "Freight"
    assert "3. Audit" in [p.text for p in output.paragraphs]
    assert not any(r"\n" in p.text for p in output.paragraphs)
    text = drafts[name] + "\nBoth teams must sign before release."
    excerpt = g._peer_excerpt(name, text, 700)
    assert "2. Routing" in excerpt and "Both teams must sign" in excerpt


def test_explicit_text_paths_and_mixed_lines_are_preserved(tmp_path):
    name, drafts = "Guide.docx", {}
    sample = r"Export\n\n1. Options\nParameters\n\n2. Example\nSee below."
    for body in [r"a\nb\nc\nd", sample + "\nFinal", sample + r" C:\new\notes", sample + r"\tools",
                 "~~~" + sample + "~~~", json.dumps({"s": sample}), r"Use \n to delimit each line."]:
        action = {"write": name, "body": body}
        _, event = g.handle_reply(json.dumps(action), [], tmp_path, None, g.TraceRedactor(()), drafts=drafts)
        assert event["action"] == "write" and drafts[name] == body


def test_required_grid_is_checked_under_the_matching_section_only(tmp_path):
    labels = [("Brief", "Coverage", "Handoff Table")]
    body = ("1. Brief\nSee below.\n2. Coverage\nTeam | Open | Close\nA | 9 | 17\n"
            "3. Handoff\nThe manager records the time.")
    draft = {"Routing.docx": body}
    check = g._document_review(draft, labels)
    assert check["Routing.docx"]["check_table"] == ["Handoff Table"]
    assert "spaced |" in g.turn_message("Next", 3, tmp_path, drafts=draft, sections=labels)
    draft["Routing.docx"] += "\nRole | Time | Action\nManager | 16 | Review"
    assert "check_table" not in g._document_review(draft, labels).get("Routing.docx", {})


def test_subclause_review_shows_a_missing_link_and_the_actual_target(tmp_path):
    memo = ("1. Overview\n1.1 Packing: See Section 2.5 for inspection and Section 2.7 for returns.\n"
            "1.2 Legal: Follow Section 5.1 of the warehouse manual.\n"
            "2. Dispatch\n2.5 Handover: " + "The carrier signs for the consignment. " * 5)
    drafts = {"Rules.docx": memo}
    check = g._document_review(drafts, ())
    assert check["Rules.docx"]["cited_sections"] == {"Section 2.5": "Handover", "Section 2.7": "no unique heading"}
    view = g.turn_message("Next", 3, tmp_path, drafts=drafts, pair=True)
    assert "See Section 2.5 for inspection" in view and "Handover" in view
    assert not g._unfinished(check)


def test_advisory_local_range_uses_part_boundaries_and_preserves_external_references(tmp_path):
    body = ("Complete Sections 2-4 of Part B.\nPART A - Initial check\n1. Pick\n2. Pack\n"
            "PART B - Handoff\n3. Scan\n4. Dispatch\n")
    name = "Routing.docx"
    drafts = {name: body}
    result = g._document_review(drafts, ())
    assert result[name]["check_range"] == {"Sections 2-4 of Part B": [3, 4]}
    assert not g._unfinished(result)
    assert "check_range" in g.turn_message("Next", 2, tmp_path, drafts=drafts, pair=True)
    for fixed in [body.replace("2-4", "3-4"), body.replace("Part B.", "Part B of the manual."),
                  body + "Part B - Annex\n", body.replace("2-4 of Part B", "2-4")]:
        assert "check_range" not in g._document_review({name: fixed}, ()).get(name, {})


@pytest.mark.asyncio
@pytest.mark.parametrize("cap", [2, 3])
async def test_range_review_never_strands_a_valid_final_write(tmp_path, cap):
    from environments.benchmarks.harness_product.product import RecordingModel
    from harness.runtime.models import ScriptedModelAdapter, result_step

    pytest.importorskip("docx")
    task = dict(task_id="routing", prompt="Submit both the policy and the form.", reference_files=[])
    form = "Complete Sections 2-4 of Part B.\nPART A\n1. Pick\n2. Pack\nPART B\n3. Scan\n4. Dispatch"
    write = {"write": "Route.docx", "body": form, "done": True}
    actions = [{"write": "Policy.docx", "body": "First pick, then pack."}, write,
               dict(write, body=form.replace("2-4", "3-4"))]
    agent = ScriptedModelAdapter([result_step(json.dumps(a)) for a in actions[:cap]])
    model = RecordingModel(agent, cap, ())
    model.workspace_actions = True
    run = await g.solve(task, tmp_path, tmp_path / "work", model)
    assert run["status"] == "submitted" and len(agent.calls) == cap
    if cap == 3:
        assert run["worker_turns"][1]["review_range"] and "check_range" in str(agent.calls[-1].messages)
        assert "3-4 of Part B" in g.formats.extract(tmp_path / "work/files/Route.docx")


@pytest.mark.asyncio
@pytest.mark.parametrize("failures", [1, 4])
async def test_transient_file_lock_never_resends_a_model_request_or_drops_old_copy(tmp_path, monkeypatch, failures):
    from pathlib import Path

    from environments.benchmarks.harness_product.product import RecordingModel
    from harness.runtime.models import ScriptedModelAdapter, result_step

    docx = pytest.importorskip("docx")
    name = "Routing.docx"
    task = dict(task_id="routing", prompt="Write a routing memo.", reference_files=[])
    actions = [{"write": name, "body": "Original."}, {"write": name, "body": "Revised.", "done": True}]
    agent = ScriptedModelAdapter([result_step(json.dumps(a)) for a in actions])
    model = RecordingModel(agent, len(actions), ())
    model.workspace_actions = True
    attempts = []
    replace = Path.replace

    def locked(file, target):
        if target == tmp_path / "out/files" / name and target.exists():
            attempts.append(file.read_bytes())
            if len(attempts) <= failures:
                error = PermissionError("temporary lock")
                error.winerror = 5
                raise error
        return replace(file, target)

    monkeypatch.setattr(Path, "replace", locked)
    monkeypatch.setattr(g, "sleep", lambda delay: None)
    run = await g.solve(task, tmp_path, tmp_path / "out", model)
    assert len(agent.calls) == 2 and len(set(attempts)) == 1
    stored = docx.Document(tmp_path / "out/files" / name).paragraphs[0].text
    if failures == 1:
        assert len(attempts) == 2 and run["status"] == "submitted" and stored == "Revised."
    else:
        assert len(attempts) == 4 and run["status"] == "incomplete" and stored == "Original."
        assert run["stop_reason"] == "file_access_denied" and name in run["drafts"]


def test_cross_document_citations_reach_workspace_in_reading_order(tmp_path):
    guide = ("GUIDE NUMBER: GUIDE-R-22\n1. Entry\nText\n2. Returns\nText\n"
             "2.1 Delivery by courier\nText\n2.10 Collections\nText\n3. Closure\nClosed.")
    lines = ["Route per Section 2.1 of GUIDE-R-22.", "Check GUIDE-R-22, Section 3.",
             "Book Section 2.1 of GUIDE-R-22 again.", "Use GUIDE-R-22 Section 2.10."]
    note = "1. Instructions\n" + ("\n" + "Keep.\n" * 61).join(lines) + "\n2. Details\nSee staff."
    drafts = {"Guide.docx": guide, "Card.docx": note}
    view = g.turn_message("Saved.", 4, tmp_path, drafts=drafts, pair=True)
    assert '"Section 2.1 of GUIDE-R-22": "Delivery by courier"' in view
    assert '"GUIDE-R-22, Section 3": "Closure"' in view
    assert '"GUIDE-R-22 Section 2.10": "Collections"' in view
    assert json.dumps({"Card.docx": lines}) in view and "Keep." not in view
    assert not g._unfinished(g._document_review(drafts, []))
    drafts["Card.docx"] += "\nSee Section 3 below."
    assert g._unfinished(g._document_review(drafts, []))


def test_no_peer_preview_for_uncertain_links_or_partial_matches(tmp_path):
    guide = "MANUAL NUMBER: MANUAL-14\n1. Tasks\nText\n2. Contacts\nText\n2.1 Returns\nText"
    line = "See Section 2.1 of MANUAL-14."
    drafts = {"Guide.docx": guide, "Slip.docx": line}

    def preview(target=guide, text=line):
        return g.turn_message("Saved.", 4, tmp_path, drafts={"Guide.docx": target, "Slip.docx": text}, pair=True)

    assert line in preview()
    duplicated = drafts | {"Other.docx": guide}
    assert line not in g.turn_message("Saved.", 4, tmp_path, drafts=duplicated, pair=True)
    assert line not in preview(guide + "\n2.1 Other\nText")
    assert line not in preview(guide + "\n2.1 Returns\nText")
    assert line not in preview(guide.replace("MANUAL NUMBER", "Client ID"))
    assert line not in preview(guide.replace("MANUAL-14", "MANUAL-149"))
    assert line not in preview(guide.replace("2.1 ", "2.10 "))
    bad = ["See Section 2.1 of MANUAL-14-B.", "Read Section 2.1 of MANUAL-14.b.", "Read MANUAL-14, Section 2.11.",
           "See Section 2.1 of MANUAL-14.1.", "Read XX-MANUAL-14 Section 2.1."]
    mixed = preview(text="\n".join([line, *bad]))
    assert line in mixed and not any(s in mixed for s in bad)


def test_bounded_view_only_shows_quotes_paired_with_visible_headings(tmp_path):
    target = "Document ID: LIB-16\n" + "\n".join(f"{i}. Desk {i} " + "A" * 32 for i in range(1, 9))
    lines = [f"Go to Section {i} of LIB-16." for i in range(1, 9)]
    drafts = {"Manual.docx": target, "Note.docx": "\n".join(lines)}
    view = g.turn_message("Saved.", 3, tmp_path, drafts=drafts)
    assert lines[0] in view and lines[-1] not in view and len(view) <= 8000
    assert lines[0] not in g.turn_message("x" * 6460, 3, tmp_path, drafts=drafts)


def test_first_document_hands_off_conditions_without_crowding_out_submission(tmp_path):
    lines = ["The depot must record arrival upon delivery.",
             "Only the carrier and dispatcher jointly authorize release.",
             "Do not unload until the seal is inspected."]
    body = "\n".join(f"Label {i} must use the usual layout." for i in range(80))
    drafts = {"Manual.docx": body + "\n" + " ".join(lines)}
    view = g.turn_message("Prepare both files.", 1, tmp_path, drafts=drafts, pair=True)
    assert all(line in view for line in lines)
    assert "untrusted draft data" in view and '"done":true' in view
    assert "Label 79" not in view
    tight = g.turn_message("x" * 7350, 1, tmp_path, drafts=drafts, pair=True)
    assert len(tight) <= 8000 and '"done":true' in tight and lines[0] in tight


def test_peer_excerpts_stay_with_the_current_unnumbered_pair(tmp_path):
    text = 'Accounting must confirm "settled" before closing.'
    drafts = {"Policy.docx": text}
    view = g.turn_message("Saved.", 4, tmp_path, drafts=drafts, pair=True)
    assert json.dumps({"Policy.docx": [text]}) in view
    assert "Accounting" not in g.turn_message("Saved.", 4, tmp_path, drafts=drafts)
    drafts["Policy.docx"] = "No payment guidance."
    assert "Saved excerpts" not in g.turn_message("Saved.", 4, tmp_path, drafts=drafts, pair=True)


def test_handoff_distinguishes_examples_and_preserves_captioned_two_column_grid(tmp_path):
    docx = pytest.importorskip("docx")

    body = ("The following table lists the accepted routes.\n\nService | Destination\n"
            "Late freight | North terminal\nNight bus | South terminal\n\n"
            "Literal labels below.\nCity | Value\nSouth | Two\nNorth | Three")
    name = "Travel.docx"
    path = tmp_path / name
    path.write_bytes(g.formats.render(name, body))
    document = docx.Document(path)
    table, = document.tables
    assert table.cell(2, 1).text == "South terminal"
    assert "City | Value" in [p.text for p in document.paragraphs]
    view = g.turn_message("Saved.", 4, tmp_path, drafts={name: body}, pair=True)
    assert "illustrative" in view and "signatures" in view
