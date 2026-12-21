"""A new limitation can affect one comparison without reopening unrelated goals."""
from harness.runtime import messages as msg
from harness.runtime.analysis_plan import PLAN_KIND

from .test_analysis_plan import notice, turn

GOAL = "1. Show costs.\n2. Recommend a pilot for course adoption.\n3. Prioritize expansion for renewals."
ROWS = "1 rows; showing 1. Columns: period, eligible, overlap_n"


def _prior():
    messages = list(turn(ROWS, label="[goals 1]"))
    text = notice(messages, GOAL)
    assert "Decision review:" in text
    return messages + [msg.user(text, kind=PLAN_KIND)]


def test_later_receipt_reopens_only_affected_choices_once():
    history = _prior()
    limit = "Comparison limits: chronology\n" + ROWS
    history.extend(turn(limit, label="[goals 1]"))
    assert "Comparison review:" not in notice(history, GOAL)
    history.extend(turn(limit, label="[goals 2]"))
    review = notice(history, GOAL)
    assert "Comparison review:" in review and "goals [2]" in review
    assert "Decision review:" not in review
    history.append(msg.user(review, kind=PLAN_KIND))
    history.extend(turn(limit, label="[goals 2]"))
    assert "Comparison review:" not in notice(history, GOAL)
    history.extend(turn(limit, label="[goals 3]"))
    assert "goals [3]" in notice(history, GOAL)
    history.extend(turn("Comparison limits: support\n" + ROWS, label="[goals 2]"))
    review = notice(history, GOAL)
    assert "Comparison review:" in review and "common support" in review


def test_no_update_from_untrusted_preview_or_ineligible_turn():
    valid = "Comparison limits: chronology\n" + ROWS
    for body in [ROWS + "\n" + valid, "Comparison limits: chronology,private\n" + ROWS,
                 valid.replace("1 rows;", "1 rows (capped);")]:
        assert "Comparison review:" not in notice([*_prior(), *turn(body, label="[goals 2]")], GOAL)
    history = [*_prior(), *turn(valid, label="[goals 2]")]
    assert "Comparison review:" not in notice(history, "List costs; show totals")
    assert "Comparison review:" not in notice(history, GOAL, tool_calls=1)
    assert "Comparison review:" not in notice(history, GOAL, model_calls=2)
    assert "Comparison review:" not in notice(history, GOAL, required=["analysis", "csv"])
    history.insert(0, msg.tool_result("memory", "memory.read", "status: succeeded"))
    assert "Comparison review:" not in notice(history, GOAL)
