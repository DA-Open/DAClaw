"""Count user goals without inferring tasks from a typed reference list."""

import pytest

from harness.runtime.analysis_plan import AnalysisPlan


def goals(prompt):
    plan = AnalysisPlan.draft(prompt, ["analysis"])
    return plan.goals if plan else 1


@pytest.mark.parametrize("prompt", [
    "How many visits?\nData dictionary:\n1. unit: VARCHAR(30) - ward\n2. visits: INTEGER",
    "表结构：\n1. 入库\n   - 仓号（文本）：仓库编号\n   - 重量（小数）：公斤\n"
    "2. 仓库\n   - 仓号（文本）\n   - 名称（文本）\n请统计总重量。",
    '## Table schemas\n1. `sessions`:\n   * "start time" (TIMESTAMP): local time\n'
    '   * `elapsed`: DECIMAL(10, 2)\n\n2. users:\n   - id: BIGINT\nHow long was the session?',
    "本批共有多少件？\r\n字段说明：\r\n（1）件数：整数\r\n（2）品名：文本",
])
def test_typed_dictionary_does_not_activate_a_plan_for_one_question(prompt):
    assert AnalysisPlan.draft(prompt, ["analysis"]) is None
    closing = AnalysisPlan.draft(prompt, ["analysis"], closing=True)
    assert closing.analysis_only and closing.goals == 1


@pytest.mark.parametrize("prompt, expected", [
    ("1. Count events.\nField dictionary:\n1) when: DATE\n2) kind: TEXT\n2. Compare sites.", 2),
    ("字段字典：\n（1）城市（文本）：所在城市\n（2）票价（数值）：元\n1、求均值。\n2、比较城市。", 2),
    ("1. Sum minutes.\nData dictionary:\n- minutes: INTEGER\n- name: TEXT\n"
     "2. Compare the two groups\n   after removing duplicates.\n3. List gaps.", 3),
    ("Compare lines; rank by delay.\nTable schema:\n- departure: TIMESTAMP\n- platform: TEXT", 2),
    ("Table schemas:\n1. devices\n   - code: TEXT\n   - watts: DOUBLE\n"
     "1. Compare devices.\n2. Report totals.\n3. Explain outliers.", 3),
    ("字段说明：\n- 里程：整数\n- 编号：文本\n汇总里程；列出路线；检查缺失。", 3),
])
def test_reference_rows_do_not_swallow_following_prompts(prompt, expected):
    assert goals(prompt) == expected


@pytest.mark.parametrize("prompt, expected", [
    ("1. Show values over 2.5.\n2. Compare a and b.\n3. Explain adjustments.", 3),
    ("1、列出季度。\n2、标注单位。\n3、列出空值。", 3),
    ("Data dictionary:\n1. Compare `age` and `year`.\n2. Explain the field types.", 2),
    ("1. Metrics:\n   - Summarize the sample.\n   - Plot changes.\n2. Compare teams.", 4),
    ("1. Explain the phrase “字段说明：”.\n2. Describe the results.", 2),
    ("1. Check the query.\n> Table schemas:\n> 1. t\n> - k: INT\n2. Compare results.", 2),
    ("1. Use `SELECT CAST(a AS INT)`.\n   Keep all rows.\n2. Review unusual codes.", 2),
    ("Table schemas:\n1. Report change:\n   - a: INT\n2. Explain b.", 3),
    ("Data dictionary:\n1. hours: INTEGER?\n2. hours: TEXT?", 2),
    ("字段说明：\n1. 工时：整数\n2. 汇总\n   - 总量: INT\n3. 比较各组。", 3),
    ("Data dictionary:\n1. a: INT\n2. b: TEXT", 2),
    ("字段说明：\n- 站点：文本\n1. 求均值。\n2. 输出类型：文本\n3. 比较各组。", 3),
    ("1. table: TEXT\n2. size: INTEGER", 2),
    ("1. Keep a.\n2. Keep b.\n3. Keep c.\n4. Keep d.\n5. Keep e.\n6. Keep f.\n"
     "7. Keep g.\n8. Keep h.\n9. Keep i.\n10. Keep j.\n11. Keep k.\n12. Keep l.", 12),
])
def test_ordinary_lists_quotes_and_ambiguous_rows_stay_intact(prompt, expected):
    assert goals(prompt) == expected


def test_fenced_text_does_not_enable_dictionary_mode_or_consume_following_goals():
    # Preserve the existing rough count inside code, even if it looks like a reference.
    assert goals("```text\nData dictionary:\n1. a: INT\n2. b: TEXT\n```\n1. Review the snippet.") == 3
    assert goals("Data dictionary:\n- a: INT\n- b: TEXT\n~~~sql\nSELECT a FROM t\n~~~\n1. Count rows.\n2. Sum a.") == 2


def test_counting_does_not_remove_export_or_action_requirements():
    goal = "Sum units.\nData dictionary:\n- units: INT\n- label: TEXT"
    plan = AnalysisPlan.draft(goal + "\nCSV output schema: {}", ["analysis"])
    assert plan.csv and plan.goals == 1 and not plan.outputs_only
    assert not AnalysisPlan.draft(goal, ["analysis", "chart"], required_actions=True).outputs_only


@pytest.mark.parametrize("reference", [
    "1. meter.csv\n   - id: str\n   - samples: list[float]",
    "数据说明：\n1. 数据源 1：events.csv\n   - 存储格式：CSV\n   - 表名：events\n"
    "     - 字段：\n       - 活动（字符串）：名称\n       - 类别（集合）：标签",
    "Input data:\n1. File: measurements.csv\n   - Description: hourly readings\n"
    "   - Table: samples\n     - Columns:\n       - voltage: DOUBLE PRECISION\n"
    "       - flags (set[str]): quality flags\n2. sites.csv\n   - name: str\n   - codes: INT[]",
    "1. Dataset 1:\n   - Fields:\n     - tags: ARRAY<VARCHAR>\n     - weight: float64",
    "1. Dataset 1 (CSV):\n   - Table: observations\n     - Column definitions:\n"
    "       - identifier: int\n       - samples: dict[str, float]",
    "数据集：\n1. 文件：观测.csv\n   - 说明：小时读数\n   - 字段：\n     - 记录（列表）\n     - 个数（整型）",
])
def test_nested_sources_between_and_after_requests(reference):
    assert AnalysisPlan.draft("How many samples?\n" + reference, ["analysis"]) is None
    assert goals("How many samples? What was the mean?\n" + reference) == 2
    assert goals(f"1. 求均值。\n{reference}\n2. 标出缺测日期。\n3. 汇总总量。") == 3
    assert goals(f"{reference}\n1. Count records.\n2. Explain the trend.") == 2
    assert goals(f"What is the mean?\n{reference}\n2. Count records.\n3. Explain the trend.") == 3


@pytest.mark.parametrize("prompt, expected", [
    ("1. Sum volumes.\n1. flow.csv\n   - Columns:\n     - volume: int\n   - Explain gaps.", 2),
    ("样本量是多少？\n1. log.csv\n   - 行号: int64\n2. 说明缺失情况。", 2),
    ("1. Find dates.\n1. dates.csv\n   - recorded: bool\n2. Review:\n   - Compare years.", 3),
    ("1. 分析数据。\n1. id.csv\n   - code: str\n2. 输出格式：文本\n3. 标记异常。", 3),
    ("1. a.csv\n   - Summarize the regions.\n   - Compare revenue.\n2. Rank the regions.", 4),
    ("1. a.csv\n2. amount: INT\n3. Compare counts.", 3),
    ("1. a.csv\n   - id: str?\n   - b: int?\n2. Review types.", 4),
    ("1. Explain file.csv:\n   - value: int\n   - time: float\n2. Check units.", 4),
    ("1. Group results:\n   - value: int\n   - time: float\n2. Check units.", 4),
    ("1. a.csv\n   - Format: report the errors\n   - List missing columns.\n2. Plot trends.", 4),
    ("~~~text\n1. a.csv\n   - x: str\n   - y: bool\n~~~\n1. Explain the text.", 4),
    ("1. x.csv\n   - name: str\n   - id: int", 3),
    ("Create these files:\n1. metrics.csv\n   - units: int\n2. names.csv\n   - person: str", 4),
    ("1. Dataset 1: summarize each site\n   - site: str\n   - price: float\n2. Report the total.", 4),
    ("Count rows?\n1. sample.csv\n   - id: str\n   - Compare counts.\n   - Show trends.", 3),
])
def test_nested_sources_preserve_mixed_and_ambiguous_items(prompt, expected):
    assert goals(prompt) == expected


def test_narrative_catalog_needs_typed_fields_and_keeps_actual_requests():
    catalog = (
        "You are given the following tables.\n\nReference tables:\n"
        "1. visits\n   - This table records visits.\n     - Fields:\n"
        "       - day (date): arrival\n       - party (int): size\n"
        "2. returns\n   - Each row represents one return.\n     - Columns:\n"
        "       - tags (list): flags\n       - day (date): return"
    )
    assert AnalysisPlan.draft("How many returned?\n" + catalog, ["analysis"]) is None
    assert goals("How many returned?\n" + catalog + "\n    - List missing dates.\n3. Explain ties.") == 3
    assert goals("1. Sum visitors.\n" + catalog + "\n2. Count groups.") == 2
    assert goals("有多少人？\n以下是数据表说明：\n1. 访客\n  - 字段：\n    - 人数（整数）\n2. 请检查重访。") == 2
    assert goals("Reference datasets:\n1. trips\n   - Compare cohorts.\n   - Report exceptions.") == 3
    assert goals("1. Explain the reference tables:\n2. events\n  - id: int\n3. Compare totals.") == 4
    assert goals("1. Count items.\nReference tables:\n2. Compare\n3. events\n   - id: int\n4. Report.") == 3
