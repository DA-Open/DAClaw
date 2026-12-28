"""Check text and slide count through the saved presentation."""
from io import BytesIO

import pytest

from environments.benchmarks.harness_product.gdpval_files import render

pptx = pytest.importorskip("pptx")


def test_slide_paragraphs_preserve_line_order_and_do_not_mask_chart_errors():
    rows = ["Inventory", "", "• Two lots", "Inspect on arrival"]
    slide = {"title": "Dispatch", "text": rows}
    original = render("Update.pptx", [slide])
    deck = pptx.Presentation(BytesIO(original))
    assert deck.slides[0].placeholders[1].text == "\n".join(rows)
    assert slide["text"] == rows
    with pytest.raises(ValueError, match="expected slides"):
        render("Update.pptx", [{**slide, "text": ["A", {"row": 3}]}])
    chart = {"sheet": "Lots", "x": "b", "y": ["A"]}
    book = {"Ship.xlsx": {"Lots": [("Units", "Day"), (31, 1), (30, 2), (27, 2.0)]}}
    with pytest.raises(ValueError, match="chart category repeats in B3 and B4"):
        render("Update.pptx", [{**slide, "chart": chart}], calculated_books=book)


def test_title_and_multiline_body_fit_independently():
    heading = "Staffing and delivery windows for the northern and southern warehouses during inventory week"
    lines = "\n".join(f"Gate {i}: inspect the seal before dispatch." for i in range(12))
    items = [{"title": "Schedule", "text": lines}, {"title": heading, "text": "Opens at noon."},
             {"title": "Receiving\nNight shift", "text": "Unload.\n\nClose at midnight."}]
    deck = pptx.Presentation(BytesIO(render("Dispatch.pptx", items)))
    assert len(deck.slides) == len(items)
    headings, sizes = [], []
    for slide, item in zip(deck.slides, items, strict=True):
        assert slide.shapes.title.text == item["title"]
        assert slide.placeholders[1].text == item["text"]
        title = slide.shapes.title.text_frame.paragraphs[0].font.size
        content = slide.placeholders[1].text_frame.paragraphs[0].font.size
        assert title and content and title.pt > content.pt >= 14
        headings.append(title.pt)
        sizes.append(content.pt)

    body = deck.slides[0].placeholders[1]
    assert sum(p.font.size.pt for p in body.text_frame.paragraphs) <= body.height.pt
    assert headings[1] < headings[0]
    assert sizes[0] < sizes[2]


@pytest.mark.parametrize("label", ["https://example.invalid", "file: data", "external: Books",
                                   "javascript: run", "mailto: team", "Series: =A1", "data: secret"])
def test_chart_qualified_headers_keep_link_and_expression_guards(label):
    from environments.benchmarks.harness_product.gdpval_files import chart_values
    spec = {"sheet": "Lots", "x": "A", "y": ["B"]}
    book = [("Day", label), (1, 10), (2, 9)]
    with pytest.raises(ValueError, match="chart"):
        chart_values(spec, {"Orders.xlsx": {"Lots": book}})


@pytest.mark.parametrize("name", ["Stock", "Stock: Available"])
def test_graph_reuses_stored_data_and_detects_stale_exports(tmp_path, name):
    from environments.benchmarks.harness_product import gdpval as g

    pytest.importorskip("formulas")
    files = tmp_path / "bundle"
    files.mkdir()
    tables = g.gdpval_tables.Tables()
    stock = {"rows": [["Day", name, "Ordered"], [1, 200, 0],
                      ["=A2+1", "=B2-2", "=C2+2"]], "fill_to": 32, "totals": ["C"]}
    chart = {"sheet": "Lots", "x": "A", "y": ["B", "C"]}
    workbook = {"write": "Stock.xlsx", "body": {"Lots": stock}}
    deck = {"write": "Shift.pptx", "body": [{"title": "Handover", "text": "Stock on hand"},
                                             {"title": "Trend", "text": "• Counts by day", "chart": chart}]}
    g.operate(workbook, [], files, tables)
    g.operate(deck, [], files, tables)
    assert g.operate({"done": True}, [], files, tables) is None

    def check(initial):
        saved = pptx.Presentation(files / "Shift.pptx")
        assert saved.slide_width / saved.slide_height == pytest.approx(16/9)
        page = saved.slides[1]
        assert page.placeholders[1].text == "• Counts by day"
        assert page.placeholders[1]._element.xpath(".//a:buNone")
        plot, = [s for s in page.shapes if s.has_chart]
        assert plot.left > page.placeholders[1].left + page.placeholders[1].width
        assert plot.left + plot.width <= saved.slide_width
        assert [s.name for s in plot.chart.series] == [name, "Ordered"]
        assert list(plot.chart.series[0].values) == [initial - i*2 for i in range(31)]
        assert list(plot.chart.series[1].values) == [i*2 for i in range(31)]
        assert [str(k.label) for k in plot.chart.plots[0].categories] == [str(i) for i in range(1, 32)]
    check(200)
    stock["rows"][1][1] = 175
    before = (files / "Stock.xlsx").read_bytes()
    with pytest.raises(ValueError, match="refresh"):
        g.operate({**workbook, "done": True}, [], files, tables)
    assert before == (files / "Stock.xlsx").read_bytes()
    g.operate(workbook, [], files, tables)
    with pytest.raises(ValueError, match="refresh"):
        g.operate({"done": True}, [], files, tables)
    check(200)
    assert g.operate({**deck, "done": True}, [], files, tables) is None
    check(175)


@pytest.mark.parametrize("case", ["external", "unknown", "ambiguous", "missing", "unsafe", "repeat", "invalid"])
def test_graph_selection_rejects_invalid_or_ambiguous_sources(case):
    from environments.benchmarks.harness_product.gdpval_files import chart_values
    spec = {"sheet": "Lots", "x": "A", "y": ["B"]}
    table = [("Day", "Units"), (1, 8), (2, 6)]
    books = {"Stock.xlsx": {"Lots": table}}
    if case == "external":
        spec["file"] = "external.xlsx"
    elif case == "unknown":
        spec["sheet"] = "missing"
    elif case == "ambiguous":
        books["Other.xlsx"] = books["Stock.xlsx"]
    elif case == "missing":
        table[2] = (2, None)
    elif case == "unsafe":
        table[2] = ("=1+1", 9)
    elif case == "repeat":
        spec["y"] = ["B", "b"]
    else:
        spec["y"] = ["C"]
    with pytest.raises(ValueError, match="chart"):
        chart_values(spec, books)
