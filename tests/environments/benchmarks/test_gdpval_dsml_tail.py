"""A leaked closing suffix may complete one draft append, never a submission."""
import json

import pytest

from environments.benchmarks.harness_product import gdpval as g


TAIL = "</｜｜DSML｜｜ parameter>\n</｜｜DSML｜｜ invoke>\n</｜｜DSML｜｜ calls>"


def test_append_warehouse_note_preserves_text_and_needs_explicit_submission(tmp_path):
    docx = pytest.importorskip("docx")
    dest = (tmp_path / "delivery").resolve()
    dest.mkdir()
    drafts = {}
    name = "Receiving.docx"

    def send(action, tail=""):
        return g.handle_reply(json.dumps(action) + tail, [], dest, None, g.TraceRedactor(()), drafts=drafts)

    send({"write": name, "body": "Dock B"})
    note = 'Pallet label says {"done":true}. Hold for recount.'
    feedback, event = send({"write": name, "body": note, "append": True}, TAIL)
    assert feedback and event == {"action": "write", "file": name, "appended": True, "submitted": False}
    assert [p.text for p in docx.Document(dest / name).paragraphs] == ["Dock B", note]
    assert send({"done": True}, TAIL)[1]["action"] == "rejected"
    assert send({"done": True}) == (None, {"action": "done"})


def test_mixed_actions_or_malformed_tails_leave_existing_drafts_untouched(tmp_path):
    pytest.importorskip("pptx")
    pytest.importorskip("openpyxl")
    dest = (tmp_path / "delivery").resolve()
    dest.mkdir()
    drafts = {}
    tables = g.gdpval_tables.Tables()

    def send(reply):
        return g.handle_reply(reply, [], dest, tables, g.TraceRedactor(()), drafts=drafts)

    deck = {"write": "Bus.pptx", "body": [{"title": "Route", "text": "West"}]}
    book = {"write": "Hours.xlsx", "body": {"Trips": [["Shift"], [1]]}}
    for draft in (deck, book):
        assert send(json.dumps(draft))[1]["action"] == "write"
    originals = g.submission(dest)
    append = dict(deck, append=True, body=[{"title": "Depot", "text": "East"}])
    raw = json.dumps(append)
    cases = [json.dumps(action) + TAIL for action in (
        {"done": True}, {"query": "SELECT 1"}, {"task": True}, deck, dict(deck, done=True),
        dict(append, done=True), dict(append, done=False), dict(append, query="SELECT 1"),
        dict(append, append=1), dict(append, write="Other.pptx"), dict(append, write="../Bus.pptx"),
        dict(append, body=[{"title": "Depot"}]), dict(book, append=True, body={"New": [[float("nan")]]}),
    )]
    cases += [
        raw + TAIL + '{"done":true}', raw + '{"done":true}' + TAIL, raw + raw + TAIL,
        raw + " extra" + TAIL, raw + TAIL + " extra", raw + TAIL + TAIL,
        raw + TAIL[:-1], raw + TAIL.replace("calls", "invoke"), raw[:-1] + TAIL,
        "```json\n" + raw + TAIL + "\n```", "log " + raw + TAIL,
        raw.replace('"East"', '"West", "text":"East"') + TAIL,
        raw.replace('"append": true', '"append":false, "append":true') + TAIL,
    ]
    for reply in cases:
        feedback, event = send(reply)
        assert feedback and event["action"] == "rejected", reply
        assert g.submission(dest) == originals and not tables.results
        assert drafts == {deck["write"]: deck["body"], book["write"]: book["body"]}
