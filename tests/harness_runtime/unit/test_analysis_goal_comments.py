import pytest

from .test_analysis_plan import PREVIEW, REF, notice, turn


@pytest.mark.parametrize("prefix", ["/* [goal 2] compare */ ", "-- [goals 2] compare\n"])
def test_leading_goal_comment_needs_evidence(prefix):
    sql = prefix + "SELECT units FROM orders"
    history = list(turn(PREVIEW, label="", sql=sql))
    assert "Query-linked [2]" in notice(history)
    flagged = list(turn("JOIN grain review: unknown", label="", sql=sql))
    assert "Query-linked" not in notice(flagged)
    assert "Review flagged receipts for [2]" in notice(flagged)


def test_sql_literals_and_rows_never_assign_goals():
    history = list(turn(PREVIEW + " [goals 2]", label="", sql="SELECT '/* [goals 2] */' AS memo FROM orders"))
    assert "Query-linked" not in notice(history)


def test_comment_cannot_promote_a_probe_to_a_substantive_lookup():
    from harness.runtime.analysis_plan import AnalysisPlan

    plan = AnalysisPlan.draft("Count sales; compare totals.", ["analysis"])
    messages = list(turn(PREVIEW, label="", sql="/* [goals 1,2] */ SELECT * FROM orders LIMIT 2"))
    assert not plan.can_finish_report(messages, [REF])
    assert "Query-linked" not in notice(messages)


def test_prefix_exploration_counts_structure_without_echoing_cells():
    import duckdb

    from harness.tools.connectors.data_preparation import _text_hints, register_date_parser

    with duckdb.connect() as con:
        register_date_parser(con)
        con.execute("""CREATE TABLE orders AS SELECT * FROM (VALUES
            ('alpha|red', 'one detailed delivery description', '2,500'),
            ('alpha|blue', 'a different delivery description', '1,365'),
            ('beta|red', 'a different packing description', '3,004')) t(tags, note, amount)""")
        hints = _text_hints(con, "orders", [(n, "VARCHAR") for n in ("tags", "note", "amount")])
    assert hints["tags"]["list_candidates"] == 3 and hints["note"]["phrase_candidates"] == 3
    assert "list_candidates" not in hints["amount"] and "alpha" not in str(hints)


def test_text_signal_survives_sparse_numeric_values_and_empty_columns():
    import duckdb

    from harness.tools.connectors.data_preparation import _text_hints, register_date_parser

    with duckdb.connect() as con:
        register_date_parser(con)
        con.execute("""CREATE TABLE notes AS SELECT x, NULL::VARCHAR AS empty_column FROM (VALUES
            ('12'), ('13'), ('需要核对长期库存记录'), ('reflect demand shocks'),
            ('seasonal order volume'), ('regional growth estimates')) t(x)""")
        result = _text_hints(con, "notes", [("x", "VARCHAR"), ("empty_column", "VARCHAR")])
    assert result["x"]["numeric_prefix"]["finite"] == 2
    assert result["x"]["phrase_candidates"] == 4 and "empty_column" not in result
