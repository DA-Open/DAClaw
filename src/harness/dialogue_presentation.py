"""Bounded, display-only projections for data-expert results."""
from html.parser import HTMLParser
from html import unescape
import json
import re

HIDDEN = "【已隐藏】"
_INTERNAL = re.compile(r"(?<!\w)(?:art|task|act|run|evt|conv|msg|att|source|mem|sub|req|lease)_[a-f0-9]{32}(?::(?:user|assistant))?(?!\w)", re.I)
_KEY = r"(?:access[ _-]?token|refresh[ _-]?token|auth[ _-]?token|token|api[ _-]?key|access[ _-]?key|client[ _-]?secret|secret(?:[ _-]?key)?|private[ _-]?key|password|passwd|credential|authorization|hash|checksum|sha(?:1|256|512)|md5|签名|凭据|口令|密码|令牌|密钥|哈希)"
_SUFFIX = re.compile(r"(?:^|[ _-])(?:count|total|length|size|status|used|usage|sum|avg|mean|max|min)$|(?:数量|长度|状态|统计|计数|合计)$", re.I)
_FIELD = re.compile(r"(?:^|[ _-])" + _KEY + r"(?:$|[ _-])", re.I)
_PAIR = re.compile(
    r"(?P<prefix>(?<![\w])[`'\"\[]?(?P<field>[\w][\w .-]{0,63}?)[`'\"\]]?\s*[:：=]\s*)"
    r"(?P<value>\"[^\"\r\n]*\"|'[^'\r\n]*'|`[^`\r\n]*`|[^\s,;|，。；！？<]+)", re.I)
_KNOWN = re.compile(r"(?i)(?:\bbearer\s+[a-z0-9._~+/=-]{8,}|"
                    r"(?<![\w-])(?:sk-(?:proj-|svcacct-)?|gh[pousr]_|github_pat_|xox[baprs]-|"
                    r"AKIA|ASIA|ya29\.|eyJ)[a-z0-9._~+/=-]{12,}|"
                    r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z))")
_OPAQUE = re.compile(r"(?<![\w-])[A-Za-z0-9_+/-]{28,}={0,2}(?![\w-])")
_FORMAT = re.compile(r"(?m)^#{2,3}[ \t]+(Question|Answer|Evidence|问题|提问|答案|回答|结论|证据|依据|计算依据)[ \t]*[:：]?[ \t]*\r?$", re.I)
_QUESTION = {"question", "问题", "提问"}
_ANSWER = {"answer", "答案", "回答", "结论"}
_EVIDENCE = {"evidence", "证据", "依据", "计算依据"}
_ANNOTATION = re.compile(r"<!--\s*da-(?:ref|history)\s*:[\s\S]*?(?:-->|\Z)", re.I)
_FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})")


def secret_field(name):
    if not isinstance(name, str):
        return False
    words = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", name.strip())
    return bool(not _SUFFIX.search(words) and (
        _FIELD.search(words) or re.search(r"(?:凭据|口令|密码|令牌|密钥|哈希)$", words)
    ))


def _opaque(match):
    value = match[0]
    if (re.fullmatch(r"[a-fA-F0-9]{32,}", value) and re.search("[a-fA-F]", value)) or (
        any(c.isdigit() for c in value) and any(c.isalpha() for c in value)
        and (len(value) >= 40 or any(c.isupper() for c in value) or re.search(r"[_+/=-]", value))
    ):
        return HIDDEN
    return value


def redact_text(text):
    def named(match):
        if not secret_field(match["field"]):
            return match[0]
        value = match["value"]
        quote = value[0] if len(value) >= 2 and value[0] in "\"'`" and value[-1] == value[0] else ""
        return match["prefix"] + quote + HIDDEN + quote

    text = _KNOWN.sub(HIDDEN, text)
    text = _PAIR.sub(named, text)
    text = _INTERNAL.sub(HIDDEN, text)
    return _OPAQUE.sub(_opaque, text)


def _table_cells(line):
    cells = [""]
    for part in re.findall(r"\\.|[^|\\]+|[|\\]", line.strip()):
        if part == "|":
            cells.append("")
        else:
            cells[-1] += part
    if len(cells) < 2:
        return []
    start, end = int(not cells[0]), len(cells) - int(not cells[-1])
    return cells[start:end]


def _table_separator(cells):
    return bool(cells) and all(re.fullmatch(r":?-{3,}:?", cell.strip()) for cell in cells)


def _redact_markdown_tables(text):
    lines = text.splitlines(keepends=True)
    sensitive = []
    for index, line in enumerate(lines):
        cells = _table_cells(line)
        if not cells:
            sensitive = []
            continue
        if index + 1 < len(lines) and _table_separator(_table_cells(lines[index + 1])):
            sensitive = [i for i, cell in enumerate(cells) if secret_field(cell.strip(" `*"))]
        elif sensitive and not _table_separator(cells):
            for column in sensitive:
                if column < len(cells) and cells[column].strip():
                    cells[column] = " " + HIDDEN + " "
            lines[index] = "|" + "|".join(cells) + "|" + ("\n" if line.endswith("\n") else "")
    return "".join(lines)


def share_text(text):
    """Keep authored Markdown while hiding credential-shaped text and sensitive table cells."""
    return _redact_markdown_tables(redact_text(text))


def _project_structured(value):
    if isinstance(value, dict):
        return {redact_text(key): HIDDEN if secret_field(key) and item is not None else _project_structured(item)
                for key, item in value.items()}
    if isinstance(value, list):
        return [_project_structured(item) for item in value]
    return redact_text(value) if isinstance(value, str) else value


def analysis_text(text):
    """Remove the analysis protocol envelope without flattening the answer's Markdown."""
    sections = []
    offset = 0
    fenced = ""
    for line in text.splitlines(keepends=True):
        delimiter = _FENCE.match(line)
        if delimiter:
            marker = delimiter[1]
            if not fenced:
                fenced = marker
            elif marker[0] == fenced[0] and len(marker) >= len(fenced) and not line[delimiter.end():].strip():
                fenced = ""
        elif not fenced and (heading := _FORMAT.match(text, offset)):
            sections.append(heading)
        offset += len(line)
    for position, heading in enumerate(sections):
        if heading[1].lower() not in _ANSWER:
            continue
        envelope = position == 0 and not text[:heading.start()].strip()
        envelope |= position == 1 and sections[0][1].lower() in _QUESTION and not text[:sections[0].start()].strip()
        if envelope:
            end = next((item.start() for item in sections[position + 1:] if item[1].lower() in _EVIDENCE), len(text))
            text = text[heading.end():end]
            break
    text = _ANNOTATION.sub("", text)
    text = re.sub(r"(?m)^\s*[-*]?\s*`?art_[a-f0-9]{32}`?\s*$", "", text, flags=re.I)
    plain = text.strip()
    json_text = re.sub(r"^```(?:json)?\s*|\s*```$", "", plain, flags=re.I)
    if json_text.startswith(("[", "{")):
        try:
            value = json.loads(json_text)
            safe = _project_structured(value)
        except (ValueError, RecursionError):
            pass
        else:
            return plain if value == safe else json.dumps(safe, ensure_ascii=False, indent=2)
    return share_text(text).strip()


def projected_sample(sample):
    names = [column.get("name", "") if isinstance(column, dict) else column for column in sample["columns"]]
    withheld = [secret_field(name) for name in names]
    columns = [redact_text(name) for name in names]
    rows = [[HIDDEN if i < len(withheld) and withheld[i] and cell not in (None, "") else
             redact_text(cell)[:64] if isinstance(cell, str) else cell
             for i, cell in enumerate(row)] for row in sample["rows"]]
    metadata = {key: sample[key] for key in ("column_count", "row_count", "row_count_capped", "revision")
                if key in sample}
    return metadata | {"columns": columns, "rows": rows}


def projected_sql(sql):
    identifiers = re.findall(r'\b[\w-]+\b|"[^"]+"|`[^`]+`', sql)
    if any(secret_field(identifier.strip('"`')) for identifier in identifiers):
        return HIDDEN
    return redact_text(sql)


def _safe_options(value):
    if isinstance(value, dict):
        return all(not secret_field(key) and _safe_options(item) for key, item in value.items())
    if isinstance(value, list):
        return all(_safe_options(item) for item in value)
    return not isinstance(value, str) or (not secret_field(value) and redact_text(value) == value)


class _GeneratedHtml(HTMLParser):
    """Inspect generated visible content and ECharts data without rewriting verified HTML."""
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.safe = True
        self.raw_tag = ""
        self.blocks = []

    def handle_starttag(self, tag, attrs):
        if tag in {"style", "script"}:
            self.raw_tag = tag
        elif tag in {"div", "p", "li", "pre", "th", "td", "title", "h1", "h2", "h3", "summary", "figcaption"}:
            css = dict(attrs).get("class", "") or ""
            self.blocks.append((tag, "sql-code" in css.split(), []))
        for key, value in attrs:
            if value and key in {"title", "alt", "aria-label"} and redact_text(value) != value:
                self.safe = False

    def handle_endtag(self, tag):
        if tag == self.raw_tag:
            self.raw_tag = ""
        elif self.blocks and tag == self.blocks[-1][0]:
            _, sql, parts = self.blocks.pop()
            visible = unescape("".join(parts))
            if ((tag == "th" and secret_field(visible))
                    or (projected_sql(visible) if sql else redact_text(visible)) != visible):
                self.safe = False

    def handle_comment(self, data):
        if redact_text(data) != data:
            self.safe = False

    def handle_data(self, data):
        if self.raw_tag == "style":
            return
        if self.raw_tag == "script":
            prefix = "ch.setOption("
            for match in re.finditer(re.escape(prefix), data):
                try:
                    value, _ = json.JSONDecoder().raw_decode(data, match.end())
                except ValueError:
                    self.safe = False
                    return
                if not _safe_options(value):
                    self.safe = False
            return
        if self.blocks:
            self.blocks[-1][2].append(data)
        elif redact_text(unescape(data)) != unescape(data):
            self.safe = False


def safe_generated_html(html):
    parser = _GeneratedHtml()
    parser.feed(html)
    parser.close()
    return parser.safe and not parser.blocks and not parser.raw_tag
