import json

import pytest

from environments.benchmarks.harness_product import gdpval


@pytest.fixture
def dest(tmp_path):
    folder = tmp_path / "deliverables"
    folder.mkdir()
    return folder


@pytest.mark.parametrize("rows", [[[]], [[None]], [["  "]], [[""]]])
def test_empty_workbook_is_only_a_draft(dest, rows):
    empty = {"write": "draft.xlsx", "body": {"Template": rows}}
    gdpval.operate(empty, [], dest)
    # Inputs can contain a legitimate blank template. It cannot serve as an answer by itself.
    assert gdpval.formats.extract(dest / "draft.xlsx").startswith("Sheet: Template")
    with pytest.raises(ValueError, match="unreadable submission"):
        gdpval.operate({"done": True}, [], dest)
    good = {"write": "draft.xlsx", "body": {"Template": [[]], "Checks": [[0], [False]]}}
    gdpval.operate(good, [], dest)
    previous = gdpval.submission(dest)
    with pytest.raises(ValueError, match="unreadable submission"):
        gdpval.operate(dict(empty, done=True), [], dest)
    assert gdpval.submission(dest) == previous
    assert gdpval.operate({"done": True}, [], dest) is None


@pytest.mark.parametrize("value", [0, False, "=1-1", "item"])
def test_single_payload_cell_is_sufficient(dest, value):
    action = {"write": "delivery.xlsx", "body": {"Recorded": [[value]]}, "done": True}
    assert gdpval.operate(action, [], dest) is None


def test_numbered_rows_follow_array_order_and_append_rules(dest):
    xl = pytest.importorskip("openpyxl")
    drafts, tables = {}, gdpval.gdpval_tables.Tables()

    def write(body, **flags):
        raw = json.dumps({"write": "stock.xlsx", "body": body, **flags})
        return gdpval.handle_reply(raw, [], dest, tables, gdpval.TraceRedactor(()), drafts=drafts)[1]

    assert write({"Notes": [["Region"], ["East"]]})["submitted"] is False
    rows = {"1": ["Oak", 0], "0": ["Material", "Units"]}
    event = write({"Stock": rows, "Labels": {"1": ["East"], "0": ["Region"]}}, append=True)
    assert event["action"] == "write" and event["appended"] and not event["submitted"]
    assert event["sheet_rows"] == {"Notes": 2, "Stock": 2, "Labels": 2}
    assert write({"Stock": {"0": ["Material", "Units"], "1": ["Pine", 5]}}, append=True)["submitted"] is False
    book = xl.load_workbook(dest / "stock.xlsx")
    try:
        assert list(book["Stock"].values) == [("Material", "Units"), ("Oak", 0), ("Pine", 5)]
        assert list(book["Labels"].values) == list(book["Notes"].values)
        assert not book["Labels"].tables and not book["Notes"].tables
    finally:
        book.close()


def test_ambiguous_numbered_rows_never_replace_an_existing_draft(dest):
    tables = gdpval.gdpval_tables.Tables()
    tables.query("SELECT 7 AS units")
    action = {"write": "stock.xlsx", "body": {"Notes": [["Region"], ["East", False]]}}
    gdpval.operate(action, [], dest, tables)
    previous = gdpval.submission(dest)
    for spec in (
        '{"0":[1],"0":[2]}', '{"1":[1]}', '{"0":[1],"2":[2]}', '{"0":[1],"-1":[0]}',
        '{"0":[1],"01":[2]}', '{"0":[1],"result":1}', '{"0":[1],"rows":[[4]]}',
        '{"0":[1],"1":[2,3]}', '{"0":[]}', '{"0":"bad"}', '{"0":[1],"1":null}',
        '{"0":[1],"' + "9" * 5000 + '":[2]}',
    ):
        raw = '{"write":"stock.xlsx","body":{"Stock":' + spec + '}}'
        _, event = gdpval.handle_reply(raw, [], dest, tables, gdpval.TraceRedactor(()))
        assert event["action"] == "rejected"
        assert gdpval.submission(dest) == previous
