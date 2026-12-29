"""Expand explicit Markdown cell references before storing an analysis draft."""
from __future__ import annotations

import hashlib
import json
import re
import secrets
from dataclasses import dataclass, field

from ..contracts import ActionConflict, StaleLease, Task
from ..interfaces import ArtifactStore
from ..results.checkers import analysis_numbers
from ..results.checkers.analysis_artifacts import answer_lines
from ..results.checkers.analysis_claims import NamedMetricMismatch, is_task_condition, proposal_span, restore_task_quote
from ..results.checkers.analysis_evidence import (
    ARCHIVE_QUERY_ERRORS, AnalysisEvidence, AnalysisEvidenceError, NumberReference,
)
from ..results.checkers.analysis_numbers import align_draft_markers, cite_draft_amounts, draft_amounts, draft_counts
from ..results.checkers.analysis_periods import ReportPeriods
from ..results.checkers.analysis_preview import period_problem, visible_periods
from ..storage.repositories import Repositories


_CELL = re.compile(r"\{\{cell:(art_[a-f0-9]{32}|q[a-f0-9]{12}):([0-9]{1,9}):([0-9]{1,5})\}\}")
_TABLE = (r"\{\{table:(q[a-f0-9]{12}|art_[a-f0-9]{32})"
          r"(?::([1-9]\d{0,4}(?:,[1-9]\d{0,4}){0,127}))?\}\}")
_TABLE_LINE = re.compile(r"^[ \t]*" + _TABLE + r"[ \t]*(?=\r?$)", re.M)
# Never infer a missing closing delimiter: replacing an ambiguous span could delete prose.
_TOKEN = re.compile(r"\{\{cell:[^{}\r\n]*\}\}")
_PLACEHOLDER = re.compile(r"\{\{(?:cell|table):[^{}\r\n]*\}\}")
_ROW = re.compile(r"\{\{row:(art_[a-f0-9]{32}|q[a-f0-9]{12}):([0-9]{1,9}):"
                  r"([1-9]\d{0,4}(?:,[1-9]\d{0,4}){1,31})\}\}")
_MARK = re.compile(r"<!--\s*da-ref:\s*(\{[^\r\n]*?\})\s*-->")
_FORMAT = "Use {{cell:<query_ref>:<row0>:<column1>}} with the full query ID and integer indexes."
_SELECTION = ("Select a visible numeric cell in this task's cited preview with one period column. "
              "Rows start at 0. Columns start at 1 and include all projected columns.")


def query_alias(task_id: str, ref: str) -> str:
    """A spelling shortcut only. Every write still resolves a task-local preview receipt."""
    return "q" + hashlib.sha256(f"{task_id}/{ref}".encode()).hexdigest()[:12]


def cited_queries(content: str, available: list[str]) -> list[str]:
    """Collect explicit Answer citations in order. Never infer from values or the Evidence prose."""
    try:
        _, lines = answer_lines(content)
        refs = [NumberReference.model_validate_json(m["ref"]).query_ref
                for line in lines for m in analysis_numbers._CITATION.finditer(line)]
    except ValueError:
        return []
    return list(dict.fromkeys(refs)) if set(refs).issubset(available) else []


@dataclass(frozen=True)
class PendingReport:
    task_id: str
    key: str
    content: str
    errors: dict[int, str]
    table_issue: str = ""
    # Complete rewrites can reuse the author's table shortcuts. Token and line
    # edits always address the fully expanded, immutable content above.
    authored: str = ""
    declaration_issues: dict[int, str] = field(default_factory=dict)
    metric_hints: dict[int, str] = field(default_factory=dict)

    @property
    def header(self) -> str:
        return "{{repair:" + self.key + "}}"

    def validate(self, task_id: str, patch: str) -> dict[int, str]:
        header, *edits = patch.strip().splitlines()
        if self.task_id != task_id or header != self.header:
            raise CellBindingError(_REPAIR_ERROR, "repair_base")
        changes = {}
        for line in edits:
            index, _, replacement = line.partition("|")
            if (not re.fullmatch(r"[1-9]\d{0,2}", index) or int(index) not in self.errors
                    or int(index) in changes or not _CELL.fullmatch(replacement.strip())):
                raise CellBindingError(_REPAIR_ERROR, "repair_position")
            changes[int(index)] = replacement.strip()
        if not changes:
            raise CellBindingError(_REPAIR_ERROR, "repair_position")
        return changes

    def repair_lines(self, *, require_all=False) -> dict[int, str]:
        """Offer complete Answer lines containing a failed token or other bare quantities."""
        try:
            start, body = answer_lines(self.content)
        except AnalysisEvidenceError:
            return {}
        index = sum(line.count("{{cell:") for line in self.content.splitlines()[:start])
        candidates = unmarked_lines(self.content)
        failed, other = {}, {}
        for number, line in enumerate(body, 1):
            end = index + line.count("{{cell:")
            if self.table_issue and "{{table:" in line:
                failed[number] = line
            elif number in self.declaration_issues or any(i in self.errors for i in range(index + 1, end + 1)):
                failed[number] = line
            elif number in candidates:
                other[number] = line
            index = end
        result = {}
        space = 6144
        for number, line in (failed | other).items():
            if len(line) <= space and len(result) < 12:
                result[number] = line
                space -= len(line)
            elif require_all:
                return {}
        return result

    @property
    def label_issue(self) -> bool:
        return any(code in {"cell_metric_mismatch", "cell_unit_mismatch"} for code in self.errors.values())

    def can_patch_all(self) -> bool:
        # Label edits use the expanded lines both for display and repair.
        # A full rewrite instead needs the author's original table shortcuts.
        return ((not self.authored or self.label_issue) and not self.needs_document()
                and bool(self.repair_lines(require_all=True)))

    def review_lines(self) -> list[dict]:
        """Locate bare amounts in the same patch without interpreting cell IDs as numbers."""
        items = []
        for number, line in self.repair_lines().items():
            item = {"line": number, "text": line}
            visible = _PLACEHOLDER.sub(lambda m: " " * len(m[0]), line)
            if number in self.declaration_issues:
                item["declaration_issue"] = self.declaration_issues[number]
            elif positions := draft_amounts(visible):
                item["uncited_columns"] = list(positions)[:8]
            items.append(item)
        return items

    def needs_document(self) -> bool:
        """An Answer-only rewrite cannot touch a failed token in Question or Evidence."""
        try:
            start, body = answer_lines(self.content)
        except AnalysisEvidenceError:
            return True
        lines = self.content.splitlines()
        before = sum(s.count("{{cell:") for s in lines[:start])
        end = before + sum(s.count("{{cell:") for s in body)
        return (any(i <= before or i > end for i in self.errors)
                or bool(self.table_issue and any("{{table:" in s for s in lines[:start] + lines[start+len(body):])))

    def repair(self, task_id: str, patch: str, *, goal: str = "") -> str:
        header, *edits = patch.strip().splitlines()
        if self.task_id != task_id or header != self.header:
            raise CellBindingError(_REPAIR_ERROR, "repair_base")
        # An author may keep the current nonce when providing a complete replacement.
        # Never infer missing sections or mix an addressed edit with a document.
        document = patch.strip().partition("\n")[2].lstrip()
        if document.startswith("#") and "+|" in document:
            # A standalone declaration in a full replacement is already at
            # its intended position. Strip the edit prefix only after validation.
            def declaration(match):
                try:
                    if is_task_condition(match[1], goal):
                        return match[1]
                except AnalysisEvidenceError:
                    pass
                return match[0]
            document = re.sub(r"(?m)^\+\|([^\r\n]+)", declaration, document)
        if _complete_report(document):
            return document
        rows = [line[1:] for line in edits if line.startswith("L")]
        quotes = [line[2:].strip() for line in edits if line.startswith("+|")]
        tokens = [line for line in edits if not line.startswith(("L", "+|"))]
        changes = self.validate(task_id, "\n".join([header, *tokens])) if tokens or not rows else {}
        matches = list(_TOKEN.finditer(self.content))
        text = self.content
        if rows:
            shown = self.repair_lines()
            allowed = {str(n) for n in shown}
            replaced = {line.partition("|")[0] for line in rows}
            if not replaced <= allowed:
                raise CellBindingError(_REPAIR_ERROR, "repair_position")
            start, _ = answer_lines(text)
            for i in list(changes):
                token = matches[i-1]
                if str(len(text[:token.start()+1].splitlines()) - start) in replaced:
                    if changes[i] != token[0]:
                        raise CellBindingError(_REPAIR_ERROR, "repair_position")
                    del changes[i]  # An exact no-op does not conflict with an explicit line edit.
        for index in sorted(changes, reverse=True):
            token = matches[index-1]
            text = text[:token.start()] + changes[index] + text[token.end():]
        if rows:
            text = replace_lines(text, rows)
        if quotes:
            if len(quotes) > 8 or len(set(quotes)) != len(quotes) or not all(
                re.match(r"^(?:Task condition|题设条件)\s*[:：]", quote, re.I) for quote in quotes
            ):
                raise CellBindingError(_REPAIR_ERROR, "repair_position")
            text = _append_declarations(text, quotes, goal)
        return text

    def problems(self):
        for index, match in enumerate(_TOKEN.finditer(self.content), 1):
            if index in self.errors:
                before = self.content[max(0, match.start()-60):match.start()].split("\n")[-1]
                after = self.content[match.end():match.end()+40].partition("\n")[0]
                item = {"index": index, "code": self.errors[index], "text": before + "[here]" + after}
                if index in self.metric_hints:
                    item["metric_hint"] = self.metric_hints[index]
                if _CELL.fullmatch(match[0]):
                    item["attempted"] = match[0]
                yield item


_REPAIR_ERROR = ("Use the latest repair header. Use K|{{cell:<query>:<row0>:<column1>}} for a failed token "
                 "or L<number>|replacement for a displayed line. Do not edit a token and its line together.")


class CellBindingError(Exception):
    """Safe feedback to the author without disclosing any stored data."""

    def __init__(self, message: str, code: str = "cell_format", *, detail: str = "", pending=None,
                 requested: int | None = None):
        super().__init__(message)
        self.code = code
        self.detail = detail
        self.pending = pending
        self.requested = requested


_REVISION = re.compile(r"\{\{revise:(art_[0-9a-f]{32})\}\}")
_POINT_ERROR = ("Use the current revision header, then only N:C|{{cell:<query_ref>:<row0>:<column1>}}. "
                "Choose a displayed uncited column once, with the same period and exact displayed units.")
_BASE_ERROR = "Use the latest analysis with draft feedback, or write a complete report."
_LINE_ERROR = ("Use a numeric Answer line number, then | and the new text. Count from 1 below the heading. "
               "Do not add headings or repeat a line number.")


def expand_rows(content: str) -> str:
    """An explicit table projection, never an inference from equal values."""
    if "{{row:" not in content:
        return content
    count = content.count("{{cell:")

    def project(match):
        nonlocal count
        source, row, selected = match.groups()
        columns = selected.split(",")
        count += len(columns)
        if count > 128 or len(set(columns)) != len(columns):
            raise CellBindingError("Use distinct columns and at most 128 cells per report.", "cell_format")
        return " | ".join("{{cell:" + source + ":" + row + ":" + col + "}}" for col in columns)

    result = _ROW.sub(project, content)
    if "{{row:" in result:
        raise CellBindingError("Use {{row:<id>:<row0>:<col1>,<col1>}} with numeric column indexes.",
                               "cell_format")
    return result


def csv_revision_hint(content: str, ref: str, issue: str) -> str:
    """Use exactly the saved Answer's line coordinates, without copying its text."""
    try:
        _, answer = answer_lines(content)
    except AnalysisEvidenceError:
        return " Write a complete corrected report with artifacts.write (name analysis)."
    prefixes = " ".join(f"{n}|" for n in flagged_lines(content, issue))
    return (" Next call artifacts.write (name analysis). For edits, start with {{revise:" + ref
            + "}} alone. Then only N|replacement per changed line. "
            f"N=1..{len(answer)} below ## Answer, counting blanks. Keep facts and limitations. All lines rechecked."
            + (f" Flagged line prefixes: {prefixes}" if prefixes else ""))


def replace_lines(original: str, edits: list[str]) -> str:
    """Apply atomic, one-for-one replacements. Preserve all other bytes and Markdown boundaries."""
    if not 1 <= len(edits) <= 128:
        raise CellBindingError(_LINE_ERROR, "revision_format")
    start, answer = answer_lines(original)
    lines = original.splitlines(keepends=True)
    seen = set()
    errors: dict[str, list[str]] = {}
    for pos, change in enumerate(edits, 1):
        index, sep, text = change.partition("|")
        if not sep:
            errors.setdefault("missing |", []).append(str(pos))
        elif not re.fullmatch(r"[1-9]\d{0,7}", index):
            errors.setdefault("invalid N", []).append(str(pos))
        elif int(index) > len(answer):
            errors.setdefault("N out of range", []).append(str(pos))
        if errors:
            continue  # Collect bad addresses without applying any further edits.
        i = int(index) - 1
        title = re.match(r"^(#{3,6})[ \t]+", answer[i])
        same_heading = title and re.match(title[1] + r"[ \t]+\S", text)
        if i in seen or not text.strip() or (not same_heading and re.match(r"^\s*(?:#|~{3,}|\x60{3,})", text)):
            raise CellBindingError(_LINE_ERROR, "revision_format")
        if text != answer[i] and analysis_numbers.PROJECTED_MARKER.search(answer[i]):
            raise CellBindingError("To replace a projected table, rewrite the report with the table token.",
                                   "revision_boundary")
        seen.add(i)
        lines[start+i] = text + lines[start+i][len(answer[i]):]
        answer[i] = text
    if errors:
        reasons = ". ".join(f"{reason} at {','.join(rows)}" for reason, rows in errors.items())
        raise CellBindingError(_LINE_ERROR, "revision_line", detail=(
            f"Edit rows after header: {reasons}. Use N|replacement for Answer lines 1..{len(answer)}."))
    updated = "".join(lines)
    if answer_lines(updated) != (start, answer):
        raise CellBindingError(_LINE_ERROR, "revision_boundary")
    return updated


def scoped_revision(content: str, latest: str | None, editable: frozenset[int]) -> str:
    """Only accept unambiguous addresses. The stored feedback receipt supplies the base."""
    if not latest:
        raise CellBindingError(_BASE_ERROR, "revision_base")
    lines = content.strip().splitlines()
    if len(lines) >= 2 and lines[0] in ("```", "```text", "```markdown") and lines[-1] == "```":
        lines = lines[1:-1]
    explicit = bool(lines and lines[0].strip().startswith("{{revise:"))
    if explicit:
        if lines.pop(0).strip() != "{{revise:" + latest + "}}":
            raise CellBindingError(_BASE_ERROR, "revision_base")
    elif lines and lines[0] == "## Answer":
        lines.pop(0)  # A section label grants no permissions beyond bare numbered edits.
    edits, declarations = [], []
    for line in lines:
        if not line.strip():
            continue
        if explicit and line.startswith("+|"):
            if len(declarations) >= 8 or line in declarations:
                raise CellBindingError("Use each standalone declaration once, up to eight.", "revision_format")
            declarations.append(line)
            continue
        match = re.fullmatch(r"\s*([1-9][0-9]{0,7})(:[1-9][0-9]{0,7})?[ \t]*\|(.+)", line)
        if not match:
            code = "revision_whole" if line.lstrip().startswith("#") else "revision_syntax"
            raise CellBindingError(_LINE_ERROR, code)
        if int(match[1]) not in editable:
            raise CellBindingError("Use only the displayed Answer line numbers.", "revision_hidden")
        if match[2] and (not explicit or not _CELL.fullmatch(match[3].strip())):
            raise CellBindingError(_POINT_ERROR, "revision_point")
        edits.append(match[1] + (match[2] or "") + "|" + (match[3].strip() if match[2] else match[3]))
    if not edits:
        raise CellBindingError(_LINE_ERROR, "revision_syntax")
    return "{{revise:" + latest + "}}\n" + "\n".join(edits + declarations)


def _append_declarations(content: str, declarations: list[str], goal: str) -> str:
    """Validate after expansion. Keep line addresses stable and evidence outside Answer."""
    start, answer = answer_lines(content)
    declarations = [restore_task_quote(line, goal) for line in declarations]
    for index, line in enumerate(declarations, 1):
        try:
            if is_task_condition(line, goal) or proposal_span(
                line, analysis_numbers._CITATION, analysis_numbers._NUMBER
            ):
                continue
        except AnalysisEvidenceError as exc:
            raise CellBindingError(f"Declaration #{index}: {exc}", "revision_declaration") from exc
        raise CellBindingError("Use +| only for a Task condition or Proposal (unvalidated).",
                               "revision_declaration")
    lines = content.splitlines(keepends=True)
    declarations = [line for line in declarations if line not in answer or not is_task_condition(line, goal)]
    if not declarations:
        return content
    end = start + len(answer)
    sep = "\r\n" if lines[start - 1].endswith("\r\n") else "\n"
    prefix = "" if lines[end - 1].endswith(("\r", "\n")) else sep
    lines.insert(end, prefix + sep.join(declarations) + sep)
    updated = "".join(lines)
    if answer_lines(updated) != (start, answer + declarations):
        raise CellBindingError(_LINE_ERROR, "revision_boundary")
    return updated


def compact_line(line: str, sources: dict) -> tuple[str, dict[int, int]]:
    """Expose editable cell tokens and map author positions back to the stored line."""
    offsets = {column: column for column in draft_amounts(line)}

    def shorten(match):
        try:
            cell = NumberReference.model_validate_json(match["ref"])
            source = sources[cell.query_ref]
            col = source["columns"].index(cell.column) + 1
        except (ValueError, KeyError):
            return match[0]
        marker = "{{cell:" + source["id"] + f":{cell.row}:{col}" + "}}" + (match["unit"] or "")
        for column in offsets:
            if column > match.end():
                offsets[column] += len(marker) - len(match[0])
        return marker

    text = analysis_numbers._CITATION.sub(shorten, line)
    return text, {shown: real for real, shown in offsets.items()}


def cited_excerpt(line: str) -> dict:
    """Keep the author's words for short claims and just the cited values for long ones."""
    if not _MARK.search(line):
        return {}
    plain = _MARK.sub("", line)
    if len(plain) <= 200:
        return {"as_written": plain}
    return {"cell_values": [m["value"] for m in analysis_numbers._CITATION.finditer(line)]}


def scope_label_edit(line: str, positions: dict[int, int], sources: dict) -> bool:
    """Suggest a rewrite only. A displayed scope is never a numeric evidence cell."""
    label = re.match(r"^[ \t]*\|([^|]+)\|", line)
    if not label or not positions or any(not label.start(1) < n <= label.end(1) for n in positions.values()):
        return False
    try:
        refs = [NumberReference.model_validate_json(m[1]) for m in _MARK.finditer(line)]
    except ValueError:
        return False
    return (len({(r.query_ref, r.row) for r in refs}) == 1
            and all(r.query_ref in sources and r.period == label[1].strip() for r in refs))


def _cite_points(original: str, edits: list[str], sources=None) -> list[str]:
    _, answer = answer_lines(original)
    groups: dict[int, dict[int, str]] = {}
    for edit in edits:
        address, _, bound = edit.partition("|")
        row, sep, column = address.partition(":")
        if not sep or int(row) > len(answer):
            raise CellBindingError(_POINT_ERROR, "revision_point")
        cells = groups.setdefault(int(row), {})
        position = int(column)
        if sources:
            _, offsets = compact_line(answer[int(row)-1], sources)
            if position not in offsets:
                raise CellBindingError(_POINT_ERROR, "revision_point")
            position = offsets[position]
        if position in cells:
            raise CellBindingError(_POINT_ERROR, "revision_point")
        cells[position] = bound
    try:
        lines = [f"{row}|" + cite_draft_amounts(answer[row-1], cells) for row, cells in groups.items()]
    except AnalysisEvidenceError as exc:
        detail = " Check percentage scale." if str(exc) == "percentage_scale" else ""
        raise CellBindingError(_POINT_ERROR + detail, "revision_point_mismatch") from exc
    return lines


def _complete_report(text: str) -> bool:
    sections = re.split(r"(?m)^##[ \t]+([^\r\n]+)$", text.replace("\r\n", "\n"))
    if [h.strip() for h in sections[1::2]] != ["Question", "Answer", "Evidence"]:
        return False
    if not all(part.strip() for part in sections[2::2]) or not re.fullmatch(r"(?:#\s+[^\n]+\s*)?", sections[0]):
        return False
    if re.search(r"(?m)^(?:L?\d+(?::\d+)?|\+)\||\{\{(?:repair|revise):", text):
        return False
    try:
        answer_lines(text)
    except AnalysisEvidenceError:
        return False
    return True


def unmarked_lines(text: str) -> dict[int, list[str]]:
    """Index likely bare quantities on complete, author-visible Answer lines."""
    _, lines = answer_lines(text)
    periods = ReportPeriods("\n".join(lines))
    issues = {}
    for n, line in enumerate(lines, 1):
        if (n - 1 in periods.metric_headers or re.fullmatch(r"\s*\{\{table:[^{}]+\}\}\s*", line)
                or re.match(r"^\s*(?:Task condition|题设条件|Proposal \(unvalidated\)|建议阈值（未验证）)", line, re.I)):
            continue
        # Scopes and column positions cannot be repaired with a metric cell.
        # This filters edit suggestions only. The verifier still checks every row.
        visible = _PLACEHOLDER.sub(lambda m: " " * len(m[0]), line)
        amounts = [m for m in draft_amounts(visible).values()
                   if periods.header(n - 1, m.start()).strip().casefold() != "period"]
        if amounts:
            issues[n] = [item[0][:24] for item in amounts[:5]]
    return issues


def redraft_view(text: str, *, outside: bool = False) -> str | None:
    """Offer a full revision only with a complete visible document."""
    if len(text) > 16_384 or not _complete_report(text):
        return None
    issues = unmarked_lines(text)
    # The local review normally covers three lines. Dense paragraphs can
    # exceed that many distinct corrections even with fewer line breaks.
    dense = len(issues) > 3 or (len(issues) > 1 and sum(map(len, issues.values())) >= 6)
    return text if outside or dense else None


def replace_answer(original: str, replacement: str) -> str:
    """Replace only the visible body. Keep the author's question and evidence byte for byte."""
    start, old = answer_lines(original)
    parts = original.splitlines(keepends=True)
    body = replacement.strip().partition("\n")[2]
    evidence = re.search(r"(?m)^##[ \t]+Evidence[ \t]*\r?$", body)
    if evidence:
        # A copied suffix is harmless only when the stored section remains byte-for-byte intact.
        existing = "".join(parts[start + len(old):])
        if body[evidence.start():].splitlines() != existing.rstrip("\r\n").splitlines():
            raise CellBindingError("Answer-only revision cannot change Evidence. End before ## Evidence. "
                                   "To replace the full document include ## Question first.", "revision_format")
        body = body[:evidence.start()].rstrip("\r\n")
    if (not body.strip() or re.search(r"(?m)^#{1,2}[ \t]|\{\{(?:repair|revise):", body)
            or not re.fullmatch(r"##[ \t]+Answer", replacement.strip().splitlines()[0])):
        raise CellBindingError(_LINE_ERROR, "revision_format")
    newline = "\r\n" if parts[start-1].endswith("\r\n") else "\n"
    updated = "".join(parts[:start]) + body + newline + "".join(parts[start + len(old):])
    try:
        if answer_lines(updated) == (start, body.splitlines()):
            return updated
    except AnalysisEvidenceError:
        pass
    raise CellBindingError(_LINE_ERROR, "revision_boundary")


def validate_replacement(content: str) -> None:
    """A fragment cannot supersede an unsaved report, even if all its cells resolve."""
    try:
        answer_lines(content)
    except AnalysisEvidenceError as exc:
        raise CellBindingError(
            "Draft retained. A replacement requires a nonempty Answer section. " + _REPAIR_ERROR,
            "repair_incomplete",
        ) from exc


def _table_requested(content: str, sources: dict | None) -> bool:
    """Saved line edits cannot expand tables. Apply the same check before binding and during replay."""
    if sources is None or "{{table:" not in content:
        return False
    if content.startswith("{{revise:"):
        raise CellBindingError("Use individual cells in line edits.", "cell_format")
    return True


async def prepare_analysis(content, task, repos, artifacts, actor, latest, stats, *, editable=None,
                           allow_points=False, sources=None, pending=None):
    """Use only a prior draft with visible feedback from this task. Never edit it in place."""
    repairing = content.lstrip().startswith("{{repair:")
    stats.update(cells_requested=content.count("{{cell:"), cells_bound=0, revision_lines=0)
    if repairing:
        if not pending:
            raise CellBindingError(_REPAIR_ERROR, "repair_base")
        stats["repair_tokens"] = stats["cells_requested"]
        content = pending.repair(task.id, content, goal=getattr(task, "goal", ""))
        stats["cells_requested"] = content.count("{{cell:")
    elif pending:
        validate_replacement(content)
    if sources is not None and "{{row:" in content:
        content = expand_rows(content)
        stats["cells_requested"] = content.count("{{cell:")
    if sources is not None and re.search(r"⟦q[0-9a-f]{12}:[0-9]+:[0-9]+⟧", content):
        raise CellBindingError("Replace both the displayed number and its short marker with one cell token.")
    if editable is not None:
        content = scoped_revision(content, latest, editable)
    revision = content.startswith("{{revise:")
    if revision:
        header, *edits = content.splitlines()
        match = _REVISION.fullmatch(header)
        if not match or latest != match[1] or "{{revise:" in content[len(header):]:
            raise CellBindingError(_BASE_ERROR, "revision_base")
        point_rows = {edit.partition(":")[0] for edit in edits if ":" in edit.partition("|")[0]}
        line_rows = {edit.partition("|")[0] for edit in edits
                     if ":" not in edit.partition("|")[0] and not edit.startswith("+|")}
        if point_rows and (editable is None or not allow_points or point_rows & line_rows):
            raise CellBindingError(_POINT_ERROR, "revision_point")
        try:
            meta = await repos.artifacts.get(task.scope_id, latest)
            if meta.task_id != task.id or meta.name != "analysis":
                raise CellBindingError(_BASE_ERROR, "revision_base")
            original = (await artifacts.read(latest, actor)).content.decode("utf-8")
        except (StaleLease, ActionConflict):
            raise
        except ARCHIVE_QUERY_ERRORS as exc:
            raise CellBindingError(_BASE_ERROR, "revision_base") from exc
        stats["revision_lines"] = len(edits)
    # Expand only newly supplied text. Saved citations may contain literal template
    # syntax in a user-controlled column name or period.
    project_table = _table_requested(content, sources)
    if sources is not None and re.search(r"Task condition|题设条件", content, re.I):
        # Only transform newly authored lines, never the saved base of a patch.
        content = re.sub(r"(?im)^(\d+\|)?([ \t]*(?:Task condition|题设条件)[^\r\n]*)",
                         lambda m: (m[1] or "") + restore_task_quote(m[2], getattr(task, "goal", "")), content)
    if stats["cells_requested"] or project_table:
        initial = content.count("<!-- da-ref:")
        content = await bind_cells(content, task, repos, artifacts, sources=sources,
                                   stage=sources is not None and not revision)
        if project_table:
            stats["cells_requested"] = content.count("<!-- da-ref:") - initial
        stats["cells_bound"] = stats["cells_requested"]
    if sources and not revision and "|" in content:
        content = await _bind_preview_tables(content, task, repos, artifacts, sources)
    edited = None
    if revision:
        edits = content.splitlines()[1:]
        declarations = []
        if editable is not None:
            declarations = [edit[2:].strip() for edit in edits if edit.startswith("+|")]
            edits = [edit for edit in edits if not edit.startswith("+|")]
        if point_rows:
            points = [edit for edit in edits if ":" in edit.partition("|")[0]]
            edits = [edit for edit in edits if ":" not in edit.partition("|")[0]]
            edits.extend(_cite_points(original, points, sources))
            stats.update(revision_lines=len(edits) + len(declarations), point_citations=len(points))
        content = replace_lines(original, edits)
        if declarations:
            content = _append_declarations(content, declarations, task.goal)
        edited = {int(row) - 1 for row in line_rows}
        if not edited:
            return content
    if not re.search(r"[*_.,;:!?，。：；、)）][ \t]*<!--\s*da-ref:", content):
        return content
    try:
        start, answer = answer_lines(content)
    except AnalysisEvidenceError:
        return content  # Preserve the existing malformed-section feedback.
    lines = content.splitlines(keepends=True)
    evidence = AnalysisEvidence(task, artifacts, repos.artifacts, await repos.actions.list_for_task(task.id))
    moved = 0
    for i, line in enumerate(answer):
        if "da-ref:" not in line or (edited is not None and i not in edited):
            continue
        fixed, count = await align_draft_markers(line, evidence)
        if count:
            lines[start + i] = fixed + lines[start + i][len(line):]
            moved += count
    if moved:
        stats["markers_moved"] = moved
    return "".join(lines)


def flagged_lines(content: str, issue: str) -> dict[int, str]:
    """Select whole, numbered lines in the actual stored report, including earlier edits."""
    if not re.match(r"line \d+, column \d+:", issue):
        return {}
    try:
        _, body = answer_lines(content)
    except AnalysisEvidenceError:
        return {}
    indexes = [int(n) for n in re.findall(r"\bline ([1-9]\d{0,7}), column \d+", issue)]
    if not indexes or any(i > len(body) for i in indexes):
        return {}
    return {i: body[i - 1] for i in indexes}


def issue_kind(issue: str) -> str:
    """Never record free-form verifier messages, user fields, numbers or artifact IDs."""
    issue = issue.partition(" Also check line ")[0]
    for code in ("answer_section", "misplaced_reference", "reference_period_column", "reference_period",
                 "reference_column", "reference_row", "query_evidence_unavailable", "non_numeric_cell",
                 "period_mismatch", "unit_mismatch", "metric_mismatch", "proposal_basis", "derived_source",
                 "task_condition", "percentage_scale", "rounding_difference", "spelled_out_quantity",
                 "number_value_mismatch", "percentage_value_mismatch", "derived_statistic_value_mismatch"):
        if f"[{code}]" in issue:
            return code
    for code in ("ambiguous_cell", "no_same_period_cell", "no_matching_value"):
        if f":{code}]" in issue:
            return code
    if "Invalid da-ref" in issue:
        return "reference_fields"
    return "invalid_reference" if "[invalid_reference]" in issue else "other"


def describe_answer(content: str, goal: str = "") -> dict[str, int]:
    try:
        return draft_counts(answer_lines(content)[1], goal)
    except AnalysisEvidenceError:
        return {}


def _resolve_cell(table, index, row, col, *, full_periods=None):
    if not (0 <= col < len(table.columns) and 0 <= row < len(table.rows)):
        raise CellBindingError(_SELECTION, "cell_coordinates")
    if table.columns.count("period") != 1:
        raise CellBindingError(_SELECTION, "cell_period_schema")
    period = table.rows[row][table.columns.index("period")]
    column = table.columns[col]
    if column == "period":
        raise CellBindingError(_SELECTION, "cell_period_column",
                               detail=f"Cell token #{index}: column {col+1} is period, not a metric. ")
    if reason := period_problem(period, (full_periods or {}).get(str(row))):
        why = "missing" if reason == "cell_period_missing" else "not fully shown or too long"
        raise CellBindingError(_SELECTION, reason, detail=f"Cell token #{index}: row {row} period is {why}. ")
    cell = NumberReference(label=f"cell_{index-1}", query_ref=table.ref, column=column, row=row, period=period)
    try:
        value = table.number(cell)
    except AnalysisEvidenceError as exc:
        reason = issue_kind(str(exc))
        if reason == "reference_column":
            raise CellBindingError(_SELECTION, "cell_non_metric",
                                   detail=f"Cell token #{index}: column {col+1} is not a unique numeric field. ") from exc
        if reason != "non_numeric_cell":
            raise
        raise CellBindingError(
            "The selected cell is missing or non-finite, not zero. State the gap or cite a supported value.",
            "cell_non_numeric",
        ) from exc
    if len(value) > 40 or not re.fullmatch(r"[+−0-9eE.,-]+", value):
        raise CellBindingError(_SELECTION, "cell_value")
    # A column name or period may contain an HTML comment delimiter.
    citation = json.dumps(cell.model_dump(), ensure_ascii=True, separators=(",", ":"))
    citation = citation.replace("<", r"\u003c").replace(">", r"\u003e").replace("|", r"\u007c")
    return cell, value, "<!-- da-ref: " + citation + " -->"


def _context_errors(expanded, resolved):
    periods = ReportPeriods(expanded)
    lines = expanded.splitlines(keepends=True)
    row = base = 0
    for index, offset, length, cell, table in resolved:
        while base + len(lines[row]) <= offset:
            base += len(lines[row])
            row += 1
        line, start = lines[row], offset - base
        try:
            analysis_numbers.check_cell_context(line, start, start + length, cell, table,
                                                header=periods.header(row, start))
        except AnalysisEvidenceError as exc:
            detail = ""
            if isinstance(exc, NamedMetricMismatch):
                # Only positions from the same public query. Do not echo source text or suggest a value.
                labels = [str(i) for i, name in enumerate(table.columns, 1) if name in exc.names]
                if 0 < len(labels) <= 4:
                    detail = f"Text matched column(s) {', '.join(labels)}. Check whether it names the group or the measure."
            yield index, CellBindingError(_SELECTION, "cell_" + issue_kind(str(exc)), detail=detail)


async def _bind_preview_tables(content, task, repos, artifacts, sources):
    """Prove an entire plain table row by its scope and exact metric names before comparing values."""
    try:
        start, body = answer_lines(content)
    except AnalysisEvidenceError:
        return content
    lines = content.splitlines(keepends=True)
    periods = ReportPeriods("\n".join(body))
    evidence = None
    count = content.count("<!-- da-ref:")
    for i, row in periods.rows.items():
        headers = [name.strip() for name in row.headers]
        if (len(headers) < 2 or headers[0].casefold() != "period" or len(set(headers)) != len(headers)
                or count + len(headers) - 1 > 128 or "da-ref:" in body[i]):
            continue
        cells = [body[i][a:b].strip() for a, b in row.cells]
        if not cells[0] or not all(re.fullmatch(analysis_numbers._AMOUNT, v) for v in cells[1:]):
            continue
        if evidence is None:
            evidence = AnalysisEvidence(task, artifacts, repos.artifacts, await repos.actions.list_for_task(task.id))
            receipts = await evidence.receipts("data.query")
        choices = []
        for ref, source in sources.items():
            if ref not in receipts or any(source["columns"].count(name) != 1 for name in headers[1:]):
                continue
            try:
                table = await evidence.table(ref)
            except (StaleLease, ActionConflict):
                raise
            except ARCHIVE_QUERY_ERRORS:
                return content
            indexes = [table.columns.index(name) for name in headers[1:]]
            if not all(name != "period" and name in table.record.series_numeric_columns for name in headers[1:]):
                continue
            pos = table.columns.index("period")
            limit = receipts[ref][1].data.get("citation_rows", 0)
            for n, values in enumerate(table.rows[:limit]):
                if values[pos] == cells[0]:
                    choices.append((table, n, indexes))
        if len(choices) != 1:
            continue
        table, n, indexes = choices[0]
        try:
            bindings = {}
            for j, col in enumerate(indexes, 1):
                # Bare scope text is not authority for a truncated preview.
                _, value, marker = _resolve_cell(table, count+j, n, col)
                a, b = row.cells[j]
                position = body[i].index(cells[j], a, b) + 1
                bindings[position] = value + marker
            fixed = cite_draft_amounts(body[i], bindings)
        except (AnalysisEvidenceError, CellBindingError):
            continue  # Leave the entire row unchanged for the regular checker.
        count += len(bindings)
        lines[start+i] = fixed + lines[start+i][len(body[i]):]
    return "".join(lines)


async def bind_cells(content: str, task: Task, repos: Repositories, artifacts: ArtifactStore, *,
                     sources=None, stage=False) -> str:
    evidence = AnalysisEvidence(task, artifacts, repos.artifacts, await repos.actions.list_for_task(task.id))
    try:
        receipts = await evidence.receipts("data.query")
    except (StaleLease, ActionConflict):
        raise
    except ARCHIVE_QUERY_ERRORS as exc:
        raise CellBindingError(_SELECTION, "cell_evidence") from exc
    return await expand_cells(content, task, evidence, receipts, sources=sources, stage=stage)


def _repeated_scope_note(table):
    if table.columns.count("period") != 1:
        return
    index = table.columns.index("period")
    labels = [row[index] for row in table.rows]
    if len(set(labels)) < len(labels):
        for n, label in enumerate(labels):
            if not any(m[0] == label and analysis_numbers._period(m)[0]
                       for m in analysis_numbers._calendar_matches(label)):
                return (f"Repeated period. Row {n} (0-based) lacks a date with year. Use unique scope labels, "
                        "or a real date AS period and one text key with unique pairs.")


async def table_offer(task, repos, artifacts, ref, source, *, selected=None):
    """Only advertise a complete projection that passes the regular numeric checker in isolation."""
    evidence = AnalysisEvidence(task, artifacts, repos.artifacts, await repos.actions.list_for_task(task.id))
    suffix = ":" + ",".join(map(str, selected)) if selected else ""
    token = "{{table:" + source["id"] + suffix + "}}"
    expanded = ""
    try:
        receipts = await evidence.receipts("data.query")
        try:
            expanded = await expand_cells(token, task, evidence, receipts, sources={ref: source}, stage=True)
        except CellBindingError as exc:
            if exc.code == "cell_preview":
                if note := _repeated_scope_note(await evidence.table(ref)):
                    source["table_note"] = note
            raise
        if await analysis_numbers.verify_numbers(evidence, expanded) == [ref]:
            return token
    except AnalysisEvidenceError as exc:
        # Only the leading period field in a generated table. Never echo evidence or validator text.
        at = re.match(r"line (\d{1,5}), column (\d{1,5}): \[uncited_number:[a-z_]+\]", str(exc))
        if at and expanded.startswith("| period |"):
            row, col = int(at[1]) - 3, int(at[2]) - 1
            lines = expanded.splitlines()[2:]
            if 0 <= row < len(lines) and 2 <= col < lines[row].find(" | ", 2):
                source["table_note"] = (
                    f"Row {row} (0-based) has an uncited number in period. Separate the scope from "
                    "numeric claims and cite those from verified cells, or query a supported scope.")
    except (StaleLease, ActionConflict):
        raise
    except CellBindingError as exc:
        # Expose only positions from this verified preview, never raw cell contents.
        if exc.pending and not exc.pending.table_issue:
            columns = {int(cell[3]) for item in exc.pending.problems()
                       if item["code"] == "cell_unit_mismatch"
                       and (cell := _CELL.fullmatch(item.get("attempted", "")))}
            if columns:
                source["unit_conflicts"] = sorted(columns)
    except ARCHIVE_QUERY_ERRORS:
        pass  # Keep individual cell references available. The final check still runs.
    return None


async def _preview_tables(content, task, evidence, receipts, sources):
    """Expand ordinary tables and retain each keyed table as one indivisible block."""
    matches = list(_TABLE_LINE.finditer(content))
    keyed = []
    if content.count("{{table:") > 8:
        raise CellBindingError("Use at most eight table blocks.", "cell_preview")
    # A failed table does not yet have expanded row numbers. Refer to the
    # author's original lines, the same coordinates accepted by PendingReport.
    try:
        start_line, body = answer_lines(content)
    except AnalysisEvidenceError:
        start_line, body = 0, []

    def location(offset):
        n = content.count("\n", 0, offset) + 1
        return f"Answer L{n-start_line}" if start_line < n <= start_line+len(body) else f"document line {n}"

    standalone = {m.start(1) - len("{{table:") for m in matches}
    issues = [f"{location(m.start())}: malformed or inline table. Put the offered token alone on a line "
              "or use cells in prose." for m in re.finditer(r"\{\{table:", content) if m.start() not in standalone]
    if issues:  # Also price recognizable inline projections. The draft still fails.
        matches = list(re.finditer(_TABLE, content))
    explicit = content.count("{{cell:")
    chunks, start, count = [], 0, explicit
    costs = []
    hints = []
    for block, match in enumerate(matches, 1):
        where = location(match.start())
        refs = [r for r in sources if match[1] in (r, query_alias(task.id, r))]
        if len(refs) != 1 or refs[0] not in receipts:
            issues.append(f"{where}: no bindable preview for this ID. Use a listed source or state the gap.")
            continue
        ref, = refs
        table = await evidence.table(ref)
        limit = (receipts[ref][1].data or {}).get("citation_rows", 0)
        columns = table.columns
        if (not limit or len(table.rows) != limit or table.record.row_count != limit
                or table.record.row_count_capped or columns.count("period") != 1
                or len(columns) != len(set(columns)) or len(columns) < 2):
            issues.append(f"{where}: need a complete preview with a unique period column.")
            continue
        pos = columns.index("period")
        labels = [row[pos] for row in table.rows]
        repeated = len(set(labels)) != limit
        metrics = [j for j in range(len(columns)) if j != pos]
        if repeated:
            metrics = [j for j in metrics if columns[j] in table.record.series_numeric_columns]
        redundant = False
        if match[2]:
            selected = [int(i)-1 for i in match[2].split(",")]
            if len(set(selected)) != len(selected) or not set(selected).issubset(metrics):
                issues.append(f"{where}: choose distinct numeric columns. Period is included automatically.")
                # Never accept the original. Check whether removing only automatic keys
                # would render the exact measurements in the author's order.
                if len(set(selected)) != len(selected) or max(selected) >= len(columns):
                    continue
                selected = [j for j in selected if j in metrics]
                if not selected:
                    continue
                if not repeated:
                    offer = re.fullmatch(_TABLE, sources[ref].get("table") or "")
                    if not offer or offer[1] != query_alias(task.id, ref):
                        continue
                    offered = [int(i)-1 for i in offer[2].split(",")] if offer[2] else metrics
                    if selected != offered:
                        continue
                    hints.append(f"{where}: period is automatic. For the same measures use {offer[0]}.")
                redundant = True
            metrics = selected
        if any(columns[j] not in table.record.series_numeric_columns
               or not re.fullmatch(r"[^\W\d][\w ]{0,63}", columns[j]) for j in metrics):
            issues.append(f"{where}: query {match[1]} is not an eligible numeric table. Select numeric columns.")
            continue
        count += limit * len(metrics)
        costs.append(f"{where} ({limit} rows × {len(metrics)} columns) adds {limit * len(metrics)} cells")
        if count > 128 or (redundant and not repeated):
            continue
        if repeated:
            try:
                lines = analysis_numbers.projected_table(table, [columns[j] for j in metrics], block)
                projected = "\n".join(lines)
                await analysis_numbers.verify_numbers(evidence, projected)
            except AnalysisEvidenceError:
                issues.append(f"{where}: use unique plain periods, or a date or grouped band with one visible text key. "
                              "Otherwise use individual cells.")
                continue
            if redundant:
                token = "{{table:" + match[1] + ":" + ",".join(str(j+1) for j in metrics) + "}}"
                hints.append(f"{where}: period and text key are automatic. For the same measures use {token}.")
                continue
            # Keep the token in a pending draft. A repair must recheck the source and pay all cells again.
            keyed.append(projected)
            continue
        if any(not re.fullmatch(r"[\w .:+/()\-−–]{1,128}", s) for s in labels) and not table.grouped_bands:
            issues.append(f"{where}: query {match[1]} needs unique plain period labels. Use individual cells.")
            continue
        lines = ["| period | " + " | ".join(columns[j] for j in metrics) + " |", "|---" * (1 + len(metrics)) + "|"]
        for n, label in enumerate(labels):
            # A blank numeric field is not zero. Only project genuine empty
            # fields as gaps; nonfinite and malformed values still fail binding.
            cells = ["{{cell:" + match[1] + f":{n}:{j+1}" + "}}" if table.rows[n][j] != "" else "—"
                     for j in metrics]
            if all(cell == "—" for cell in cells):
                issues.append(f"{where}: selected columns leave an empty row. Use individual cells.")
                break
            lines.append("| " + label + " | " + " | ".join(cells) + " |")
        chunks.extend((content[start:match.start()], "\n".join(lines)))
        start = match.end()
    if issues or count > 128:
        if len(hints) == len(issues) and count <= 128:
            issues = hints
        requested = count if len(costs) == content.count("{{table:") else None
        if count > 128:
            issues.append(f"{explicit} individual cells plus " + ", ".join(costs)
                          + f", reaching {count} of 128 allowed. Remove at least {count - 128} cells. "
                          "Use {{table:id:col1,col2}} to select fewer numeric columns. Period is automatic.")
        raise CellBindingError(" ".join(issues), "cell_preview", requested=requested)
    return "".join([*chunks, content[start:]]), keyed


def _declaration_issues(expanded: str, goal: str) -> dict[int, str]:
    """If binding failed elsewhere, show invalid declarations in the same edit."""
    try:
        _, body = answer_lines(expanded)
    except AnalysisEvidenceError:
        return {}
    problems = {}
    for number, line in enumerate(body, 1):
        try:
            if not is_task_condition(line, goal):
                proposal_span(line, analysis_numbers._CITATION, analysis_numbers._NUMBER)
        except AnalysisEvidenceError as exc:
            problems[number] = issue_kind(str(exc))
            if len(problems) == 4:
                break
    return problems


async def expand_cells(content, task, evidence, receipts, *, sources=None, stage=False) -> str:
    """Resolve author-selected cells identically on live and offline evidence."""
    authored = ""
    keyed = []
    table_error = None
    if _table_requested(content, sources):
        authored = content
        try:
            content, keyed = await _preview_tables(content, task, evidence, receipts, sources)
        except CellBindingError as exc:
            if not stage or content.count("{{cell:") > 128:
                raise
            # Keep original line numbers and check independent prose before returning the refusal.
            table_error = exc
        except (StaleLease, ActionConflict):
            raise
        except ARCHIVE_QUERY_ERRORS as exc:
            raise CellBindingError(_SELECTION, "cell_evidence") from exc
    count = content.count("{{cell:")
    if count > 128:
        raise CellBindingError("Use at most 128 cell references per draft.")
    matches = list(_TOKEN.finditer(content))
    if len(matches) != count:
        index = next(i for i, opening in enumerate(re.finditer(r"\{\{cell:", content), 1)
                     if not _TOKEN.match(content, opening.start()))
        raise CellBindingError(f"Cell token #{index}: check braces and line breaks. " + _FORMAT)
    chunks, start, offset = [], 0, 0
    resolved, errors = [], {}
    for index, token in enumerate(matches, 1):
        prefix = content[start:token.start()]
        chunks.append(prefix)
        offset += len(prefix)
        start = token.end()
        try:
            match = _CELL.fullmatch(token[0])
            if not match:
                raise CellBindingError(f"Cell token #{index}: " + _FORMAT)
            ref, row_text, col_text = match.groups()
            if ref.startswith("q"):
                refs = [key for key in sources or () if query_alias(task.id, key) == ref]
                if len(refs) != 1:
                    raise CellBindingError(_SELECTION, "cell_receipt")
                ref = refs[0]
            row, col = int(row_text), int(col_text) - 1
            if ref not in receipts:
                raise CellBindingError(_SELECTION, "cell_receipt")
            limit = (receipts[ref][1].data or {}).get("citation_rows", 0)
            if row >= limit:
                reason = f"available rows are 0-{limit-1}" if limit else "this query has no bindable preview"
                raise CellBindingError(_SELECTION, "cell_preview", detail=f"Cell token #{index}: {reason}. ")
            if sources is not None and ref not in sources:
                raise CellBindingError(_SELECTION, "cell_receipt")
            table = await evidence.table(ref)
            periods = visible_periods(receipts[ref][1])
            if sources is not None and sources[ref].get("full_periods") != periods:
                periods = {}
            cell, value, marker = _resolve_cell(table, index, row, col, full_periods=periods)
            resolved.append((index, offset, len(value), cell, table))
            replacement = value + marker
        except (StaleLease, ActionConflict):
            raise
        except (CellBindingError, *ARCHIVE_QUERY_ERRORS) as exc:
            errors[index] = exc if isinstance(exc, CellBindingError) else CellBindingError(_SELECTION, "cell_evidence")
            replacement = " "
        chunks.append(replacement)
        offset += len(replacement)
    expanded = "".join([*chunks, content[start:]])
    if stage:
        errors.update(_context_errors(expanded, resolved))
    if errors or table_error:
        first = table_error or errors[min(errors)]
        if stage or (first.code == "cell_preview" and _complete_report(content)):
            failures = {i: errors[i].code for i in sorted(errors)}
            pending = PendingReport(task.id, secrets.token_hex(8), content, failures, str(table_error or ""),
                                    authored=authored if not table_error else "",
                                    metric_hints={i: e.detail for i, e in errors.items()
                                                  if e.code == "cell_metric_mismatch" and e.detail},
                                    declaration_issues=_declaration_issues(expanded, getattr(task, "goal", "")))
            if not table_error or any("{{table:" in line for line in pending.repair_lines().values()):
                first.pending = pending
        raise first
    if keyed:
        blocks = iter(keyed)

        def separate(match):
            prior = expanded[:match.start()].rsplit("\n", 2)[-2] if match.start() else ""
            following = re.split(r"\r?\n", expanded[match.end():])[1:]
            block = next(blocks)
            if analysis_numbers.markdown_content(prior) and not re.fullmatch(r"\s*##\s+Answer\s*", prior, re.I):
                block = "\n" + block
            if following and analysis_numbers.markdown_content(following[0]):
                # Do not detach an extra row from its header and silently treat it as prose.
                tail = iter(following)
                row = next((s for s in tail if s.strip() or not analysis_numbers.markdown_content(s)), "")
                if "|" in row and not re.fullmatch(r"[ |:\t-]+", next(tail, "")):
                    raise CellBindingError("Keep extra rows out of the projected table.", "cell_preview")
                if not _TABLE_LINE.fullmatch(following[0]):
                    block += "\n"
            return block

        return _TABLE_LINE.sub(separate, expanded)
    return expanded
