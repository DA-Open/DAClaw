"""Claim attribution across authored Markdown, placeholders, and implicit single-cell matches."""
from types import SimpleNamespace

import pytest

from harness.results.checkers.analysis_evidence import AnalysisEvidenceError, NumberReference, QueryTable
from harness.results.checkers.analysis_numbers import cite_draft_amounts, fill_numbers, verify_numbers


pytestmark = pytest.mark.asyncio


class Evidence:
    def __init__(self, columns=("count", "returns", "share_pct"), values=("25", "25", "25"),
                 period="2026-01", sql=""):
        self.task = SimpleNamespace(goal='Compare the prior 6 months using a threshold of 45 days.')
        record = SimpleNamespace(columns=["period", *columns], series_numeric_columns=list(columns),
                                 csv_ref="csv", sql=sql)
        self.data = QueryTable("query", record, [[period, *values]])
        self.used = []

    async def table(self, ref):
        if ref != self.data.ref:
            raise AnalysisEvidenceError("missing")
        return self.data

    async def valid_query_tables(self):
        return [self.data]

    def use_columns(self, ref, columns):
        self.used.extend(columns)


def ref(column="count", period="2026-01", query="query"):
    return NumberReference(label="n", query_ref=query, column=column, row=0, period=period)


def mark(*args, **kwargs):
    return "<!-- da-ref: " + ref(*args, **kwargs).model_dump_json() + " -->"


@pytest.mark.parametrize("side", ["lower", "upper"])
async def test_mean_confidence_limit_keeps_its_own_column_even_when_values_match(side):
    columns = ("mean", "mean_lower95", "mean_upper95")
    evidence = Evidence(columns, ("25", "25", "25"))
    for label, expected in [(f"{side} confidence bound for the mean", f"mean_{side}95"), ("mean", "mean")]:
        for column in columns:
            text = f"The {label} is 25" + mark(column)
            if column == expected:
                assert await verify_numbers(evidence, text) == ["query"]
            else:
                with pytest.raises(AnalysisEvidenceError, match="metric_mismatch"):
                    await verify_numbers(evidence, text)


async def test_cash_flow_amount_rejects_duration():
    columns = ("avg_net_cash_flow", "operating_cash_flow", "月均净现金流量")
    evidence = Evidence(columns, ["25"] * len(columns))
    for column in columns:
        for suffix in (" days", " months", " 天"):
            with pytest.raises(AnalysisEvidenceError, match="unit_mismatch"):
                await verify_numbers(evidence, "25" + mark(column) + suffix)
        assert await verify_numbers(evidence, "25" + mark(column) + " USD") == ["query"]


async def test_cash_flow_periods_and_shares_keep_their_units():
    units = {"cash_flow_days": " days", "cash_flow_months": " months", "months_with_cash_flow": " months",
             "monthly_net_cash_flow": " USD", "cash_flow_pct": "%", "cash_flow_share": "%", "price_to_cash_flow": " ratio"}
    evidence = Evidence(tuple(units), ["25"] * len(units))
    for column, suffix in units.items():
        assert await verify_numbers(evidence, "25" + mark(column) + suffix) == ["query"]
    with pytest.raises(AnalysisEvidenceError, match="unit_mismatch"):
        await verify_numbers(evidence, "25" + mark("cash_flow_days") + " USD")


async def test_whole_hyphenated_metric_beats_a_matching_suffix():
    columns = ["invoices", "past_due_invoices_pct", "invoices_pct", "settled_invoices_pct"]
    evidence = Evidence(columns, ["25"] * len(columns))
    line = "Past-due invoices 25" + mark(columns[1]) + "%"
    assert await verify_numbers(evidence, line) == ["query"]
    for wrong in (line.replace(mark(columns[1]), mark(columns[2])),
                  line.replace(mark(columns[1]), mark(columns[3])), line.replace("%", " days"),
                  "Unverified ratio 1:1. " + line):
        with pytest.raises(AnalysisEvidenceError):
            await verify_numbers(evidence, wrong)


@pytest.mark.parametrize("field,label", [("code", "East Dale"), ("product_code", "São José (Loja A)")])
async def test_cited_cells_keep_the_visible_row_identifier(field, label):
    evidence = Evidence((field, "estimate"), ("West Hill", "11"))
    evidence.data.record.series_numeric_columns = ["estimate"]
    evidence.data.rows.append(["2026-01", label, "9"])
    heading = f"| {field} | period | estimate |\n|---|---|---|\n"
    row = f"| {label} | 2026-01 | 11" + mark("estimate") + " |"
    with pytest.raises(AnalysisEvidenceError, match="identifier_mismatch"):
        await verify_numbers(evidence, heading + row)
    assert await verify_numbers(evidence, heading + row.replace(label, "West Hill")) == ["query"]
    assert await verify_numbers(evidence, heading.replace(field, "Comment") + row) == ["query"]


async def test_only_standalone_exact_quote_supports_task_constants():
    evidence = Evidence()
    text = 'Task condition: "the prior 6 months"\n题设条件：“threshold of 45 days”'
    assert await verify_numbers(evidence, text) == []
    assert not evidence.used
    with pytest.raises(AnalysisEvidenceError, match="ambiguous_cell"):
        await verify_numbers(evidence, "Observed 6 months of activity")
    evidence.task.goal = "Compare the prior 16 months."
    with pytest.raises(AnalysisEvidenceError, match="task_condition"):
        await verify_numbers(evidence, 'Task condition: "6 months"')


@pytest.mark.parametrize("line", [
    'Task condition: "the prior 6 months" and measured 45',
    'Task condition: "a threshold of 45 months"',
    'Task condition: "25"',
    'Task condition: "Observed 6 months"',
    'Task condition: "6 months" ' + mark(),
])
async def test_mixed_or_unsubstantiated_conditions_fail(line):
    with pytest.raises(AnalysisEvidenceError, match="task_condition"):
        await verify_numbers(Evidence(), line)


@pytest.mark.parametrize(("line", "issue"), [
    ("25%" + mark(), "unit_mismatch"),
    ("25" + mark() + "%", "unit_mismatch"),
    ("占比为 25" + mark(), "unit_mismatch"),
    ("25 percentage points" + mark("share_pct"), "unit_mismatch"),
    ("returns: 25" + mark(), "metric_mismatch"),
    ("| returns |\n|---|\n| 25" + mark() + " |", "metric_mismatch"),
    ("| returns |\n|---|\n| *25" + mark() + "* |", "metric_mismatch"),
    ("| Share (%) |\n|---|\n| 25" + mark() + " |", "unit_mismatch"),
    ("2026-02 count 25" + mark(), "period_mismatch"),
    ("2025年数量 25" + mark(), "period_mismatch"),
    ("|2026-02|\n|---|\n| 25" + mark() + " |", "period_mismatch"),
    ("25" + mark(query="foreign"), "query_evidence_unavailable"),
])
async def test_equal_values_never_override_conflicting_context(line, issue):
    with pytest.raises(AnalysisEvidenceError, match=issue):
        await verify_numbers(Evidence(), line)


async def test_unit_also_applies_to_singleton_and_render_and_point_edits():
    evidence = Evidence(("count",), ("25",))
    with pytest.raises(AnalysisEvidenceError, match="unit_mismatch"):
        await verify_numbers(evidence, "Share 25%")
    with pytest.raises(AnalysisEvidenceError, match="unit_mismatch"):
        await fill_numbers(evidence, "{{n}}%", [ref()])
    with pytest.raises(AnalysisEvidenceError, match="unit_mismatch"):
        cite_draft_amounts("25%", {1: "25" + mark()})
    assert await verify_numbers(evidence, "25 units") == ["query"]


async def test_check_noncalendar_group_and_dates():
    for bad in ("2026-02-30", "2026-17"):
        with pytest.raises(AnalysisEvidenceError, match="period_mismatch"):
            await verify_numbers(Evidence(period=bad), "25" + mark(period=bad))
    evidence = Evidence(period="All respondents")
    assert await verify_numbers(evidence, "25" + mark(period="All respondents")) == ["query"]
    with pytest.raises(AnalysisEvidenceError, match="period_mismatch"):
        await verify_numbers(evidence, "2026-01: 25" + mark(period="All respondents"))


async def test_proposal_keeps_basis_and_requires_compatible_metric_and_unit():
    evidence = Evidence()
    proposed = "Proposal (unvalidated): share_pct > 30% based on "
    basis = "25" + mark("share_pct") + "%"
    assert await verify_numbers(evidence, proposed + basis) == ["query"]
    assert evidence.used == ["share_pct"]
    for invalid in (proposed + "25%", proposed + "25" + mark() + "%", proposed + basis + " and rose 30%",
                    proposed + "25" + mark("share_pct"), proposed.replace("unvalidated", "validated") + basis,
                    proposed + "25" + mark("share_pct", query="foreign") + "%"):
        with pytest.raises(AnalysisEvidenceError):
            await verify_numbers(evidence, invalid)


async def test_statistic_checks_specific_projection_of_locked_query():
    text = "Average: 25" + mark("value")
    for projection in ("25", "raw_value", "max(value)"):
        evidence = Evidence(("value",), ("25",), sql=f"select period, {projection} as value from src")
        with pytest.raises(AnalysisEvidenceError, match="derived_source"):
            await verify_numbers(evidence, text)
    evidence = Evidence(("value",), ("25",), sql="select period, avg(value) as value from src group by period")
    assert await verify_numbers(evidence, text) == ["query"]
    evidence = Evidence(("share_pct",), ("25",), sql="select period, count(*) as share_pct from src group by period")
    with pytest.raises(AnalysisEvidenceError, match="unit_mismatch"):
        await verify_numbers(evidence, "25%" + mark("share_pct"))


@pytest.mark.parametrize(("text", "sql"), [
    ("Average: ", "select period, avg_value as value from src"),
    ("Mean: ", "with t as (select period, avg(x) m from src group by 1) select period,m as value from t"),
    ("Number of scores above average: ", "select period, count(*) as value from src where score>avg_score group by 1"),
    ("超过平均的样本数为 ", "select period, count(*) as value from src where score>avg_score group by 1"),
])
async def test_no_assumption_that_average_is_the_outermost_function(text, sql):
    assert await verify_numbers(Evidence(("value",), ("25",), sql=sql), text+"25"+mark("value")) == ["query"]


async def test_named_cte_cannot_disguise_wrong_aggregate():
    sql = "with t as (select period,max(x) as m from src group by 1) select period,m as value from t"
    with pytest.raises(AnalysisEvidenceError, match="derived_source"):
        await verify_numbers(Evidence(("value",), ("25",), sql=sql), "Mean: 25" + mark("value"))


@pytest.mark.parametrize("statement", [
    "select period, quantity as share_pct from src",
    "select period, cast(ratio as decimal(6,2)) as share_pct from src",
])
async def test_renaming_does_not_convert_units(statement):
    evidence = Evidence(("share_pct",), ("25",), sql=statement)
    with pytest.raises(AnalysisEvidenceError, match="unit_mismatch"):
        await verify_numbers(evidence, "25%" + mark("share_pct"))


async def test_same_unit_wrong_metric_requires_author_to_reselect():
    evidence = Evidence(("sales_usd", "refunds_usd"), ("25", "25"))
    with pytest.raises(AnalysisEvidenceError, match="metric_mismatch"):
        await verify_numbers(evidence, "Sales: 25 USD" + mark("refunds_usd"))
    assert await verify_numbers(evidence, "Sales: 25 USD" + mark("sales_usd")) == ["query"]


async def test_observation_period_and_population_are_not_the_measured_column():
    cols = ("days", "agents", "avg_delay", "late_pct", "refund_pct")
    evidence = Evidence(cols, ["25"] * len(cols), sql=(
        "SELECT period, count(*) AS days, count(distinct staff) AS agents, avg(delay) AS avg_delay, "
        "avg(late)*100 AS late_pct, avg(refund)*100 AS refund_pct FROM queue GROUP BY period"))
    delay = "25" + mark("avg_delay") + " hours"
    share = "25" + mark("late_pct") + "%"
    for text in (f"The agents who handle escalations average {delay} delay.",
                 f"The share of days with late deliveries was {share}.",
                 f"Two days earlier the late rate was {share}.",
                 f"Late: {share} of days and refund: 25{mark('refund_pct')}%."):
        assert await verify_numbers(evidence, text) == ["query"]
    for wrong in (f"Days: {share}.", f"Agents: {delay}.", f"Two days earlier refund: {share}.",
                  f"Total days before launch: {share}.", f"Agents who resigned average {delay} loss.",
                  f"Share of days with refund: {share}.", f"Agents who resigned: {delay}.",
                  f"| days |\n|---|\n| {share} |", "Days: 25" + mark("agents")):
        with pytest.raises(AnalysisEvidenceError):
            await verify_numbers(evidence, wrong)


async def test_equal_rates_are_not_interchangeable_across_a_shared_population():
    alarm, fault = "pct_days_alarm_gt3", "pct_days_fault_gt1"
    evidence = Evidence(["days", alarm, fault], ["25"] * 3)
    a, b = "25" + mark(alarm) + "%", "25" + mark(fault) + "%"
    start = "Share of days with an alarm above the cutoff was "
    for text in (start + a, start + a + ", while two days earlier it was " + a):
        assert await verify_numbers(evidence, text) == ["query"]
        with pytest.raises(AnalysisEvidenceError, match="metric_mismatch"):
            await verify_numbers(evidence, text.replace(a, b))
    assert await verify_numbers(evidence, start + a + ". Share of days with a fault: " + b) == ["query"]
    with pytest.raises(AnalysisEvidenceError, match="metric_mismatch"):
        await verify_numbers(evidence, start + a + ", while two days earlier it was " + b)


async def test_quoted_field_binds_only_to_the_immediate_verified_value():
    column, other = "parcels_gt18", "parcels_gt28"
    evidence = Evidence((column, other), ("7", "7"))
    value = "7" + mark(column)
    line = f"At dispatch, `{column}` is {value}."
    assert await verify_numbers(evidence, line) == ["query"]
    with pytest.raises(AnalysisEvidenceError, match="uncited_percentage"):
        await verify_numbers(evidence, line + " Damage reached 18%.")
    with pytest.raises(AnalysisEvidenceError, match="number_value_mismatch"):
        await verify_numbers(evidence, line.replace("is 7", "is 8"))
    with pytest.raises(AnalysisEvidenceError, match="metric_mismatch"):
        await verify_numbers(evidence, line.replace(mark(column), mark(other)) + " Later: " + value)


@pytest.mark.parametrize("text", [
    "`18` is ", "`parcels_gt19` is ", "`PARCELS_GT18` is ", "parcels_gt18 is ",
    "`parcels_gt18` was logged. Elsewhere: ", "`parcels_gt18` is 18% of ",
])
async def test_quoted_field_cannot_borrow_a_citation_elsewhere(text):
    evidence = Evidence(("parcels_gt18", "count"), ("7", "7"))
    with pytest.raises(AnalysisEvidenceError, match="uncited_"):
        await verify_numbers(evidence, text + "7" + mark("parcels_gt18"))


async def test_thresholded_duration_count_is_not_the_tested_percentage():
    col = "hours_loss_pct_gt5"
    sql = f"SELECT period, sum(CASE WHEN loss_pct > 5 THEN 1 ELSE 0 END) AS {col} FROM jobs GROUP BY period"
    evidence = Evidence([col], ["25"], sql=sql)
    value = "25" + mark(col)
    assert await verify_numbers(evidence, value + " hours") == ["query"]
    pair = Evidence(["hours", col], ["25", "25"], sql=sql.replace("period,", "period, count(*) AS hours,"))
    assert await verify_numbers(pair, f"{value} hours above target and {value} hours above target.") == ["query"]
    for suffix in ["%", " days", " percentage points"]:
        with pytest.raises(AnalysisEvidenceError, match="unit_mismatch"):
            await verify_numbers(evidence, value + suffix)
    for expr in ["loss_pct", "avg(loss_pct)", "sum(CASE WHEN loss_pct > 5 THEN 7 ELSE 0 END)"]:
        other = Evidence([col], ["25"], sql=f"SELECT period, {expr} AS {col} FROM jobs")
        with pytest.raises(AnalysisEvidenceError, match="unit_mismatch"):
            await verify_numbers(other, value + " hours")


@pytest.mark.parametrize("column,display,wrong", [
    ("spread_gt5pp_pct", "%", " pp"),
    ("change_above2pp_count", " units", "%"),
    ("difference_lt3pct_pp", " pp", "%"),
])
async def test_threshold_unit_does_not_override_result_unit(column, display, wrong):
    evidence = Evidence((column,), ("25",))
    assert await verify_numbers(evidence, "25" + mark(column) + display) == ["query"]
    with pytest.raises(AnalysisEvidenceError, match="unit_mismatch"):
        await verify_numbers(evidence, "25" + mark(column) + wrong)


async def test_threshold_alias_does_not_convert_percentage_points():
    col = "spread_gt5pp_pct"
    evidence = Evidence((col,), ("25",), sql=f"select period, spread_pp as {col} from source")
    with pytest.raises(AnalysisEvidenceError, match="unit_mismatch"):
        await verify_numbers(evidence, "25%" + mark(col))
    with pytest.raises(AnalysisEvidenceError, match="unit_mismatch"):
        await verify_numbers(Evidence(("spread_pp",), ("25",)), "25%" + mark("spread_pp"))
    with pytest.raises(AnalysisEvidenceError, match="percentage_scale"):
        await verify_numbers(Evidence((col,), ("0.25",)), "25%" + mark(col))


@pytest.mark.parametrize("text", ["Symbol 004017.AX", "| 004017.AX | Transit |", "设备编号：004017.AX。"])
async def test_numeric_code_needs_an_exact_text_cell(text):
    evidence = Evidence(("code", "count"), ("004017.AX", "25"))
    evidence.data.record.series_numeric_columns = ["count"]
    assert await verify_numbers(evidence, text + " 25" + mark()) == ["query"]
    with pytest.raises(AnalysisEvidenceError):
        await verify_numbers(evidence, text.replace("004017", "4017"))
    with pytest.raises(AnalysisEvidenceError):
        await verify_numbers(evidence, text.replace("AX", "AY"))
    with pytest.raises(AnalysisEvidenceError):
        await verify_numbers(evidence, text + " 4017 units")
    evidence.data.record.series_numeric_columns.append("code")
    with pytest.raises(AnalysisEvidenceError):
        await verify_numbers(evidence, text)


@pytest.mark.parametrize("claim", [
    "4017.75", "4017.USD", "4017.KG", "$4017.AX", "4017.AX%", "4017.AX units", "USD4017", "X4017.USD",
])
async def test_text_cells_cannot_hide_numeric_claims_as_codes(claim):
    evidence = Evidence(("code", "count"), (claim.removeprefix("$").removesuffix("%").split()[0], "25"))
    evidence.data.record.series_numeric_columns = ["count"]
    with pytest.raises(AnalysisEvidenceError):
        await verify_numbers(evidence, "Symbol " + claim)


@pytest.mark.parametrize("code", ["P781", "X024.ZL"])
async def test_bare_alphanumeric_code_requires_whole_cell(code):
    evidence = Evidence(("part", "count"), (code, "25"))
    evidence.data.record.series_numeric_columns = ["count"]
    assert await verify_numbers(evidence, f"Part `{code}`") == []
    with pytest.raises(AnalysisEvidenceError):
        await verify_numbers(evidence, f"Part `{code}X`")


async def test_numeric_cell_does_not_prove_a_code_with_the_same_digits():
    evidence = Evidence(("part", "count"), ("P781", "781"))
    evidence.data.record.series_numeric_columns = ["count"]
    for label in ("P781.QX", "00781.AX", "R781"):
        with pytest.raises(AnalysisEvidenceError, match="unverified_identifier"):
            await verify_numbers(evidence, "SKU " + label)


async def test_percentage_of_time_buckets_uses_the_calculation_over_the_suffix():
    field = "late_gt4_pct_days"
    pred = "CASE WHEN delay IS NOT NULL THEN CASE WHEN delay>4 THEN 1.0 ELSE 0.0 END END"
    query = (f"WITH flags AS (SELECT *, {pred} AS hit FROM parcels), "
             "active AS (SELECT * FROM flags WHERE active) "
             f"SELECT period, ROUND(AVG(hit)*100,1) AS {field} FROM active GROUP BY period")
    e = Evidence([field], ["25"], sql=query)
    cell = "25" + mark(field)
    assert await verify_numbers(e, cell + "%") == ["query"]
    with pytest.raises(AnalysisEvidenceError, match="unit_mismatch"):
        await verify_numbers(e, cell + " days")
    for invalid in (query.replace("AVG(hit)*100", "SUM(hit)"), query.replace("AVG(hit)", "AVG(delay)"),
                    query.replace("*100", "*10"), query.replace("*100", ""), query.replace("1.0", "10.0"),
                    query.replace("AVG(hit)", "COUNT(hit)"), query.replace("0.0 END", "3.0 END"),
                    query.replace("SELECT * FROM flags", "SELECT * REPLACE (delay AS hit) FROM flags")):
        with pytest.raises(AnalysisEvidenceError, match="unit_mismatch"):
            await verify_numbers(Evidence([field], ["25"], sql=invalid), cell + "%")
    total = Evidence([field], ["25"], sql=query.replace("ROUND(AVG(hit)*100,1)", "SUM(hit)"))
    assert await verify_numbers(total, cell + " days") == ["query"]
