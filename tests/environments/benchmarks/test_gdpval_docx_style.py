"""Author-selected DOCX typography across writes, previews and delivery."""
import json

import pytest

from environments.benchmarks.harness_product import gdpval as g

docx = pytest.importorskip("docx")


def test_first_write_can_use_style_when_the_page_calls_for_it(tmp_path):
    brief = "Bulletin style guide\nTypeface: Georgia, 12 pt."
    visible = g.turn_message(brief, 6, tmp_path, drafts={})
    assert brief in visible and '"style"' in visible and "size_pt" in visible
    assert '"style"' not in g.turn_message("Compute the freight totals.", 6, tmp_path, drafts={})


def test_docx_style_updates_apply_to_paragraphs_and_tables(tmp_path):
    from docx.oxml.ns import qn

    dest = tmp_path / "output"
    dest.mkdir()
    path = dest / "Museum.DOCX"
    drafts, tables = {}, g.gdpval_tables.Tables()

    def send(body, **options):
        raw = json.dumps(dict(write=path.name, body=body, **options))
        return g.handle_reply(raw, [], dest, tables, g.TraceRedactor(()), drafts=drafts)

    opening = "Visitor guide\nExhibit | Floor | Open\nPaintings | 3 | Yes"
    receipt, _ = send(opening)
    assert f"{path.stat().st_size} bytes" in receipt and "style" in receipt
    style = dict(font="Noto Sans", size_pt=10.5, line_spacing=1.15)
    receipt, event = send("Tour times", append=True, style=style)
    assert event["appended"] and "Noto Sans" in receipt
    prompt = g.turn_message("Review", 5, dest, drafts=drafts, parts=[(".docx", 0, 1)])
    assert "Noto Sans" in prompt and "Visitor guide" in prompt and "Tour times" in prompt
    assert drafts == {path.name: opening + "\nTour times"}
    send("Morning", append=True, style={"font": "Arial"})
    message, event = send("Evening", append=True, done=True)
    assert message is None and event["submitted"]
    doc = docx.Document(path)
    assert [p.text for p in doc.paragraphs] == ["Visitor guide", "Tour times", "Morning", "Evening"]
    table, = doc.tables
    assert table.cell(0, 0).paragraphs[0].runs[0].bold
    assert not table.cell(1, 0).paragraphs[0].runs[0].bold
    expected = {qn("w:" + script): "Arial" for script in ("ascii", "hAnsi", "eastAsia", "cs")}
    defaults, = doc.styles.element.xpath("./w:docDefaults/w:rPrDefault/w:rPr/w:rFonts")
    assert defaults.attrib == expected
    for p in doc.paragraphs + [c.paragraphs[0] for row in table.rows for c in row.cells]:
        assert p.paragraph_format.line_spacing == 1.15
        for run in p.runs:
            assert run.font.name == "Arial" and run.font.size.pt == 10.5
            assert run._r.rPr.rFonts.attrib == expected
            assert run._r.rPr.find(qn("w:szCs")).get(qn("w:val")) == "21"
    assert "Paintings" in g.formats.extract(path) and "Arial" not in g.formats.extract(path)
    assert not any(link.is_external for link in doc.part.rels.values())


def test_docx_style_rejection_is_atomic_and_replacement_returns_to_defaults(tmp_path):
    dest = tmp_path / "output"
    dest.mkdir()
    path = dest / "Shift.docx"
    drafts = {}

    def send(**action):
        return g.handle_reply(json.dumps(action), [], dest, None, g.TraceRedactor(()), drafts=drafts)

    opening = "1. Opening\nUnlock.\n2. Close\nLock."
    assert send(write=path.name, body=opening, style={"font": "宋体"})[1]["action"] == "write"
    original = path.read_bytes()
    for bad in (None, {}, [], {"font": "http://remote"}, {"font": "x\nfoo"}, {"font": "x" * 65},
                {"size_pt": True}, {"size_pt": 10.1}, {"size_pt": 73}, {"size_pt": float("nan")},
                {"line_spacing": 0}, {"line_spacing": "2"}, {"line_spacing": float("inf")}, {"xml": "<w:b/>"}):
        _, event = send(write=path.name, body="Leak", append=True, style=bad, done=True)
        assert event["action"] == "rejected"
    assert send(write=path.name, body="3. Key", style={"font": "Arial"})[1]["action"] == "rejected"
    assert send(write="plain.txt", body="Leak", style={"font": "Arial"})[1]["action"] == "rejected"
    assert path.read_bytes() == original and drafts == {path.name: opening}
    assert not (dest / "plain.txt").exists()
    assert send(write=path.name, body="Print in Arial, size 10.")[1]["action"] == "write"
    paragraph, = docx.Document(path).paragraphs
    assert paragraph.runs[0].font.name is None and paragraph.runs[0].font.size is None
    assert paragraph.paragraph_format.line_spacing is None


def test_document_paragraph_arrays_follow_the_same_append_and_submission_checks(tmp_path):
    dest = tmp_path / "files"
    dest.mkdir()
    drafts = {}
    name = "Workshop.DOCX"

    def send(lines, **changes):
        action = {"write": name, "body": lines, **changes}
        return g.handle_reply(json.dumps(action), [], dest, None, g.TraceRedactor(()), drafts=drafts)

    start = ["1. Receiving", "Closed on Tuesday.", "", "2. Safety", "Wear gloves."]
    _, first = send(start, style={"font": "Arial"})
    assert first["action"] == "write" and not first["submitted"] and drafts[name] == "\n".join(start)
    prior = (dest / name).read_bytes()
    for bad in ([], ["   ", ""], ["Text", 5], ["Text", {"done": True}], [["Text"]], [None], [False]):
        assert send(bad, done=True)[1]["action"] == "rejected"
    assert send(["3. Storage", "Keep dry."], done=True)[1]["action"] == "rejected"
    assert (dest / name).read_bytes() == prior
    more = ["3. Storage", 'Sample label: {"done":true}']
    _, event = send(more, append=True)
    assert event["appended"] and not event["submitted"]
    assert drafts[name] == "\n".join(start + more)
    saved = docx.Document(dest / name)
    assert [p.text for p in saved.paragraphs] == start + more
    assert saved.paragraphs[-1].runs[0].font.name == "Arial"
    result = g.handle_reply('{"done":true}', [], dest, None, g.TraceRedactor(()), drafts=drafts)
    assert result[0] is None and result[1]["action"] == "done"
