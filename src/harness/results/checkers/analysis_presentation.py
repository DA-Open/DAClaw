"""Shape locked query cells for display without treating labels as measures."""
from __future__ import annotations

import re
from datetime import date
from decimal import Decimal, ROUND_HALF_UP, localcontext

from agent.data_agent.artifacts import ResultTable

from .analysis_evidence import AnalysisEvidenceError, NumberReference, QueryTable, decimal
from .analysis_numbers import _CITATION, _COMMENT, _measure_unit, _unit_key


_ITEM = re.compile(r"(?m)^[ \t]*(\d{1,2})(?:\.(?!\d)|[)、])[ \t]*(?=\S)")
_ANALYTIC_REQUEST = re.compile(r"^(?:请)?(?:计算|比较|对比|统计|分析|报告|列出|给出|"
                               r"(?:calculate|compare|report|measure|estimate|compute|summarize)\b)", re.I)
_LIMITATION = re.compile(r"无法|不足以|缺少|缺失|无数据|不可用|不能确定|\b(?:unavailable|insufficient|cannot|no data)\b", re.I)
_ATTACHMENT = re.compile(
    r"(?:详见|参见|见附|随附|附上|已附)(?:的)?\s*(?P<zh>HTML\s*(?:表格?|简报|报告)|图表)"
    r"|\b(?:see (?:the )?(?:attached )?|(?:the )?(?:attached|accompanying) )(?P<en>HTML (?:table|brief|report)|chart)\b",
    re.I,
)


def citations(text: str) -> list[NumberReference]:
    return [NumberReference.model_validate_json(match["ref"]) for match in _CITATION.finditer(text)]


def check_brief(goal, answer, *, report, chart, embedded, shown):
    """Check structure and cited cells only, never infer that an interpretation is correct."""
    for match in _ATTACHMENT.finditer(_COMMENT.sub("", answer)):
        kind = "report" if (match[1] or match[2]).lower().startswith("html") else "chart"
        if not (report if kind == "report" else chart or embedded):
            raise AnalysisEvidenceError(
                f"[missing_attachment] artifacts.{kind}: submit the referenced {kind} or correct the claim."
            )

    if not report:
        if re.search(r"(?im)^(?:请(?:给出|生成|提供|制作|提交)|(?:please )?(?:provide|generate|create|deliver) (?:an )?)"
                     r"\s*HTML\s*(?:报告|简报|report\b|brief\b)", goal):
            raise AnalysisEvidenceError("[missing_attachment] artifacts.report: submit the requested HTML report.")
        return
    check_numbered_answer(goal, answer, shown=shown or frozenset())


def check_numbered_answer(goal: str, answer: str, *, shown: frozenset[tuple[str, str, int | None]] | None) -> None:
    """At write time no report has been selected. Check its projected cells only on submission."""
    questions = list(_ITEM.finditer(goal))
    if len(questions) < 2 or [int(m[1]) for m in questions] != list(range(1, len(questions) + 1)):
        return
    # Do not confuse numbered instructions, source lists or tables with questions.
    prompts = (goal[m.end():].partition("\n")[0] for m in questions)
    if not all(re.search(r"[?？]", prompt) or _ANALYTIC_REQUEST.match(prompt) for prompt in prompts):
        return
    parts = list(_ITEM.finditer(answer))
    expected = [m[1] for m in questions]
    actual = [m[1] for m in parts]
    if actual != expected:
        missing = next((item for item in expected if item not in actual), None)
        issue = f"Missing item {missing}." if missing else "Check extra, duplicate or reordered items."
        raise AnalysisEvidenceError(
            f"[report_coverage] {issue} Answer every numbered question in order (1. ...), "
            "citing displayed cells or stating a gap."
        )
    for i, part in enumerate(parts):
        body = answer[part.end():parts[i + 1].start() if i + 1 < len(parts) else None]
        refs = citations(body)
        plain = _COMMENT.sub("", body)
        if not refs and (not _LIMITATION.search(plain) or len(re.findall(r"[^\W\d_]", _LIMITATION.sub("", plain))) < 3):
            raise AnalysisEvidenceError(f"[report_coverage] Item {i + 1} needs a cited cell or an explicit limitation.")
        if shown is None:
            continue
        for ref in refs:
            if ((ref.query_ref, ref.column, None) not in shown
                    and (ref.query_ref, ref.column, ref.row) not in shown):
                raise AnalysisEvidenceError(
                    f"[report_coverage] Include the cited measure and period for item {i + 1} in the selected report."
                )


def _calendar(values: list[str]) -> bool:
    if not values or len({len(value) for value in values}) != 1:
        return False
    for value in values:
        if not re.fullmatch(r"\d{4}-\d{2}(-\d{2})?", value):
            return False
        try:
            date.fromisoformat(value + "-01" if len(value) == 7 else value)
        except ValueError:
            return False
    return True


def chart_projection(query: QueryTable, kind: str | None, dimension: str | None, measures: list[str] | None):
    numeric = query.record.series_numeric_columns
    metrics = measures if measures is not None else [
        name for name in numeric if name.lower() != "id" and not name.lower().endswith("_id")]
    if not metrics or len(set(metrics)) != len(metrics) or not set(metrics).issubset(numeric):
        raise AnalysisEvidenceError("Select distinct numeric SQL columns in measures.")
    if dimension is not None and (dimension not in query.columns or dimension in numeric):
        raise AnalysisEvidenceError("Select a text output column as the chart dimension.")
    labels = [name for name in query.columns if name not in numeric and name != "unit"]
    columns = {name: [row[i] for row in query.rows] for i, name in enumerate(query.columns)
               if name in labels or name == "unit"}
    unit = ""
    dual = kind in ("bar_line", "stacked_bar_line")
    if dual or kind == "stacked_bar":
        minimum = 3 if kind == "stacked_bar_line" else 2
        if not measures or len(metrics) < minimum:
            raise AnalysisEvidenceError(f"Specify at least {minimum} ordered measures. The last is the line on dual axes.")
        if dual and "unit" in columns:
            raise AnalysisEvidenceError("Use distinct measure names with units for dual axes, not one global unit.")
    if "unit" in columns:
        units = set(columns["unit"])
        if len(units) != 1 or not (unit := columns["unit"][0].strip()) or "unit" in numeric:
            raise AnalysisEvidenceError("Use a single nonempty text unit per chart, or split the measures.")
    for group in ((metrics[:-1], metrics[-1:]) if dual else (metrics,)):
        if any(f"{metric}_unit" in columns for metric in group):
            selected = {_measure_unit(query, row, metric) for row in range(len(query.rows)) for metric in group}
            if len({_unit_key(value) for value in selected}) > 1:
                raise AnalysisEvidenceError("Use a single unit per chart axis or split the measures.")
            if selected:
                # _measure_unit already falls back to the shared unit. Only
                # a dual-axis chart needs the previous axis's label as well.
                unit = " · ".join(filter(None, (unit, min(selected)))) if dual else min(selected)
    if kind in ("scatter", "hexbin") or (not kind and not labels and len(metrics) == 2):
        if len(metrics) != 2 or (dimension is not None and (kind == "hexbin" or dimension not in labels)):
            raise AnalysisEvidenceError("Use two numeric measures. Only scatter allows a text dimension.")
        axes, kind = ([dimension] if dimension else []), kind or "scatter"
    elif kind == "interval":
        if dimension not in labels or not measures or len(metrics) != 3 or len(query.rows) > 12:
            raise AnalysisEvidenceError("Use up to 12 labels, dimension and measures [estimate, lower, upper].")
        axes = [dimension]
    elif kind == "heatmap":
        if len(labels) != 2 or len(metrics) != 1 or dimension:
            raise AnalysisEvidenceError("Heatmaps need two label columns and exactly one measure.")
        axes = labels
    else:
        if not labels or dimension == "unit":
            raise AnalysisEvidenceError("Include a text category or period identifying each row.")
        varying = [name for name in labels if len(set(columns[name])) > 1]
        axis = dimension or ("period" if "period" in varying else (varying or labels)[0])
        axes = [axis]
        ticks = columns[axis]
        calendar = _calendar(ticks)
        ordered = calendar and ticks == sorted(ticks)
        gap = ordered and len(ticks[0]) == 7 and any(
            _prior_month(current) != previous for previous, current in zip(ticks, ticks[1:]))
        if not kind:
            if ordered and not gap and len(ticks) > 1:
                kind = "line"
            else:
                kind = "bar_horizontal" if len(ticks) > 12 or max(map(len, ticks)) > 18 else "bar"
        if kind in ("line", "area", "bar_line", "stacked_bar_line") and calendar:
            if not ordered:
                raise AnalysisEvidenceError("Order calendar periods chronologically before rendering a trend.")
            if gap:
                raise AnalysisEvidenceError("Use bars or include missing calendar months with null measures.")
        if kind == "pie" and len(metrics) != 1:
            raise AnalysisEvidenceError("A pie needs one additive measure. Select measures or use bars.")
    if axes and kind in ("scatter", "interval"):
        values = [v for v in columns[axes[0]] if v or kind == "interval"]
        if (not values or (kind == "scatter" and len(values) > 8) or len(set(values)) != len(values)
                or any(not v.strip() or v != v.strip() or not v.isprintable() or len(v) > 32
                       or re.search(r"[<>{}]", v) for v in values)):
            raise AnalysisEvidenceError("Use unique short labels. For scatter name up to 8 points, NULL elsewhere.")
    elif axes:
        keys = list(zip(*(columns[name] for name in axes)))
        if len(set(keys)) != len(keys) or any(not value.strip() for key in keys for value in key):
            raise AnalysisEvidenceError("Chart labels must uniquely identify rows. Group, pivot or select a dimension.")
    if "period" in labels and "period" not in axes and kind not in ("scatter", "hexbin"):
        periods = set(columns["period"])
        if len(periods) > 1:
            raise AnalysisEvidenceError("Include the varying period on the axis or pivot periods into labelled series.")
        unit = " · ".join(filter(None, (unit, columns["period"][0])))
    if kind == "pie":
        scope = "占图中所列项目合计的比例" if re.search(r"[\u4e00-\u9fff]", unit) else "Share of displayed total"
        unit = " · ".join(filter(None, (unit, scope)))
    return kind, axes, metrics, unit


def check_points(table: ResultTable, kind: str, measures: list[str]) -> None:
    if kind == "interval":
        for _, estimate, lower, upper in table.rows:
            if None in (estimate, lower, upper) or not lower <= estimate <= upper:
                raise AnalysisEvidenceError("Intervals need complete values with lower <= estimate <= upper.")
    for name in measures:
        values = table.column_values(name)
        if kind in ("stacked_bar", "stacked_bar_line") and (kind == "stacked_bar" or name != measures[-1]):
            if any(v is None or v < 0 for v in values):
                raise AnalysisEvidenceError("Stack nonnegative complete series. Keep missing values distinct from zero.")
        if kind == "heatmap" and None in values:
            raise AnalysisEvidenceError("heatmap measure has missing cells; choose a chart that preserves missing values")
        if kind == "pie" and (any(v is None or v < 0 for v in values) or not any(values)):
            raise AnalysisEvidenceError("Use bars for negative, missing or all-zero values.")
        if kind in ("scatter", "hexbin") and None in values:
            raise AnalysisEvidenceError("Scatter pairs must be complete. Review missing values first.")
        if all(v is None for v in values):
            raise AnalysisEvidenceError("The selected series contains no numeric values.")


def _prior_month(period: str) -> str:
    year, month = map(int, period.split("-"))
    return f"{year - 1:04}-12" if month == 1 else f"{year:04}-{month - 1:02}"


def comparison(table: ResultTable, baseline: str, zh: bool) -> str:
    """Extend a display projection only. Never write computed values back to query evidence."""
    names = table.column_names
    metrics = [col["name"] for col in table.columns if col["type"] == "DOUBLE"]
    if (len(metrics) != 1 or not {"period", "unit"}.issubset(names) or metrics[0] in ("period", "unit")
            or not _calendar(table.column_values("period")) or len(table.rows[0][names.index("period")]) != 7):
        raise AnalysisEvidenceError("Compare monthly rows with period (YYYY-MM), unit and one measure. Project columns.")
    if baseline != "previous" and (len(baseline) != 7 or not _calendar([baseline])
                                   or baseline not in table.column_values("period")):
        raise AnalysisEvidenceError("Choose previous or a baseline month present in the query.")
    units = set(table.column_values("unit"))
    if len(units) != 1 or not (unit := next(iter(units)).strip()):
        raise AnalysisEvidenceError("Use one consistent unit for this comparison.")
    share = unit.casefold() in {"%", "％", "percent", "percentage", "百分比"}
    headings = (["基期", "基期值", "变化（百分点）" if share else "变化量"] if zh else
                ["Base period", "Base value", "Change (pp)" if share else "Change"])
    if not share:
        headings.append("变化率 (%)" if zh else "Change (%)")
    if set(names).intersection(headings):
        raise AnalysisEvidenceError("Rename columns that duplicate comparison headings.")
    p, m = names.index("period"), names.index(metrics[0])
    groups = [i for i, name in enumerate(names) if name not in ("period", "unit", metrics[0])]
    by_key = {}
    for row in table.rows:
        key = tuple(row[i] for i in groups)
        if (key, row[p]) in by_key or any(not label.strip() for label in key):
            raise AnalysisEvidenceError("Use one row per group and calendar month, with nonempty group labels.")
        by_key[key, row[p]] = row[m]
    # A single series has an unambiguous last month. Do not pick a group winner.
    latest = max(table.rows, key=lambda row: row[p]) if not groups else None
    headline = ""
    with localcontext(prec=80, rounding=ROUND_HALF_UP):
        for row in table.rows:
            base = _prior_month(row[p]) if baseline == "previous" else baseline
            previous = by_key.get((tuple(row[i] for i in groups), base))
            change = rate = "—"
            if previous and row[m]:
                current, original = decimal(row[m]), decimal(previous)
                delta = current - original
                change = str(delta)
                if row is latest and base != row[p]:
                    delta_unit = ("个百分点" if zh else "pp") if share else unit
                    if zh:
                        direction = "增加" if delta > 0 else "减少"
                        movement = f"比 {base} {direction} {abs(delta)} {delta_unit}" if delta else f"与 {base} 持平"
                        headline = f"{row[p]} {metrics[0]}为 {row[m]} {unit}，{movement}"
                    else:
                        headline = f"{row[p]} {metrics[0]} {row[m]} {unit} ({delta:+} {delta_unit} vs {base})"
                if original > 0:
                    rate = format(delta * Decimal(100) / original, "z.2f")
            row.extend([base, previous or "—", change])
            if not share:
                row.append(rate)
    table.columns.extend({"name": name, "type": "VARCHAR"} for name in headings)
    return headline
