"""Bounded discovery for one already authorized project directory."""

import codecs
from collections import deque
import csv
from dataclasses import dataclass
from datetime import datetime, timezone
import os
from pathlib import Path
import re
import stat

from .device_workspace import (
    MAX_DEPTH, MAX_ENTRIES, MAX_FILES, MAX_PATH_BYTES, _HIDDEN, _REDIRECTED, _SENSITIVE, _Budget,
    WorkspaceReadError, _file_is_named, _matches, _terms, _tree, _visible_name, workspace_contains_credential,
)


HEADER_BYTES = 8 * 1024
TEXT_BYTES = 64 * 1024
MAX_RESULTS = 20
_MAX_REPORTED_PATHS = 6
_MAX_COLUMNS = 20
_DELIMITERS = {".csv": ",", ".tsv": "\t"}
_TEXT = {".txt", ".md"}
_FORMATS = _DELIMITERS.keys() | _TEXT | {".xlsx", ".parquet"}
_YEAR_MONTH = re.compile(r"(?<!\d)(20\d{2})[-_./ 年]?(0?[1-9]|1[0-2])月?(?!\d)")
_MONTH_ONLY = re.compile(r"(?<!\d)([1-9]|0[1-9]|1[0-2])月")
_WRITTEN_MONTH = re.compile(r"(十[一二]?|[一二三四五六七八九])月")
_MONTH_NAMES = ("一", "二", "三", "四", "五", "六", "七", "八", "九", "十", "十一", "十二")
_ARCHIVE = re.compile(r"归档|历史|旧版|备份|(?:^|[_. -])(archive|backup|old)(?:$|[_. -])", re.I)


def _numeric_months(value):
    return _WRITTEN_MONTH.sub(lambda match: f"{_MONTH_NAMES.index(match[1]) + 1}月", value)


def _months(value):
    value = _numeric_months(value)
    month_set = {f"{match[1]}-{int(match[2]):02d}" for match in _YEAR_MONTH.finditer(value)}
    month_set.update(f"{int(match[1]):02d}" for match in _MONTH_ONLY.finditer(_YEAR_MONTH.sub(" ", value)))
    return sorted(month_set)


def _matches_month(candidate, requested):
    return candidate == requested or len(requested) == 2 and candidate.endswith("-" + requested)


def _valid(parts):
    relative = "/".join(parts)
    return (all(_visible_name(part) for part in parts) and len(relative.encode("utf-8")) <= MAX_PATH_BYTES
            and not workspace_contains_credential(relative, "", ""))


@dataclass(frozen=True)
class _File:
    parts: tuple[str, ...]
    size: int
    modified: float

    @property
    def path(self):
        return "/".join(self.parts)

    @property
    def suffix(self):
        return Path(self.parts[-1]).suffix.casefold()

    def view(self):
        return {
            "path": self.path, "format": self.suffix[1:], "size_bytes": self.size,
            "modified_at": datetime.fromtimestamp(self.modified, timezone.utc).isoformat(),
            "months": _months(self.path), "archived": any(_ARCHIVE.search(part) for part in self.parts),
        }


class _Coverage:
    def __init__(self):
        self.reasons = {}
        self.checked = 0
        self.outside_months = 0

    def mark(self, code, parts=(), *, count=1):
        item = self.reasons.setdefault(code, {"code": code, "count": 0, "paths": []})
        item["count"] += count
        if parts and len(item["paths"]) < _MAX_REPORTED_PATHS:
            item["paths"].append("/".join(parts))


def _catalog(tree, budget, exclusions, coverage):
    directories = deque([()])
    files = []
    while directories:
        parent = directories.popleft()
        children = []
        try:
            with tree.directory(parent) as opened, os.scandir(opened) as entries:
                for entry in entries:
                    if budget.entries >= MAX_ENTRIES:
                        coverage.mark("entry_limit", parent)
                        return files
                    try:
                        budget.visit()
                    except WorkspaceReadError:
                        coverage.mark("time_limit", parent)
                        return files
                    parts = (*parent, entry.name)
                    if not _valid(parts):
                        coverage.mark("hidden_or_protected")
                        continue
                    exclusion = tuple(part.casefold() for part in parts) if os.name == "nt" else parts
                    if exclusion in exclusions:
                        coverage.mark("excluded", parts)
                        continue
                    try:
                        info = entry.stat(follow_symlinks=False)
                        # Windows DirEntry does not provide the file link count.
                        if os.name == "nt" and stat.S_ISREG(info.st_mode) and info.st_nlink == 0:
                            info = os.stat(entry.path, follow_symlinks=False)
                    except OSError:
                        coverage.mark("unreadable", parts)
                        continue
                    if getattr(info, "st_file_attributes", 0) & (_HIDDEN | _REDIRECTED):
                        coverage.mark("hidden_or_protected")
                    elif stat.S_ISDIR(info.st_mode):
                        if len(parts) <= MAX_DEPTH:
                            children.append(parts)
                        else:
                            coverage.mark("depth_limit", parts)
                    elif stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
                        record = _File(parts, info.st_size, info.st_mtime)
                        if record.suffix in _FORMATS:
                            files.append(record)
                        else:
                            coverage.mark("unsupported_format")
                    else:
                        coverage.mark("unsafe_entry")
        except OSError:
            if not parent:
                raise
            coverage.mark("unreadable", parent)
        directories.extend(sorted(children))
    return files


def _decode(data, truncated):
    try:
        return codecs.getincrementaldecoder("utf-8-sig")().decode(data, final=not truncated)
    except UnicodeDecodeError:
        return None


def _headers(text, suffix, truncated):
    # One complete physical line prevents quoting errors from ever treating
    # later data rows as column names.
    boundary = re.search(r"\r\n|[\r\n]", text)
    if not boundary and truncated:
        return None
    line = text[:boundary.start()] if boundary else text
    try:
        cells = next(csv.reader([line], delimiter=_DELIMITERS[suffix], strict=True))
    except csv.Error:
        return None
    if not cells:
        return None
    columns = []
    for cell in cells[:_MAX_COLUMNS]:
        clean = cell.strip()
        normalized = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", clean)
        if (not clean or len(clean) > 64 or not clean.isprintable() or _SENSITIVE.search(normalized)
                or "密钥" in clean or "凭据" in clean or "密码" in clean):
            columns.append("（已隐藏）")
        else:
            columns.append(clean)
    return columns, len(cells)


def _inspect(tree, record, budget, coverage, *, terms=None):
    kind = record.suffix
    view = record.view() | {"sample": "metadata", "headers": [], "column_count": None, "matching_lines": []}
    if kind not in _DELIMITERS and kind not in _TEXT:
        coverage.mark("metadata_only", record.parts)
        return view, 0
    limit = min(record.size, HEADER_BYTES if kind in _DELIMITERS else TEXT_BYTES)
    if limit > budget.remaining:
        coverage.mark("byte_limit", record.parts)
        return view, 0
    try:
        reviewed = tree.read(record.parts, budget, max_bytes=limit, with_version=True, prefix=True)
    except OSError:
        reviewed = None
    if reviewed is None:
        coverage.mark("unreadable", record.parts)
        return view, 0
    raw, version = reviewed
    coverage.checked += 1
    truncated = record.size > limit or len(raw) < record.size
    text = _decode(raw, truncated)
    if text is None or "\0" in text:
        coverage.mark("unreadable", record.parts)
        return view, 0
    if workspace_contains_credential(record.path, text, ""):
        coverage.mark("protected_content")
        return None, 0
    view |= {"sample": "header" if kind in _DELIMITERS else "text_prefix", "local_version": version}
    if kind in _DELIMITERS:
        fields = _headers(text, kind, truncated)
        if fields is None:
            coverage.mark("header_unavailable", record.parts)
            return view | {"sample": "metadata"}, 0
        view["headers"], view["column_count"] = fields
        return view, sum(weight for key, weight in (terms or {}).items()
                         if any(key in name.casefold() for name in view["headers"]))
    if truncated:
        coverage.mark("text_prefix_only", record.parts)
    if terms:
        # The relevance matcher emits snippets for other flows. Discovery keeps
        # only the line numbers and weighted matches on the local device.
        hits = _matches(text.encode("utf-8"), record.path, terms, False, budget)
        view["matching_lines"] = sorted({part["start_line"] for _, part in hits})
        return view, max((weight for weight, _ in hits), default=0)
    return view, 0


def discover(root, *, expected_root, question, months, exclude):
    """Find a shortlist without writing files or releasing text to another service."""
    coverage = _Coverage()
    budget = _Budget()
    requested = sorted(set(months or _months(question)))
    exclusions = {tuple((path.casefold() if os.name == "nt" else path).split("/")) for path in exclude}
    question = question.casefold()
    terms = _terms(_MONTH_ONLY.sub(" ", _YEAR_MONTH.sub(" ", _numeric_months(question))))
    metadata = []
    matches = []
    samples = 0
    with _tree(root) as tree:
        if tree.identity != expected_root:
            raise WorkspaceReadError("The confirmed workspace directory has changed.")
        for record in _catalog(tree, budget, exclusions, coverage):
            view = record.view()
            month_hits = {choice for choice in requested if any(_matches_month(month, choice) for month in view["months"])}
            if requested and view["months"] and not month_hits:
                coverage.outside_months += 1
                continue
            named = _file_is_named(record.parts, question) or any(word in record.path.casefold() for word in terms)
            score = 32 * named + 16 * len(month_hits) - (12 if view["archived"] and not _ARCHIVE.search(question) else 0)
            metadata.append((score, record, view, named, month_hits))
        metadata.sort(key=lambda item: (-item[0], item[1].path.casefold(), item[1].path))
        time_exhausted = False
        for index, (score, record, view, named, month_hits) in enumerate(metadata):
            reasons = (["name"] if named else []) + (["month"] if month_hits else [])
            relevance = 0
            if not time_exhausted and samples < MAX_FILES:
                samples += record.suffix in _DELIMITERS or record.suffix in _TEXT
                try:
                    budget.check_time()
                    view, relevance = _inspect(tree, record, budget, coverage, terms=terms)
                except WorkspaceReadError:
                    coverage.mark("time_limit", record.parts, count=len(metadata) - index)
                    time_exhausted = True
                if view is None:
                    continue
            elif not time_exhausted:
                coverage.mark("sample_limit", record.parts)
            if relevance:
                reasons.append("header" if record.suffix in _DELIMITERS else "text")
            if reasons and (not terms or named or relevance):
                matches.append((score + relevance, {
                    "sample": "metadata", "headers": [], "column_count": None, "matching_lines": [],
                } | view | {"reasons": reasons}, month_hits))
        tree.verify_root()
    matches.sort(key=lambda item: (-item[0], item[1]["path"].casefold(), item[1]["path"]))
    shown = matches[:MAX_RESULTS]
    if len(matches) > len(shown):
        coverage.mark("result_limit", count=len(matches) - len(shown))
    found_months = set().union(*(month_hits for _, _, month_hits in shown))
    return {"candidates": [view for _, view, _ in shown], "requested_months": requested,
            "missing_months": [month for month in requested if month not in found_months],
            "coverage": {"examined_entries": min(budget.entries, MAX_ENTRIES), "sampled_files": coverage.checked,
                         "other_months": coverage.outside_months, "omissions": list(coverage.reasons.values())}}


def inspect_selected(root, *, expected_root, path):
    """Inspect a user-supplied file without enumerating any sibling entries."""
    parts = tuple(path.split("/"))
    if not _valid(parts) or Path(parts[-1]).suffix.casefold() not in _FORMATS:
        raise WorkspaceReadError("Select a supported visible workspace file.")
    with _tree(root) as tree:
        if tree.identity != expected_root:
            raise WorkspaceReadError("The confirmed workspace directory has changed.")
        with tree.directory(parts[:-1]) as directory:
            info = (os.stat(parts[-1], dir_fd=directory, follow_symlinks=False) if isinstance(directory, int)
                    else os.stat(Path(directory) / parts[-1], follow_symlinks=False))
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                or getattr(info, "st_file_attributes", 0) & (_HIDDEN | _REDIRECTED)):
            raise WorkspaceReadError("The selected file is unavailable.")
        coverage = _Coverage()
        view, _ = _inspect(tree, _File(parts, info.st_size, info.st_mtime), _Budget(), coverage)
        if view is None or "unreadable" in coverage.reasons:
            raise WorkspaceReadError("The selected file is unavailable.")
        tree.verify_root()
    return view | {"omissions": list(coverage.reasons.values())}
