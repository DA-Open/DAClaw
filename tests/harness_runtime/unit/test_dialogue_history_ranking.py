"""Revisions can inherit relevance only through plain turns on this page."""
import pytest

from harness.dialogue_context import rank_history


def turn(position, text, parent=None, **body):
    return {"id": str(position), "position": position, "kind": "turn",
            "body": {"mode": "text", "text": text, "reply_to": f"{parent}:assistant" if parent else None, **body}}


def test_revisions_inherit_relevance_across_a_nonmatching_turn():
    query = "河狸园水温归档编号"
    rows = [
        turn(1, "河狸园水温归档编号采用蓝色版本。"),
        turn(2, "只保留登记项目。", 1),
        turn(3, "改成每周三。", 2),
        turn(4, "更正为每周五。", 3),
        turn(5, "水温偏低。"),  # One shared bigram is insufficient for this query.
        turn(6, "修改无关说明。"),
    ]
    assert [r["position"] for r in rank_history(query, reversed(rows))] == [4, 3, 1]
    assert rank_history(query, rows, question="更正前最初的编号？") == rows[:1]
    assert rank_history("黄铜烛台上架安排", rows) == []


@pytest.mark.parametrize("middle", [
    turn(2, "河狸园水温", 1, attachments=["file"]),
    turn(2, "河狸园水温", 1, memory_evidence=["fact"]),
    turn(2, "河狸园水温", 1, skills=["web_search"]),
    turn(2, "联网查询河狸园水温", 1),
    turn(2, "再查一下", 1),
    {"id": "2", "position": 2, "kind": "notice", "body": {}},
    None,
])
def test_a_missing_or_excluded_parent_breaks_the_correction_chain(middle):
    original = turn(1, "河狸园水温归档编号")
    correction = turn(3, "更正为每周五。", 2)
    rows = [correction, middle, original] if middle else [correction, original]
    assert rank_history("河狸园水温归档编号", rows) == [original]
