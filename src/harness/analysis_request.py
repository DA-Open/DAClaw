"""Extract analysis intent for planning only. Acceptance always sees the full goal."""

import re

# The request, not the schema description, determines whether to profile drivers.
DRIVER_QUESTION = re.compile(
    r"\b(?:factors?|drivers?|affects?|effects?|influences?|relationships?|related|associations?|"
    r"correlat\w*|regress\w*|determinants?|impacts?|contributions?|contribut(?:e[sd]?|ing)|"
    r"why|recommend\w*|advice|more likely|how to)\b"
    r"|因素|影响|贡献|关联性|相关性|回归|为什么|原因|如何提升|建议|推荐", re.I,
)

_MARKER = r"(?:[-*•] |[（(]?\d{1,2}(?:[)）、]|\.(?!\d)))"
OUTCOME_QUESTION = re.compile(
    r"\b(?:funnels?|attrition|retention|churn|progression|conversions?|transitions?|drop[- ]?off|"
    r"win[- ]?back|lifecycle|reactivation)\b|漏斗|流失|留存|晋级|转化|阶段迁移|生命周期|召回用户", re.I,
)
QUESTION_BULLET = re.compile(rf"(?m)^[ \t]*{_MARKER}\s*\S")
_DICTIONARY = re.compile(
    r"^[ \t]*(?:#{1,6} )?(?:data dictionary|field dictionary|column definitions|数据字典|字段字典|"
    r"字段说明|(?P<tables>table schemas?|表结构)|(?P<sources>input data|datasets|数据说明|数据集)|"
    r"(?P<catalog>(?:(?:here|below|following|the) [a-z ]{0,32})?\b(?:references?|descriptions?)\b[a-z 0-9]{1,40}"
    r"\b(?:databases?|datasets?|tables?|files?)|(?:以下是|下方为)?数据(?:表|库|集)说明))"
    r"(?:[ \t]*[:：])?[ \t]*\r?$", re.I | re.M)
COLUMN_NAME = r'(?:[^\W\d]\w*|`[^`]+`|"[^"]+")'
_SOURCE = re.compile(
    rf"^[ \t]*{_MARKER}[ \t]*(?:(?:file|dataset|data source|文件|数据源|数据集)(?:[ \t]*\d+)?"
    rf"(?:[ \t]*[(（]\w+[)）])?[ \t]*[:：](?:[ \t]*(?:{COLUMN_NAME}|[\w-]+\.\w+))?|[\w-]+\.[a-z]\w*[:：]?)[ \t]*\r?$",
    re.I | re.M)
_METADATA = re.compile(
    rf"(?:{_MARKER}\s*)?(?:(?:columns|column definitions|fields|字段|列)[:：]"
    rf"|(?:table(?: name)?|表名|format|存储格式)[:：]\s*{COLUMN_NAME}"
    r"|(?:description|说明)[:：][^?？;；]+)", re.I)
_CATALOG_NOTE = re.compile(
    rf"{_MARKER}\s*(?:(?:this|the|each) (?:database|table|dataset|file|record|row)\b|(?:该|此)?数据[表库集])"
    r"[^?？;；]*", re.I)
_TYPE = (r"(?:int(?:32|64)?|integer|bigint|double(?: precision)?|float(?:32|64)?|numeric|decimal|varchar|"
         r"char|str|string|text|bool(?:ean)?|date|timestamp|文本|字符串|整数|整型|数值|小数|浮点数|日期|布尔|"
         r"集合|列表|(?:list|set|dict|array|map)(?:\[[\w ,]+\]|<[\w ,]+>)?)(?:\(\d+(?:,\s*\d+)?\))?(?:\[\])?")
_TABLE_ROW = re.compile(rf"{_MARKER}\s*{COLUMN_NAME}[:：]?")
_FIELD_ROW = re.compile(
    rf"{_MARKER}\s*{COLUMN_NAME}\s*(?:[:：]\s*{_TYPE}|[(（]\s*{_TYPE}\s*[)）])(?:\s*[:：—-][^?？;；]*)?", re.I)


# An untyped glossary is enough to suppress optional tool hints, never to drop a plan goal.
_GLOSSARY_ROW = re.compile(rf"[-*•]\s+{COLUMN_NAME}\s*[:：]\s*[^?？;；]+")


def analysis_request(goal: str, *, for_hints: bool = False) -> tuple[str, str, bool, bool]:
    """Return the original question, its prose without typed reference lists, and delivery flags."""
    request, schema, _ = goal.partition("\nCSV output schema:")
    question, rules, _ = request.partition("\n\n## Deliverable rules\n")
    return question, _request_for_counting(question, for_hints=for_hints), bool(schema), bool(rules)


def _request_for_counting(request: str, *, for_hints: bool) -> str:
    """Counting needs a typed field. Optional exploration hints also ignore glossary entries."""
    if not _DICTIONARY.search(request) and not _SOURCE.search(request):
        return request
    lines = request.split("\n")
    heading = None
    source_indent = None
    section = None
    fence = ""
    for i, raw in enumerate(lines):
        line = raw.strip()
        if line.startswith(("```", "~~~")):
            if not fence or line.startswith(fence):
                fence = "" if fence else line[:3]
            heading = None
            continue
        if fence or not line:
            continue
        if match := _DICTIONARY.fullmatch(line):
            heading = i
            source_indent = None
            section = match.lastgroup
            # Discard an introductory sentence only with a confirmed typed catalog.
            if section == "catalog":
                prev = i - 1
                while prev >= 0 and not lines[prev].strip():
                    prev -= 1
                if prev >= 0 and re.fullmatch(r"You are (?:given|working with|provided with) [^?;:\n.]+\.",
                                               lines[prev].strip(), re.I):
                    heading = prev
            continue
        indent = len(raw) - len(raw.lstrip())
        if heading is not None and section == "catalog" and _TABLE_ROW.fullmatch(line):
            # A bare item without a child may itself be a request.
            child = lines[i + 1] if i + 1 < len(lines) else ""
            if len(child) - len(child.lstrip()) <= indent:
                heading = i + 1
            elif source_indent is None or indent <= source_indent:
                source_indent = indent
            continue
        if _SOURCE.fullmatch(line):
            if heading is None or source_indent is not None:
                heading = i
            source_indent = indent
            section = None
            continue
        if heading is None:
            continue
        if source_indent is not None:
            if indent <= source_indent:
                heading = None
                continue
            if _METADATA.fullmatch(line) or (section == "catalog" and _CATALOG_NOTE.fullmatch(line)):
                continue
        elif section == "sources":
            heading = None
            continue
        if _FIELD_ROW.fullmatch(line) or (
            for_hints and section is None and source_indent is None and _GLOSSARY_ROW.fullmatch(line)
        ):
            lines[heading:i + 1] = [""] * (i + 1 - heading)
            heading = i + 1
            continue
        # Only a table list can have bare names followed by nested fields.
        if section == "tables" and _TABLE_ROW.fullmatch(line) and i + 1 < len(lines):
            child = lines[i + 1]
            nested = len(child) - len(child.lstrip()) > indent
            if nested and _FIELD_ROW.fullmatch(child.strip()):
                lines[heading] = lines[i] = ""
                continue
        heading = None
    counted = "\n".join(lines)
    # An isolated lead-in could introduce requested output files.
    return counted if counted.strip() and not counted.rstrip().endswith((":", "：")) else request


def monthly_request(intent: str) -> bool:
    """Only request prose can establish a monthly reporting grain."""
    return bool(re.search(
        r"\b(?:months?|monthly|month[- ](?:over[- ]month|end)|mom)\b"
        r"|逐月|月度|月初|月末|每月|按月|自然月|个月|月环比|月均|上月|下月", intent, re.I))


def event_window_request(intent: str) -> bool:
    """Look for a paired time comparison in request prose, outside reference metadata."""
    return bool(re.search(r"\b(?:before|pre[- ](?:event|change|period|treatment))\b|之前|事前|前后|前\s*\d+\s*天|(?:事件|变更|干预|上线)前",
                          intent, re.I)
                and re.search(r"\b(?:after|post[- ](?:event|change|period|treatment))\b|之后|事后|前后|后\s*\d+\s*天|(?:事件|变更|干预|上线)后",
                              intent, re.I)
                and re.search(r"\b(?:events?|changes?|interventions?|before[- ]and[- ]after|treatments?|launch|"
                              r"transitions?|enrollment|onset|rollout|activation|adoption)\b|事件|变更|调整|干预|上线|发生|变化",
                              intent, re.I))
