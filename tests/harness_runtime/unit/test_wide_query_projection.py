"""Only known data.query row padding may disappear from a new model input."""

import pytest

from harness.contracts import ErrorCode, TaskError, ToolOutcome, ToolStatus
from harness.runtime.runner import _query_preview, _tool_text
from harness.tools.connectors.data import DATA_QUERY, _render

COLUMNS = ["row_num", "label", "a", "b", "c", "d", "e", "f"]
ROWS = [(n, "北 区  甲", -n, 0, 1.2, "001", "10%", "α") for n in range(1, 13)]
PREFIX = "query_ref: art_query\nSQL inputs: measurements\nJOIN grain review: check keys\n"
NOTICE = "\n[preview truncated; read the csv artifact for the rows]"


def preview(rows=ROWS, columns=COLUMNS):
    return PREFIX + _render(columns, rows, 10_000, capped=True)


def legacy(summary, columns=COLUMNS):
    return summary.replace("Columns: " + ", ".join(columns), f"Columns: {len(columns)}", 1)


def test_only_padding_removed_in_order_and_reversible():
    summary = preview()
    outcome = ToolOutcome(status=ToolStatus.SUCCEEDED, summary=summary, action_id="act_read",
                          artifact_refs=["art_query", "art_csv"])
    text = _tool_text(outcome, spec=DATA_QUERY)
    head, *rows = legacy(summary).rsplit("\n", len(ROWS))
    compact = [f"|{n}| 北 区  甲 |{-n}|0|1.2|001|10%| α |" for n in range(1, 13)]
    assert text == "\n".join(["status: succeeded", "csv_ref (result CSV): art_csv",
                              head, *compact, "action: act_read"])
    assert ["| " + " | ".join(c.strip(" ") for c in row[1:-1].split("|")) + " |" for row in compact] == rows
    assert outcome.summary == summary


def test_long_narrow_preview_saves_padding_without_losing_text_or_coordinates():
    rows = [(n, "partial...", -n) for n in range(20)]
    summary = preview(rows, COLUMNS[:3])
    result = _query_preview(summary)
    assert result.startswith(PREFIX)
    assert result.splitlines()[-20:] == [f"|{n}| partial... |{-n}|" for n in range(20)]
    unsafe = preview([*rows, (20, "A|B", 5)], COLUMNS[:3])
    assert _query_preview(unsafe) == legacy(unsafe, COLUMNS[:3])


def test_clipped_preview_retains_fragment_and_notice():
    head, _ = preview().rsplit("\n", 1)
    tail = "\n| 12 | 北 区  甲 | -12 | 0 | 1" + NOTICE
    result = _query_preview(head + tail)
    assert result.endswith("|11| 北 区  甲 |-11|0|1.2|001|10%| α |" + tail)
    assert len(legacy(head + tail)) - len(result) == 2 * 6 * 11


def test_words_keep_token_boundaries_and_small_numeric_savings_fall_back():
    for row in [("delivered", "denied") * 4, ("A", "B", 1, 2, 3, 4, 5, "accepted")]:
        summary = preview([row] * 12)
        assert _query_preview(summary) == legacy(summary)


@pytest.mark.parametrize("value", [
    None, "", " ", " a", "b ", "a\tb", "\u3000", "a\rb", "a|b", "a\\|b", "ends\\",
])
def test_uncertain_cell_keeps_every_row_padded(value):
    rows = [*ROWS[:-1], (12, value, *ROWS[-1][2:])]
    assert _query_preview(preview(rows)) == legacy(preview(rows))


def test_unknown_shapes_and_small_previews_keep_original_rows():
    for summary in (
        preview(ROWS[:7]),
        preview([row[:5] for row in ROWS], COLUMNS[:5]),
        preview(columns=[*COLUMNS[:-1], "A"]),
        preview() + "\nextra: art_other",
        preview().rsplit("\n", 1)[0] + "\nextra: art_other" + NOTICE,
        preview().replace("showing 12", "showing 11"),
        preview()[:-3],
        preview().replace("| 12 |", "|12 |"),
        preview().replace("| 12 |", "| 12 | 13 |"),
    ):
        assert _query_preview(summary).split("\n\n")[-1] == summary.split("\n\n")[-1]
    broken = preview().replace("| row_num |", "| different |")
    assert _query_preview(broken) == broken


@pytest.mark.parametrize("overrides", [
    {"status": ToolStatus.FAILED, "error": TaskError(code=ErrorCode.TOOL_ERROR, message="bad query")},
    {"receipt_ref": "receipt_1"},
    {"artifact_refs": ["art_query", "art_csv", "art_extra"]},
])
def test_other_outcomes_are_not_reformatted(overrides):
    outcome = ToolOutcome(status=ToolStatus.SUCCEEDED, summary=preview(),
                          artifact_refs=["art_query", "art_csv"]).model_copy(update=overrides)
    text = _tool_text(outcome, spec=DATA_QUERY)
    assert outcome.summary in text
    assert all(ref in text for ref in outcome.artifact_refs)
    if outcome.error:
        assert outcome.error.message in text
