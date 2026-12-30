"""Deterministic model adapter for the local Web preview's table overview.

Use only with an explicitly scoped local preview worker. The adapter chooses
ordinary Harness tools and reads their receipts. It sends no model requests.
"""

import csv
import json
import re
from dataclasses import dataclass
from io import StringIO

from harness.context.resume import DISPLAY_PREFERENCES_BRIEF, DISPLAY_PREFERENCES_HEADER
from harness.contracts import Actor, NotFound, ToolResult, ToolStatus
from harness.dialogue import ANALYSIS, CHAT_CAPABILITIES, TRANSFORM, message_ids
from harness.dialogue_context import public_requested
from harness.dialogue_presentation import redact_text, secret_field
from harness.personal.data_cards import card_trigger_data
from harness.personal.web_search import safe_markdown_source
from harness.results.checkers.analysis_numbers import _PERIOD, _has_spelled_out_quantity
from harness.results.checkers.analysis_time import allowed_time_intents
from harness.runtime.models import ScriptedModelAdapter, result_step, tool_step
from harness.runtime.models.base import ModelError
from harness.tools.connectors.data import _quoted

FIELD_LIMIT = 12
PERIOD = "current"
_NUMERIC_TYPES = re.compile(r"^(?:U?(?:TINY|SMALL|BIG|HUGE)?INT(?:EGER)?|DECIMAL|NUMERIC|REAL|DOUBLE|FLOAT)(?:$|\W)")
_VALUE = re.compile(r"^-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?$")
_SEARCH_LEAD = re.compile(r"^\s*(?:(?:请|帮我|能否)\s*)*(?:在网上|网上|联网)?(?:搜索|搜一下|查一下|查一查|查找|检索|search for|look up)\s*", re.I)
_PAPER_OR_URL = re.compile(r"https?://|arxiv|论文|文献|\bpapers?\b", re.I)
_TIME_TAIL = re.compile(r"\s*(?:是否有变化|有变化吗|有调整吗|有没有变化)\s*[？?。]*$")
_RELATIVE_DATE = re.compile(r"(?:这周|本周|今天|今日|明天|本月)(?:的)?")
_READ_TAIL = re.compile(r"\s*(?:并?(?:看一下|看|读取)?(?:原文|正文|来源)|read (?:the )?page)\s*[？?。]*$", re.I)


def _literal(value):
    return "'" + value.replace("'", "''") + "'"


def _overview_sql(table, columns, goal):
    visible = [field for field in columns if not secret_field(field["name"])]
    selected_measure, _ = _measure(visible, goal)
    selected = sorted(visible, key=lambda field: (field != selected_measure, not _named(field, goal)))[:FIELD_LIMIT]
    # Compute the width from the bound schema without reading any private values.
    # COUNT normalizes mixed column types and still yields a row for an empty table.
    width = f"(SELECT len([*COLUMNS(*)]) FROM (SELECT count(COLUMNS(*)) FROM {_quoted(table)} WHERE FALSE))"
    aggregates = ["count(*) AS row_count", f"{width} AS field_count"]
    rows = []
    missing_counts = [f"missing_{index}" for index in range(len(selected))]
    missing_total = " + ".join(missing_counts)
    profiled = f"len([{', '.join(missing_counts)}])"
    for index, field in enumerate(selected):
        column = _quoted(field["name"])
        field_type = field["type"]
        blank = f"{column} IS NULL"
        if field_type.startswith(("VARCHAR", "CHAR", "TEXT")):
            blank += f" OR trim({column}) = ''"
        miss = f"missing_{index}"
        aggregates.append(f"count(*) FILTER (WHERE {blank}) AS {miss}")
        stats = []
        name = _column_words(field)
        numeric = _NUMERIC_TYPES.match(field_type) and not _NON_MEASURE.search(name)
        value = f"CASE WHEN isfinite(try_cast({column} AS DOUBLE)) THEN try_cast({column} AS DOUBLE) END"
        for function in ("min", "max", "avg", "sum"):
            if not numeric or (function == "sum" and (_NON_ADDITIVE.search(name)
                               or field != selected_measure and not _SUM.search(name))):
                stats.append(f"CAST(NULL AS DOUBLE) AS {function}_value")
                continue
            alias = f"{function}_{index}"
            aggregates.append(f"{function}({value}) AS {alias}")
            stats.append(f"CASE WHEN isfinite({alias}) THEN round({alias}, 6) END AS {function}_value")
        label = " ".join(field["name"].split()) or "无名称"
        rows.append(
            f"SELECT {index} AS ordinal, '{PERIOD}' AS period, {_literal(label)} AS field, "
            f"{_literal(field_type)} AS field_type, row_count, field_count, "
            f"{profiled} AS profiled_fields, {missing_total} AS missing_total, {miss} AS missing, "
            f"row_count - {miss} AS present, " + ", ".join(stats) + " FROM profile"
        )
    if not rows:
        empty_stats = ", ".join(f"CAST(NULL AS DOUBLE) AS {name}_value" for name in ("min", "max", "avg", "sum"))
        return (f"SELECT 0 AS ordinal, '{PERIOD}' AS period, '无可展示字段' AS field, '' AS field_type, "
                f"count(*) AS row_count, {width} AS field_count, 0 AS profiled_fields, "
                f"0 AS missing_total, 0 AS missing, 0 AS present, {empty_stats} FROM {_quoted(table)}")
    detail = " UNION ALL ".join(rows)
    return f"WITH profile AS (SELECT {', '.join(aggregates)} FROM {_quoted(table)}) {detail}"


def _cite(ref, rows, index, column):
    value = rows[index][column]
    if not _VALUE.fullmatch(value):
        raise ModelError("本机概览未取得可验证的数值。")
    return value + "<!-- da-ref: " + json.dumps(_reference(ref, rows, index, column)) + " -->"


def _reference(ref, rows, index, column, *, label=None):
    return {"label": label or column, "query_ref": ref, "column": column, "row": index,
            "period": rows[index]["period"]}



@dataclass(frozen=True)
class OverviewView:
    english: bool
    detail: str
    presentation: str


@dataclass(frozen=True)
class Comparison:
    sql: str
    title: str
    chart_type: str
    scope: str
    dimension: str
    headings: dict[str, str]


_CATEGORY = re.compile(
    r"\b(?:category|type|segment|region|district|country|city|department|store|shop|branch|channel|product|status|group|brand)\b|"
    r"类别|品类|分类|类型|地区|区域|城市|渠道|产品|门店|部门|分组|状态|品牌", re.I
)
_TIME = re.compile(r"\b(?:date|time|day|month|period|timestamp|year)\b|日期|时间|月份|期间|年月", re.I)
_SUM = re.compile(
    r"\b(?:amount|quantity|qty|units?|seats?|volume|revenue|sales|count|cost|expense|profit|total|balance|weight)\b|"
    r"金额|数量|销量|产量|件数|座位|人次|总额|余额|收入|支出|成本|利润|重量|库存|交易额|销售额|净额|营收|صافي المبيعات", re.I
)
_NON_MEASURE = re.compile(r"\b(?:id|code|index|serial|rank|year|month|day)\b|标识|编号|年份", re.I)
_NON_ADDITIVE = re.compile(r"\b(?:rate|percent|percentage|ratio|price)\b|比率|比例|百分比|单价", re.I)
_MEAN_REQUEST = re.compile(r"平均|均值|متوسط|\b(?:average|mean|avg)\b", re.I)
_SUM_REQUEST = re.compile(r"合计|总(?:数|量|额)|求和|مجموع|إجمالي|\bsum\b", re.I)
_COUNT_REQUEST = re.compile(r"行数|条数|记录数|عدد السجلات|\b(?:count|frequency)\b", re.I)
_CHART_REQUEST = re.compile(r"图表|趋势图|柱状图|折线图|\b(?:chart|graph|plot)\b", re.I)
_TABLE_ONLY = re.compile(r"只(?:要|用|看)(?:表格|表)|不要(?:图表|图)|\b(?:table only|no charts?)\b", re.I)
_TIME_REQUEST = re.compile(r"趋势|时序|逐[日月年]|按[日月年]|[日月年]度|\b(?:trend|timeline|monthly|daily|yearly)\b", re.I)
_CATEGORY_ALIASES = (
    (("门店", "店铺", "分店"), ("store", "shop", "branch")),
    (("地区", "区域"), ("region", "district")),
    (("渠道", "销售渠道"), ("channel", "sales channel")),
)
_EXPLICIT_TIME_GROUP = re.compile(
    r"(?:按|逐|每)(?:日|月|年|天|日期)|日度|月度|年度|"
    r"\b(?:daily|monthly|yearly|by (?:date|day|month|year))\b", re.I,
)
_METRIC_ALIASES = [
    ("净销售额", "净销售金额", "net sales", "صافي المبيعات"),
    ("净收入", "net revenue"),
    ("销售额", "销售金额", "sales amount", "gross sales", "sales"),
    ("营收", "营业收入", "revenue"),
    ("订单金额", "订单额", "order amount"),
    ("订单量", "订单数", "order count"),
    ("库存量", "库存", "stock quantity", "stock level"),
    ("金额", "amount"),
    ("数量", "qty", "quantity", "units", "كمية", "الكمية"),
    ("销量", "销售量", "units sold", "sales quantity"),
    ("利润", "profit"),
    ("成本", "cost"),
    ("单价", "price", "unit price"),
]
_PERIOD_GROUPS = {
    "month": re.compile(r"逐月|每月|按月|月度|\bmonthly\b", re.I),
    "year": re.compile(r"逐年|每年|按年|年度|\byearly\b", re.I),
}


def _label(name, fallback):
    clean = re.sub(r"[^\w -]+", " ", name).strip("_ -")[:60]
    clean = re.sub(r"[_ ]+", " ", clean)
    # Query verifiers require references for quantities in prose, so keep
    # number-bearing labels in the schema table rather than invent citations.
    return clean if clean and not any(c.isdigit() for c in clean) and not _has_spelled_out_quantity(clean) else fallback


def _column_words(field):
    return re.sub(r"[^\w㐀-鿿]+", " ", re.sub(r"(?<!^)(?=[A-Z][a-z])", " ", field["name"])).replace("_", " ").casefold()


def _named(field, question):
    name = _column_words(field)
    raw_name = field["name"].casefold()
    return bool(name and (raw_name in question.casefold() or name in question.casefold()))


def _view(context, goal):
    brief = context.messages[1]
    stored = {}
    if brief.get("name") == DISPLAY_PREFERENCES_BRIEF:
        _, marker, section = brief["content"].rpartition(DISPLAY_PREFERENCES_HEADER)
        if marker:
            stored = dict(re.findall(r"(?m)^- display\.(language|detail|presentation): ([a-z_]+)$", section))
    english = stored.get("language") == "en"
    if re.search(r"用(?:英语|英文)|英文(?:报告|回答)|\bin english\b|\benglish report\b", goal, re.I):
        english = True
    if re.search(r"用中文|中文(?:报告|回答)|\bin chinese\b", goal, re.I):
        english = False
    detail = stored.get("detail", "standard")
    if re.search(r"详细|\bin detail\b|\bdetailed\b", goal, re.I):
        detail = "detailed"
    if re.search(r"简短|简要|精简|\bbriefly\b|\bconcise\b", goal, re.I):
        detail = "brief"
    return OverviewView(english, detail, "table" if _TABLE_ONLY.search(goal) else stored.get("presentation", "chart_and_table"))


def _metric_intents(goal):
    normalized = goal.casefold().replace("_", " ")
    hits = []
    for group in _METRIC_ALIASES:
        for alias in group:
            pattern = re.escape(alias)
            if alias.isascii():
                pattern = r"(?<!\w)" + pattern + r"(?!\w)"
            hits.extend((match.start(), match.end(), alias, group) for match in re.finditer(pattern, normalized))
    selected = []
    for start, end, alias, group in sorted(hits, key=lambda hit: (hit[0] - hit[1], hit[0])):
        if not any(start < prior_end and prior_start < end for prior_start, prior_end, _, _ in selected):
            selected.append((start, end, alias, group))
    return {group: alias for _, _, alias, group in selected}


def _measure(fields, goal):
    candidates = [field for field in fields if _NUMERIC_TYPES.match(field["type"])
                  and not _NON_MEASURE.search(_column_words(field))]
    count_requested = bool(_COUNT_REQUEST.search(goal))
    metrics = _metric_intents(_COUNT_REQUEST.sub("", goal))
    if len(metrics) > 1 or (count_requested and metrics):
        return None, "ambiguous"
    if count_requested:
        return None, "count"

    aliases, intended = next(iter(metrics.items()), ((), ""))
    if intended:
        unit = r"(?:\s*)?(?:元|人民币|美元|usd|rmb|cny|个|件)$"
        # Shorter aliases inside a specific metric cannot substitute for it. For
        # example 销售额 cannot stand in for requested 净销售额.
        matching = [field for field in candidates
                    if re.sub(unit, "", _column_words(field)).strip() in aliases
                    or (_named(field, goal) and intended in _column_words(field))]
        if not matching:
            return None, "unavailable"
        candidates = matching
    if not candidates:
        return None, "unavailable" if _SUM_REQUEST.search(goal) or _MEAN_REQUEST.search(goal) else "count"

    named = sorted((field for field in candidates if _named(field, goal)),
                   key=lambda field: len(_column_words(field)), reverse=True)
    if _MEAN_REQUEST.search(goal):
        choice = named[0] if named else candidates[0] if intended or len(candidates) == 1 else None
        return (choice, "avg") if choice else (None, "unavailable")

    def additive(field):
        words = _column_words(field)
        return not _NON_ADDITIVE.search(words) and (
            bool(intended) or _SUM.search(words) or (_SUM_REQUEST.search(goal) and field in named))

    exact = next((field for field in named if additive(field)), None)
    best = exact or next((field for field in candidates if additive(field)), None)
    if intended and not best:
        return None, "unavailable"
    return (best, "sum") if best else (None, "count")


def _date_expression(field):
    column = _quoted(field["name"])
    if field["type"].startswith(("DATE", "TIMESTAMP")):
        return f"CAST({column} AS DATE)"
    if field["type"].startswith(("VARCHAR", "TEXT", "CHAR")) and _TIME.search(_column_words(field)):
        return f"CAST(try_strptime(trim({column}), ['%Y-%m-%d', '%Y/%m/%d', '%Y-%m', '%Y/%m']) AS DATE)"
    return None


def _category_intent(goal):
    words = goal.casefold().replace("_", " ")
    for chinese, english in _CATEGORY_ALIASES:
        zh = "|".join(map(re.escape, chinese))
        en = "|".join(map(re.escape, english))
        if (re.search(rf"(?:按\s*(?:(?:照|各个|各|每家)\s*)?|各个?|每家|不同|分)\s*(?:{zh})|(?:{zh})(?:之间|维度|分组)", words)
                or re.search(rf"\b(?:by|per|each|across)\s+(?:the\s+|each\s+)?(?:{en})(?:\s+names?|s|es)?\b", words)):
            return chinese, english
    return None


def _category_matches(field, aliases):
    name = _column_words(field).strip()
    chinese, english = aliases
    return any(name in {label, label + "名称"} for label in chinese) or any(
        name in {label, label + " name"} for label in english)


def _comparison(table, columns, goal, view):
    fields = [field for field in columns if not secret_field(field["name"])]
    time_fields = [(field, expression) for field in fields if (expression := _date_expression(field))]
    aliases = _category_intent(goal)
    categories = [field for field in fields if field["type"].startswith(("VARCHAR", "CHAR", "TEXT"))
                  and not _date_expression(field)
                  and (_category_matches(field, aliases) if aliases
                       else _CATEGORY.search(_column_words(field)) or _named(field, goal))]
    time_fields.sort(key=lambda pair: not _named(pair[0], goal))
    categories.sort(key=lambda field: not _named(field, goal))
    time_requested = bool(_EXPLICIT_TIME_GROUP.search(goal))
    category_requested = bool(aliases or (categories and _named(categories[0], goal)))
    if time_requested and not time_fields:
        return None
    if not time_requested:
        if category_requested and not categories:
            return None
        if not category_requested and _TIME_REQUEST.search(goal) and not time_fields:
            return None
    time = bool(time_fields and (time_requested or not category_requested))
    if time:
        dimension, expression = time_fields[0]
        group = next((period for period, match in _PERIOD_GROUPS.items() if match.search(goal)), None)
        if group:
            expression = f"CAST(date_trunc('{group}', {expression}) AS DATE)"
        key, chart_type = "period", "line"
        order = "period DESC"
        scope = (
            "Most recent comparable periods; rows without a valid date are omitted."
            if view.english else "显示最近可比较的时间段，缺失或无效日期的记录未纳入分组。"
        )
    elif categories:
        dimension, = categories[:1]
        expression = f"nullif(trim({_quoted(dimension['name'])}), '')"
        key, chart_type = "category", "bar"
        order = "total_value DESC, category"
        scope = (
            "Leading comparable categories; incomplete rows are omitted."
            if view.english else "显示靠前的可比较分组，缺失分组或指标值的记录未纳入。"
        )
    else:
        return None

    measure, aggregate = _measure(fields, goal)
    if measure is None:
        if aggregate in {"unavailable", "ambiguous"} or ((_SUM_REQUEST.search(goal) or _MEAN_REQUEST.search(goal))
                                           and not _COUNT_REQUEST.search(goal)):
            return None
        value_expr = "1"
        metric = "Records" if view.english else "记录数"
    else:
        source = f"try_cast({_quoted(measure['name'])} AS DOUBLE)"
        value_expr = f"CASE WHEN isfinite({source}) THEN {source} END"
        measure_name = _label(measure["name"], "numeric measure" if view.english else "数值指标")
        suffix = (" average" if aggregate == "avg" else " total") if view.english else ("均值" if aggregate == "avg" else "合计")
        metric = measure_name + suffix
    dimension_name = _label(dimension["name"], "time" if time and view.english else
                            "group" if view.english else "时间" if time else "分组")
    title = f"{metric} by {dimension_name}" if view.english else f"按{dimension_name}比较{metric}"
    calculation = "count(*)" if aggregate == "count" else f"round({aggregate}(value), 6)"
    # Rows contribute only where both the generated grouping field and measure
    # parse. Do not present a result as representative if most rows are excluded.
    sql = (f"WITH grouped_inputs AS (SELECT {expression} AS {key}, {value_expr} AS value FROM {_quoted(table)}), "
           f"candidate AS (SELECT {key}, {calculation} AS total_value FROM grouped_inputs "
           f"WHERE {key} IS NOT NULL AND value IS NOT NULL GROUP BY {key}), "
           f"bounded AS (SELECT * FROM candidate WHERE total_value IS NOT NULL AND isfinite(total_value) "
           f"AND (SELECT count(*) FILTER (WHERE {key} IS NOT NULL AND value IS NOT NULL) * 2 "
           f">= count(*) FROM grouped_inputs) ORDER BY {order} LIMIT {FIELD_LIMIT}) "
           + ("SELECT * FROM bounded ORDER BY period" if time else
              "SELECT category, total_value, 'current' AS period FROM bounded ORDER BY total_value DESC, category"))
    raw_group = " ".join(dimension["name"].split())[:80]
    group_heading = raw_group if raw_group and redact_text(raw_group) == raw_group else dimension_name
    value_heading = metric
    if measure is not None:
        raw_metric = " ".join(measure["name"].split())[:80]
        if raw_metric and redact_text(raw_metric) == raw_metric:
            value_heading = raw_metric + suffix
    return Comparison(sql, title, chart_type, scope, key, {key: group_heading, "total_value": value_heading})


def _answer(ref, rows, columns, goal, view):
    def first(column):
        return _cite(ref, rows, 0, column)

    if view.english:
        answer = [f"The table contains {first('row_count')} rows and {first('field_count')} fields."]
        if view.detail != "brief" and rows[0]["profiled_fields"] != "0":
            answer.append(f"Among {first('profiled_fields')} checked fields, {first('missing_total')} cells were missing.")
    else:
        answer = [f"读到 {first('row_count')} 行、{first('field_count')} 个字段。"]
        if view.detail != "brief" and rows[0]["profiled_fields"] != "0":
            answer.append(f"已检查 {first('profiled_fields')} 个字段，合计 {first('missing_total')} 个缺失单元格。")

    measure, aggregate = _measure([field for field in columns if not secret_field(field["name"])], goal)
    if aggregate == "ambiguous":
        answer.append("Specify one measure to compare in this local overview."
                      if view.english else "本机概览一次比较一个指标。请指定这次要比较的数值列。")
    elif aggregate == "unavailable":
        answer.append("No matching measure was verified. Specify a column in this table to compare."
                      if view.english else "当前表中没有核对到所问指标。请指定表中对应的数值列，再做比较。")
    if measure is not None:
        label = " ".join(measure["name"].split()) or "无名称"
        index = next((i for i, row in enumerate(rows) if row["field"] == label
                      and _VALUE.fullmatch(row["avg_value"])), None)
        if index is not None:
            row = rows[index]
            fallback = "the selected measure" if view.english else "首个可汇总的数值字段"
            name = _label(label, fallback)
            if name != fallback:
                name = f"`{name}`" if view.english else f"字段「{name}」"
            average = _cite(ref, rows, index, "avg_value")
            if aggregate == "sum" and _VALUE.fullmatch(row["sum_value"]):
                total = _cite(ref, rows, index, "sum_value")
                answer.append(f"{name} totals {total}, with a mean of {average}." if view.english else
                              f"{name}合计 {total}，均值 {average}。")
            else:
                answer.append(f"The mean of {name} is {average}." if view.english else f"{name}均值 {average}。")
            if view.detail == "detailed":
                low, high = (_cite(ref, rows, index, col) for col in ("min_value", "max_value"))
                answer.append(f"Observed values range from {low} to {high}." if view.english else
                              f"观察到的范围是 {low} 到 {high}。")
    return "\n".join(answer)


def _group_summary(comparison, ref, rows, *, report=False):
    lines = []
    refs = []
    for index, row in enumerate(rows):
        label = row[comparison.dimension]
        if comparison.dimension == "period":
            if not _PERIOD.fullmatch(label):
                continue
        elif (_PERIOD.search(label) or _label(label, "") != label or redact_text(label) != label):
            continue
        if report:
            placeholder = f"group_{index}"
            refs.append(_reference(ref, rows, index, "total_value", label=placeholder))
            number = "{{" + placeholder + "}}"
        else:
            number = _cite(ref, rows, index, "total_value")
        lines.append(f"- {label} · {number}")
        if len(lines) == 3:
            break
    return ("\n".join(lines), refs)


def _action_position(action):
    match = re.fullmatch(r"step-(\d+)\.(\d+)(?:@.+)?", action.logical_key)
    return (int(match[1]), int(match[2])) if match else (0, 0)


_ROW_COUNT_QUESTION = re.compile(
    r"^(?:请)?(?:上轮|上一轮|上次|上一份(?:报告|分析)|原(?:报告|分析))\s*"
    r"(?:实际|一共|总共|共)?(?:读取|使用|分析|处理|用了|有)?了?\s*(?:多少|几)"
    r"(?:条(?:记录|数据)?|行(?:记录|数据)?)[?？。!！\s]*$|"
    r"^how many (?:rows|records) (?:did|were in) (?:the )?(?:last|previous) (?:report|analysis)(?: use)?[? ]*$", re.I,
)
_RECORDED_ROWS = re.compile(r"^(?:读到\s+(\d+)\s+行、|The table contains (\d+) rows and )")


async def _historical_report(dialogue, task):
    if dialogue is None or not task.request_key.startswith("dialogue:"):
        return None
    actor = Actor(scope_id=task.scope_id, actor_id=task.actor_id)
    entry = await dialogue.store.run_entry(task.id)
    if not entry or not entry["body"].get("auto_report"):
        return None
    unavailable = "原报告目前不可读取。请打开仍有权限的分析记录后再问。"
    try:
        await dialogue.task_guard(task)
        conversation = await dialogue.store.get("conversations", entry["conversation_id"], actor)
        mid = entry["body"].get("reply_to")
        parent = await dialogue.parent(actor, conversation, mid)
        if not parent or parent["kind"] != "turn" or mid != message_ids(parent)[1]:
            return result_step(unavailable)
        prior = await dialogue.tasks.get(actor.scope_id, parent["task_id"])
        if prior.capability_ref != ANALYSIS:
            return result_step(unavailable)
        await dialogue.check_task(actor, prior)
        answer, _ = await dialogue.display_answer(actor, conversation, mid, prior)
        await dialogue.check_task(actor, prior)
    except NotFound:
        return result_step(unavailable)
    if not answer:
        return result_step(unavailable)
    if _ROW_COUNT_QUESTION.fullmatch(task.goal.strip()):
        rows = _RECORDED_ROWS.match(answer)
        if rows:
            count = rows[1] or rows[2]
            return result_step(f"The previous report recorded {count} rows." if task.goal.strip().isascii()
                               else f"上轮报告记录了 {count} 行数据。")
    excerpt = answer[:1600]
    return result_step("原报告摘录：\n\n" + excerpt + ("…" if len(answer) > len(excerpt) else ""))


async def _public_lookup(system, task, context):
    if not any(spec.name == "public.search_web" for spec in context.tool_specs):
        return None
    entry = await system.dialogue.store.run_entry(task.id)
    if not entry:
        return None
    skills = entry["body"].get("skills", ())
    if not public_requested(task.goal, skills) or ("web_search" not in skills and _PAPER_OR_URL.search(task.goal)):
        return None
    relative = _RELATIVE_DATE.search(task.goal)
    topic = _SEARCH_LEAD.sub("", task.goal)
    if relative:
        topic = _TIME_TAIL.sub("", _RELATIVE_DATE.sub(" ", topic))
    topic = _READ_TAIL.sub("", topic)
    topic = re.sub(r"(博物馆|图书馆|美术馆)(?=[东南西北][馆区])", r"\1 ", topic)
    topic = topic.strip(" 。！？!?，,：:")
    if not topic:
        return result_step("请输入要搜索的公开主题。")
    if len(topic) > 160:
        return result_step("请缩短搜索主题，保留最相关的公开关键词。")
    actor = Actor(scope_id=task.scope_id, actor_id=task.actor_id)
    found, pages = None, []
    for action in sorted(await system.repos.actions.list_for_task(task.id), key=_action_position):
        if action.attempt_id == task.current_attempt_id and action.result_ref and action.tool in {
                "public.search_web", "public.read_page"}:
            doc = await system.delivery.artifacts.read(action.result_ref, actor)
            receipt = ToolResult.model_validate_json(doc.content)
            if action.tool == "public.search_web":
                found = receipt
            else:
                pages.append(receipt)
    if not found:
        return tool_step(("public.search_web", {"query": topic}))
    if found.status != ToolStatus.SUCCEEDED:
        return result_step("网页搜索暂时未能完成。请检查公开主题是否含敏感信息，或稍后重试。")
    payload = found.data or {}
    hits = payload.get("results", [])
    if not hits:
        return result_step("本次网页搜索没有找到可用的结果。可以换一个更具体的主题词。")
    wants_page = relative or re.search(r"原文|正文|详情|细节|详细|read (?:the )?page", task.goal, re.IGNORECASE)
    read = next((item for item in pages if item.status == ToolStatus.SUCCEEDED), None)
    if read is None and len(pages) < min(2, len(hits)) and (wants_page or not hits[0]["snippet"]) and any(
            spec.name == "public.read_page" for spec in context.tool_specs):
        return tool_step(("public.read_page", {"url": hits[len(pages)]["url"]}))
    if read is not None:
        page = json.loads(read.summary)
        opening = f"已读取 {safe_markdown_source(page)}。以下摘录可在原页核对。\n\n" + redact_text(page["text"][:500])
    elif pages:
        opening = "尝试的原网页暂时无法读取。下面列出检索摘要。"
    else:
        opening = "下面是本轮搜索返回的公开摘要。"
    if relative:
        opening += "\n\n这些材料还不足以确认本时段是否有变化。"
    sources = "\n\n".join(f"- {safe_markdown_source(hit)}\n\n  {hit['snippet']}" for hit in hits)
    return result_step(opening + "\n\n" + sources)


class LocalTableOverview(ScriptedModelAdapter):
    """Compute bounded, current-file statistics using the local Harness worker."""

    max_table_inputs = 1

    def __init__(self, scope_id):
        super().__init__(model="local-table-overview")
        self.scope_id = scope_id
        self.system = None

    def bind(self, system):
        self.system = system

    async def next_step(self, context, *, max_output_tokens=None):
        task = await self.system.repos.tasks.get(self.scope_id, context.task_id)
        if task.capability_ref in CHAT_CAPABILITIES:
            historical = await _historical_report(self.system.dialogue, task)
            if historical is not None:
                return historical
            lookup = await _public_lookup(self.system, task, context)
            if lookup is not None:
                return lookup
        if task.capability_ref not in {TRANSFORM, ANALYSIS, "data_card@1"}:
            raise ModelError("当前本机预览仅提供表格整理与概览。文本对话可在设置中配置个人模型。")
        paths = [ref.removeprefix("file:") for ref in task.input_refs if ref.startswith("file:")]
        if task.capability_ref != "data_card@1" and len(paths) != 1:
            raise ModelError("当前本机预览每次处理一张表，请选择一份文件。")
        if task.capability_ref == ANALYSIS and "recompute" not in allowed_time_intents(task.goal):
            raise ModelError("本机概览只读当前表。历史对比需要配置具备该能力的部署模型。")

        actor = Actor(scope_id=task.scope_id, actor_id=task.actor_id)
        artifacts = self.system.delivery.artifacts
        receipts = {}
        for action in sorted(await self.system.repos.actions.list_for_task(task.id), key=_action_position):
            if action.attempt_id == task.current_attempt_id and action.result_ref:
                doc = await artifacts.read(action.result_ref, actor)
                result = ToolResult.model_validate_json(doc.content)
                receipts.setdefault(action.tool, []).append(result)

        def get(tool, index=0, *, required=True):
            results = receipts.get(tool, [])
            if index >= len(results):
                return None
            output = results[index]
            if output.status == ToolStatus.SUCCEEDED:
                return output
            if required:
                raise ModelError("本机表格处理失败。" + output.summary[:180])
            return None

        if task.capability_ref == "data_card@1":
            written = get("artifacts.write")
            if written:
                return result_step("已核验数据概览。", {"data_card": written.artifact_refs[0]})
            profile = get("data.profile")
            if profile is None:
                return tool_step(("data.profile", {"path": task.subject_ref}))
            event = await self.system.repos.subscriptions.event(task.scope_id, task.trigger_ref)
            card = {"schema_version": "1", "subject_ref": task.subject_ref, "data_version": card_trigger_data(event).data_version,
                    "meaning_source": "computed", "profile_action_id": profile.data["action_id"],
                    "profile": profile.data["profile"], "inferences": []}
            return tool_step(("artifacts.write", {"name": "data_card", "media_type": "application/json",
                                                  "content": json.dumps(card, ensure_ascii=False)}))

        if task.capability_ref == TRANSFORM:
            done = get("de.run_pipeline")
            if done:
                return result_step("已按原字段整理并登记表版本。", {"transform_manifest": done.artifact_refs[0]})
            return tool_step(("de.run_pipeline", {
                "sources": {"input_table": paths[0]},
                "models": [{"name": "prepared_table", "layer": "fct", "sql": "SELECT * FROM source('input_table')"}],
                "output_model": "prepared_table",
            }))

        connected = get("data.connect")
        if connected is None:
            return tool_step(("data.connect", {"path": paths[0], "name": "overview_input"}))
        overview = get("data.query")
        sql = _overview_sql(connected.data["table"], connected.data["columns"], task.goal)
        if overview is None:
            return tool_step(("data.query", {"sql": sql + " ORDER BY ordinal", "limit": FIELD_LIMIT}))


        allowed = {spec.name for spec in context.tool_specs}
        view = _view(context, task.goal)
        comparison = _comparison(connected.data["table"], connected.data["columns"], task.goal, view)
        comparison_query = None
        comparison_rows = []
        chart = None
        if comparison:
            if len(receipts["data.query"]) == 1:
                return tool_step(("data.query", {"sql": comparison.sql, "limit": FIELD_LIMIT}))
            comparison_query = get("data.query", 1, required=False)
            if comparison_query and comparison_query.data.get("row_count", 0) < 2:
                comparison_query = None
            if comparison_query:
                values = (await artifacts.read(comparison_query.artifact_refs[1], actor)).content
                comparison_rows = list(csv.DictReader(StringIO(values.decode("utf-8"), newline="")))
            wants_chart = bool(_CHART_REQUEST.search(task.goal))
            show_chart = not _TABLE_ONLY.search(task.goal) and (view.presentation != "table" or wants_chart)
            if comparison_query and show_chart and "charts.render" in allowed:
                distinct = len({row["total_value"] for row in comparison_rows})
                if "charts.render" not in receipts and (distinct > 1 or wants_chart):
                    return tool_step(("charts.render", {"query_ref": comparison_query.data["query_ref"],
                        "title": comparison.title, "subtitle": comparison.scope, "chart_type": comparison.chart_type,
                        "dimension": comparison.dimension, "collapse_sql": True}))
                chart = get("charts.render", required=False)

        ref = overview.data["query_ref"]
        title = "Current table overview" if view.english else "当前表格概览"
        lead = ("A descriptive overview of the processed table." if view.english else "根据这次整理后的表，查看字段概况和可核对的分组结果。")
        report = None
        if "reports.render" in allowed:
            if "reports.render" not in receipts:
                sections = []
                if comparison_query:
                    groups, references = _group_summary(comparison, comparison_query.data["query_ref"], comparison_rows,
                                                        report=True)
                    if groups:
                        key_findings = "Key findings" if view.english else "主要结论"
                        sections.append({"type": "narrative", "text": f"## {key_findings}\n{groups}",
                                         "number_refs": references})
                if not sections:
                    sections.append({"type": "narrative", "text": lead})
                if chart:
                    sections.append({"type": "chart", "chart_ref": chart.artifact_refs[0]})
                if comparison_query:
                    if not chart:
                        sections.append({"type": "narrative", "text": f"## {comparison.title}\n{comparison.scope}"})
                    sections.append({"type": "table", "query_ref": comparison_query.data["query_ref"],
                                     "columns": [comparison.dimension, "total_value"], "headings": comparison.headings})
                elif _CHART_REQUEST.search(task.goal) or _TIME_REQUEST.search(task.goal):
                    sections.append({"type": "narrative", "text": (
                        "The current input has no reliably comparable groups or dates."
                        if view.english else "当前输入没有可靠、可比较的分组或日期，简报保留统计表。")})
                sections.append({"type": "narrative", "text": (
                    "## Field statistics" if view.english else "## 字段统计")})
                sections.append({"type": "table", "query_ref": ref,
                                 "columns": ["field", "field_type", "missing", "present",
                                             "min_value", "max_value", "avg_value", "sum_value"]})
                return tool_step(("reports.render", {"title": title, "sections": sections,
                    "layout": "overview", "language": "en" if view.english else "zh"}))
            report = get("reports.render", required=False)

        written = get("artifacts.write")
        if written:
            published = {"analysis": written.artifact_refs[0]}
            if chart:
                published["chart"] = chart.artifact_refs[0]
            if report:
                published["report"] = report.artifact_refs[0]
            refs = [ref, comparison_query.data["query_ref"]] if comparison_query else [ref]
            step = result_step(title, published, refs)
            return step.model_copy(update={"candidate": step.candidate.model_copy(update={"time_intent": "recompute"})})
        data = (await artifacts.read(overview.artifact_refs[1], actor)).content
        rows = list(csv.DictReader(StringIO(data.decode("utf-8"), newline="")))
        scope = (
            "These are descriptive statistics for the current table. Custom calculations and historical comparisons need a deployment model."
            if view.english else "这是当前表的固定本机统计。自定义指标、业务推断与历史对比需要可用的部署模型。"
        )
        if comparison_query and report:
            scope += (" The brief includes the comparable grouping." if view.english else "随附简报可查看分组统计。")
        if not comparison_query and (_CHART_REQUEST.search(task.goal) or _TIME_REQUEST.search(task.goal)
                                     or _category_intent(task.goal)):
            scope += (" There are no reliable comparable groups or periods to chart." if view.english
                      else "没有足够可靠、可比较的分组或日期，保留统计表。")

        answer = _answer(ref, rows, connected.data["columns"], task.goal, view)
        if comparison_query:
            groups, _ = _group_summary(comparison, comparison_query.data["query_ref"], comparison_rows)
            if groups:
                answer += "\n" + comparison.title + "\n" + groups
        content = f"## Question\n{title}\n\n## Answer\n{answer}\n{scope}\n\n## Evidence\n- {ref}"
        return tool_step(("artifacts.write", {"name": "analysis", "media_type": "text/markdown", "content": content}))
