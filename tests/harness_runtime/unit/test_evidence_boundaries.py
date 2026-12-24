from types import SimpleNamespace

import pytest

from harness.results.checkers.analysis_numbers import _mask_calendar, _mask_receipt_codes
from harness.results.checkers.analysis_artifacts import _reuse_answer_cells
from harness.results.checkers.analysis_numbers import CitationProblem


def test_ambiguous_repeated_label_reports_the_problem_location():
    with pytest.raises(CitationProblem) as exc:
        _reuse_answer_cells("Totals\n{{total}} and {{total}}", [SimpleNamespace(label="total")])
    assert "2 (total)" in exc.value.write_hint


@pytest.mark.parametrize("line,masked", [
    ("on August 6.", True), ("through February 29.", True), ("on February 30.", False),
    ("August 6.", False), ("on August 6.25", False), ("on August 6 units", False),
    ("on August 6%", False),
])
def test_date_shape_does_not_erase_amounts(line, masked):
    assert (not any(char.isdigit() for char in _mask_calendar(line))) == masked


def test_literal_codes_need_a_matching_receipt_and_a_common_row():
    ref = "art_" + "a" * 32
    record = SimpleNamespace(series_numeric_columns=["price"])
    table = SimpleNamespace(ref=ref, columns=["order_id", "account_code", "price"], record=record,
                            rows=[["ORD4215", "ACT1029", "2333"], ["ORD4216", "ACT1028", "8844"]])
    for key, pair, accepted in [
        (ref, "ORD4215 ACT1029", True), (ref, "ORD4215 ACT1028", False),
        ("art_" + "e" * 32, "ORD4215 ACT1029", False), (ref, "ORD4215 ACT9999", False),
    ]:
        line = key + " " + " ".join(chr(96) + code + chr(96) for code in pair.split()) + " 445566"
        used = []
        remaining = _mask_receipt_codes(line, line, [table], used)
        assert ("ORD4215" not in remaining) == accepted
        assert used == ([ref] if accepted else [])
        assert "445566" in remaining
