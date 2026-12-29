"""Evidence roles for quantities. Never infer a source by matching a displayed value."""
from __future__ import annotations

import re

from .analysis_evidence import AnalysisEvidenceError, NumberReference, QueryTable


_TASK = re.compile(r'^[ \t]*(?:Task condition|题设条件)[ \t]*[:：][ \t]*', re.I)
_QUOTE = re.compile(r'(?:"([^"\r\n]+)"|“([^“”\r\n]+)”)')
_PROPOSAL = re.compile(r"^[ \t]*(?:Proposal \(unvalidated\)|建议阈值（未验证）)[ \t]*[:：][ \t]*", re.I)
_BASIS = re.compile(r"\s+based on\s+|\s*依据\s*", re.I)
_THRESHOLD = re.compile(r"\s*([^\W\d][\w]*)\s*(?:>=?|<=?|[≥≤=])\s*")
_PROPOSAL_ERROR = ("[invalid_reference] [proposal_basis] Use the same column and unit for threshold and cited basis. "
                   "End the proposal after the unit, without trailing text.")


def is_task_condition(line: str, goal: str) -> bool:
    """Require a literal, bounded quotation of the task including its numeric context."""
    marker = _TASK.match(line)
    if not marker:
        return False
    quote = _QUOTE.fullmatch(line[marker.end():].strip())
    phrase = (quote[1] or quote[2]).strip() if quote else ""
    source = goal.partition("\n\nDara delivery instructions:")[0]
    quantity = re.fullmatch(r"[+\-−]?\d+(?:\.\d+)?\s*(\D+)", phrase)
    if (not re.search(r"\d", phrase) or "<!--" in phrase
            or (quantity and (_unit(quantity[1], exact=True)
                              or re.fullmatch(r"weeks?|years?|quarters?|周|年|季度", quantity[1], re.I)))
            or not re.search(r"[a-zA-Z]{2}|[\u3400-\u9fff]", phrase)
            or not re.search(r"(?<![a-zA-Z0-9_.+−-])" + re.escape(phrase) + r"(?![a-zA-Z0-9_%％]|\.\d)", source)):
        raise AnalysisEvidenceError(
            "[invalid_reference] [task_condition] Quote an exact task condition with context on its own line. "
            "Cite observed results separately."
        )
    return True


def restore_task_quote(line: str, goal: str) -> str:
    """Render a standalone quotation from the original request. Never synthesize a quantity."""
    marker = _TASK.match(line)
    if not marker or not (quote := _QUOTE.fullmatch(line[marker.end():].strip())):
        return line
    phrase = (quote[1] or quote[2]).strip()
    source = goal.partition("\n\nDara delivery instructions:")[0]
    if not phrase or any(token in phrase for token in ("<!--", "{{", "}}")):
        return line
    if not re.search(r"\d", phrase):
        # A qualitative quote is ordinary prose and still receives the normal checks.
        if phrase in source:
            return ("Task excerpt: " if marker[0].lstrip()[0].isascii() else "题设原文：") + quote[0]
        return line
    if phrase in source:
        return line
    # Restore only missing code delimiters on whole identifiers. The original
    # spelling, all operators, digits and units must survive literal validation.
    names = set(re.findall(r"(?<!`)`([A-Za-z_]\w*)`(?!`)", source))
    marked = re.sub(r"(?<![\w`])[A-Za-z_]\w*(?![\w`])",
                    lambda m: "`" + m[0] + "`" if m[0] in names else m[0], phrase)
    for text in dict.fromkeys((marked, phrase.removeprefix("the "), marked.removeprefix("the "))):
        if text == phrase or text not in source:
            continue
        candidate = marker[0] + quote[0][0] + text + quote[0][-1]
        try:
            if is_task_condition(candidate, goal):
                return candidate
        except AnalysisEvidenceError:
            continue
    return line


def proposal_span(line: str, citation: re.Pattern, number: re.Pattern) -> tuple[int, int] | None:
    """Only the proposed threshold is exempt. Its one numeric baseline still passes normal verification."""
    marker = _PROPOSAL.match(line)
    if not marker:
        return None
    split = _BASIS.search(line, marker.end())
    if split:
        field = _THRESHOLD.match(line, marker.end())
        threshold = number.match(line, field.end()) if field else None
        basis = citation.match(line, split.end())
        if threshold and basis and threshold.end() <= split.start():
            try:
                ref = NumberReference.model_validate_json(basis["ref"])
            except ValueError:
                raise AnalysisEvidenceError(_PROPOSAL_ERROR) from None
            proposed = line[threshold.end():split.start()].strip()
            observed = ((basis["unit"] or "") + line[basis.end():]).strip()
            if field[1] != ref.column:
                raise AnalysisEvidenceError(
                    "[invalid_reference] [proposal_basis] Column mismatch. Use the same column as the cited cell. "
                    "A group mean cannot stand for an individual measure."
                )
            if (proposed == observed and re.fullmatch(r"points?", proposed, re.I)
                    and _score_column(ref.column)):
                return marker.end(), split.end()
            if (proposed == observed and (not proposed or _unit(proposed, exact=True))
                    and _unit(ref.column) == _unit(proposed, exact=True)):
                return marker.end(), split.end()
    raise AnalysisEvidenceError(_PROPOSAL_ERROR)


COUNT_NOUN = r"instances?|occurrences?|events?|cases?|records?|items?"
_UNITS = {
    "point": r"percentage points?|pct points?|pp|个百分点",
    "percent": r"[%％]|pct|percent(?:age)?|百分比",
    "ratio": r"ratio|fraction|proportion",
    "day": r"days?|天|日数",
    "month": r"months?|个月|月数",
    "hour": r"hours?|hrs?|h|小时",
    "minute": r"minutes?|min|分钟",
    "usd": r"usd|dollars?|美元|\$",
    "eur": r"eur|€",
    "cny100m": r"亿元",
    "cny10k": r"万元",
    "cny": r"cny|rmb|元|人民币|¥|￥",
    "kg": r"kg|千克|公斤",
    "mg": r"mg|毫克",
    "g": r"g|克",
    "count": rf"cnt|count(?:ed|s)?|quantity|qty|units?|people|persons?|rows?|{COUNT_NOUN}|n|数量|人数|件|台|个|人|次",
    "amount": (r"revenue|expenses?|cost|income|balance|金额|收入|支出|费用|"
               r"^(?:(?:avg|mean|average|monthly) )?(?:(?:net|operating|free) )?cash[ -]?flow$|"
               r"^(?:月均|平均)?净?现金流(?:量)?$"),
}
_UNIT_PATTERNS = [(name, re.compile(r"(?<![a-z])(?:" + pattern + r")(?![a-z])", re.I))
                  for name, pattern in _UNITS.items()]
_THRESHOLD_RESULT = re.compile(
    r"(?:^|_)(?:gt|ge|gte|lt|le|lte|eq|above|below|over|under)_?\d+(?:\.\d+)?"
    r"_?(?:pp|pct|percent|days?|hours?)_(?P<unit>[a-z]+)$", re.I,
)


def _unit(token: str, *, exact: bool = False) -> str | None:
    # In a thresholded metric the cutoff and the reported value can use
    # different units, e.g. the percentage of changes exceeding 5 points.
    if not exact and (result := _THRESHOLD_RESULT.search(token)):
        if unit := _unit(result["unit"], exact=True):
            return unit
    # In "event_rate" or "case_cost", the noun describes the population, not the unit.
    if not exact:
        token = re.sub(rf"(?<![a-z])(?:{COUNT_NOUN})(?=[_ -][a-z])", "", token, flags=re.I)
    return next((name for name, regex in _UNIT_PATTERNS
                 if (regex.fullmatch(token) if exact else regex.search(token.replace("_", " ")))), None)


def _score_column(name: str) -> bool:
    return not _unit(name) and bool(re.search(r"(?:^|[_ -])(?:ratings?|scores?|points?)$", name, re.I))


def _score_source(expr: dict) -> bool:
    """Check the scale behind a projection. Aliasing a count or rate is not a conversion."""
    while expr:
        if expr.get("class") == "COLUMN_REF":
            return _score_column((expr.get("column_names") or [""])[-1])
        if expr.get("class") == "CAST":
            expr = expr["child"]
        elif expr.get("function_name") in {"round", "avg", "mean", "min", "max", "median"}:
            expr = (expr.get("children") or [{}])[0]
        else:
            return False
    return False


_TIME_NOUN = r"(?:minutes?|hours?|days?|weeks?|months?|quarters?|years?)"
_TIME_SHARE = re.compile(rf"\b(?:share|percent|percentage|proportion)\s+of\s+({_TIME_NOUN})\b", re.I)
_TIME_OFFSET = re.compile(
    rf"\b(?:\d+|one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|several|few)\s+{_TIME_NOUN}"
    r"(?=\s+(?:earlier|later|before|after|ago|out)\b)", re.I,
)


def _measure_label(text: str, suffix: str, column: str, written: str | None, expression: dict) -> str:
    """Distinguish a time qualifier or population from an explicit metric label."""
    text = _TIME_OFFSET.sub("", text)
    if written in {"share", "percent"}:
        text = re.sub(rf"%\s+of\s+{_TIME_NOUN}\b", " ", _TIME_SHARE.sub(" ", text), flags=re.I)
    # "Agents who ... average <n> hours delay" names both the population
    # and a statistic. Require a matching label and a computed average.
    if (re.search(r"\baverage$", text, re.I) and re.match(r"^(?:avg|mean)_\w+$", column, re.I)
            and re.match(rf"\s*(?:{_TIME_NOUN}\s+)?{re.escape(column.split('_', 1)[1])}\b", suffix, re.I)
            and _functions(expression) & {"avg", "mean", "favg"}):
        text = re.sub(r"\b[a-z]+s(?=\s+(?:who|that|which)\b)", "", text, flags=re.I)
    if written in {"hour", "day", "month", "minute"} and written == _unit(column.partition("_")[0], exact=True):
        text = re.sub(rf"(?<=\d)\s+{_TIME_NOUN}(?=\s+(?:above|below|over|under)\b.*\band$)", " ", text, flags=re.I)
    return text


def _share_columns(prefix: str, columns: list[str]) -> set[str]:
    """Retain a named rate across comparisons, even when several rates have the same value."""
    sentence = re.split(r"[|。；;\n]|\.\s", prefix)[-1].casefold()
    subjects = list(_TIME_SHARE.finditer(sentence))
    if not subjects:
        return set()
    subject = subjects[-1]
    words = set(re.findall(r"\b[a-z]{3,}\b", sentence[subject.end():]))
    candidates = set()
    for name in columns:
        match = re.fullmatch(r"(?:pct|percent|share|rate)_" + subject[1] + r"_(\w+)", name, re.I)
        if match and words.intersection(match[1].casefold().split("_")):
            candidates.add(name)
    return candidates


def _literal(expr: dict, value: int) -> bool:
    literal = expr.get("value", {})
    kind = literal.get("type", {})
    scale = (kind.get("type_info") or {}).get("scale", 0)
    return (expr.get("class") == "CONSTANT" and kind.get("id") in {"INTEGER", "BIGINT", "DECIMAL"}
            and literal.get("value") == value * 10**scale)


def _period_share(column: str, expr: dict, table: QueryTable | None) -> bool:
    """Only a scaled average of a binary indicator can disambiguate a period count here."""
    if not table or not re.search(r"_(?:pct|percent)_(?:days?|months?|hours?)$", column, re.I):
        return False
    if expr.get("function_name") == "round" and expr.get("children"):
        expr = expr["children"][0]
    args = expr.get("children", [])
    if expr.get("function_name") != "*" or len(args) != 2:
        return False
    factor, mean = args if _literal(args[0], 100) else reversed(args)
    values = mean.get("children", [])
    if not _literal(factor, 100) or mean.get("function_name") != "avg" or len(values) != 1 or mean.get("distinct"):
        return False
    flag = table.input_expression(values[0])
    # An optional outer CASE excludes unobserved periods from the denominator.
    if flag.get("else_expr", {}).get("value", {}).get("is_null") and len(flag.get("case_checks", [])) == 1:
        flag = flag["case_checks"][0]["then_expr"]
    branches = flag.get("case_checks", [])
    return (len(branches) == 1 and _literal(branches[0]["then_expr"], 1)
            and _literal(flag.get("else_expr", {}), 0))


def _duration_count(column: str, expr: dict) -> str | None:
    """A threshold on a rate can yield a count of periods. Check the SQL, not just its alias."""
    match = re.fullmatch(rf"({_TIME_NOUN})_\w+_(?:gt|ge|gte|lt|le|lte|eq)_?\d+", column, re.I)
    if not match:
        return None
    if expr.get("function_name") in {"count", "count_star"}:
        return _unit(match[1], exact=True)
    if expr.get("function_name") == "sum" and not expr.get("distinct") and len(expr.get("children", ())) == 1:
        item = expr["children"][0]
        branches = item.get("case_checks", [])
        if (len(branches) == 1 and branches[0]["then_expr"].get("value", {}).get("value") == 1
                and item.get("else_expr", {}).get("value", {}).get("value") == 0):
            return _unit(match[1], exact=True)
    return None


def _named_columns(text: str, columns: list[str]) -> set[str]:
    plain = re.sub(r"[_\s]+", " ", text.casefold())
    # Distribution diagnostics expose the estimate and both confidence limits.
    # The word "mean" inside a bound's label does not name the point estimate.
    if "mean_lower95" in columns or "mean_upper95" in columns:
        bound = re.search(r"\b(lower|upper) confidence (?:bound|limit) (?:for|of) (?:the )?mean\b", plain)
        if bound:
            return {f"mean_{bound[1]}95"}
    # A lone A-B can express subtraction. Require a multiword label.
    spaced = re.sub(r"(?<=[a-z])-(?=[a-z])", " ", plain) if " " in plain else plain
    compounds = set()
    names = set()
    for column in columns:
        full = column.replace("_", " ").casefold()
        label = full
        metric, _, unit = full.rpartition(" ")
        if metric and _unit(unit, exact=True):
            full = metric
        if spaced != plain and spaced in (label, full):
            compounds.add(column)
        if full and re.search(r"(?<![a-z0-9])" + re.escape(full) + r"(?![a-z0-9])", plain):
            names.add(column)
    # Prefer an unambiguous whole label over a shorter noun. A literal
    # hyphenated SQL name or a second candidate precludes that substitution.
    if len(compounds) == 1 and not any("-" in name for name in names):
        return compounds
    return names


_STATISTICS = [
    (re.compile(pattern, re.I), functions)
    for pattern, functions in (
        (r"\b(?:average|mean|avg)\b|平均(?:值|数)?", {"avg", "mean", "favg", "weighted_avg", "/"}),
        (r"\bmedian\b|中位数", {"median", "quantile_cont", "quantile_disc"}),
        (r"\b(?:standard deviation|stddev)\b|标准差", {"stddev", "stddev_pop", "stddev_samp"}),
    )
]
_AGGREGATES = {"max", "min", "sum", "count", "count_star", "median", "avg", "mean",
               "stddev", "stddev_pop", "stddev_samp", "quantile_cont", "quantile_disc"}
_COMPARISON = re.compile(r"(?:\b(?:above|below|over|under|than|versus|vs|exceeding)\s+|[高低大少多]于|超过|超出)(?:the\s+)?$", re.I)


def _direct_statistic(pattern: re.Pattern, text: str) -> bool:
    # A comparison to the mean, or a count of observations above it, is not a claim of the mean.
    match = pattern.search(text)
    if not match or _COMPARISON.search(text[:match.start()]):
        return False
    tail = text[match.end():].strip()
    return bool(re.fullmatch(r"(?:(?:was|is|of|为|是|达|等于)\s*)?", tail, re.I))


def _functions(expression: dict) -> set[str]:
    names = {expression.get("function_name", "")}
    for child in expression.get("children", ()):
        names.update(_functions(child))
    if isinstance(expression.get("child"), dict):
        names.update(_functions(expression["child"]))
    return names


class NamedMetricMismatch(AnalysisEvidenceError):
    """Retain the checker's interpretation for the author, without displaying source values."""

    def __init__(self, names: set[str]):
        super().__init__("[invalid_reference] [metric_mismatch] Cite the named measure, not another column.")
        self.names = names


def check_measure(prefix: str, suffix: str, header: str, ref: NumberReference, table: QueryTable | None,
                  *, declared_unit: str = ""):
    """Reject conflicting units and explicit metric names, including units after a generated comment."""
    context = re.split(r"[|。；;，,\n]|\.\s", prefix)[-1].strip(" *:_")
    # In "load 40% and waiting time 5 days", load describes the first
    # value only. Keep shared labels in "load 40% and 50%".
    context = re.split(r"(?<=\d)\s*(?:[%％]|days?|hours?|minutes?|units?)\s+and\s+(?=[a-z])",
                       context, flags=re.I)[-1]
    expression = table.projections.get(ref.column, {}) if table else {}
    if _PROPOSAL.match(prefix) and re.match(r"points?\b", suffix.lstrip(" \t*_"), re.I) and (
        not _score_column(ref.column) or (table is not None and not _score_source(expression))
    ):
        raise AnalysisEvidenceError("[invalid_reference] [unit_mismatch] Cite a score in points, not a count or rate.")
    observed = _duration_count(ref.column, expression) or _unit(ref.column)
    if observed in {"day", "month", "hour"} and _period_share(ref.column, expression, table):
        observed = "percent"
    written = next((name for name, regex in _UNIT_PATTERNS if regex.match(suffix.lstrip(" \t*_"))), None)
    if not written:
        written = observed if header.strip() == ref.column else _unit(header)
        if context.endswith(("$", "¥", "￥", "€")):
            written = _unit(context[-1:])
    if not written and re.search(r"(?:\b(?:share|rate|percentage|percent)|占比|百分比|比率)(?:\s*(?:was|is|为|是))?$", context, re.I):
        written = "share"
    if not written and re.search(r"(?:\b(?:count|quantity)|数量|人数)(?:\s*(?:was|is|为|是))?$", context, re.I):
        written = "count"
    # The table checker handles companion units only on unambiguous cells.
    # Use them here to disambiguate explicit rates, not to infer a table layout.
    if written in {"percent", "share", "point"} and not observed:
        observed = _unit(declared_unit, exact=True)
    if written and observed and written != observed and not (
        (written == "share" and observed in {"percent", "ratio"})
        or (observed == "amount" and written in {"usd", "eur", "cny"})
        or (written == "amount" and observed in {"usd", "eur", "cny"})
    ):
        raise AnalysisEvidenceError("[invalid_reference] [unit_mismatch] Use a column in the stated unit and scale.")
    if table is None:
        return
    columns = table.record.series_numeric_columns
    named = _named_columns(header or _measure_label(context, suffix, ref.column, written, expression), columns)
    if not header and not named and written in {"share", "percent"}:
        named = _share_columns(prefix, columns)
    if named and ref.column not in named:
        raise NamedMetricMismatch(named)
    if written in {"percent", "share", "point"} and not observed and (len(columns) > 1 or table.projections) and not re.search(
        r"(?:^|_)(?:rate|share)(?:_|$)|比例|占比|率", ref.column, re.I
    ):
        raise AnalysisEvidenceError("[invalid_reference] [unit_mismatch] Use a clear percentage or ratio column.")
    while expression.get("class") == "CAST":
        expression = expression["child"]
    if expression.get("class") == "COLUMN_REF":
        original = _unit(expression["column_names"][-1])
        if original in {"count", "ratio", "point", "percent"} and observed and original != observed:
            raise AnalysisEvidenceError("[invalid_reference] [unit_mismatch] Renaming a column does not convert units.")
    if expression.get("class") == "CONSTANT":
        raise AnalysisEvidenceError("[invalid_reference] [derived_source] Compute the measure from the locked data.")
    if expression.get("function_name") in {"count", "count_star"} and written in {"percent", "point", "share"}:
        raise AnalysisEvidenceError("[invalid_reference] [unit_mismatch] A count cannot substantiate a percentage.")
    for pattern, functions in _STATISTICS:
        if not _direct_statistic(pattern, header.strip() or context):
            continue
        used = _functions(expression)
        source_name = (expression.get("column_names") or [""])[-1]
        if (used & _AGGREGATES and not used & functions) or re.search(r"(?:^|_)raw(?:_|$)", source_name, re.I):
            raise AnalysisEvidenceError("[invalid_reference] [derived_source] Cite a query computing this statistic.")
