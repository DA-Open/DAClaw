"""Validate an answer's time frame and the two distinct sources of numeric evidence."""
from __future__ import annotations

import re
from dataclasses import dataclass, field

from pydantic import BaseModel, Field

from ...contracts import CheckResult, CheckSpec, MemoryKind, MemoryRecord, VerificationStatus
from ...personal.analysis_types import BaselineBody
from ...personal.memory_lookup import ANALYSIS_V5, MEMORY_REF_PATTERN, MainMemoryLookup
from . import query_evidence, successful_tool_results
from .analysis_artifacts import RENDER_ERRORS, _failed, _reader, report_numbers
from .analysis_evidence import AnalysisEvidence, AnalysisEvidenceError, NumberReference, decimal
from .analysis_numbers import (
    _CITATION, _COMMENT, _NON_AMOUNT, _NUMBER, _NUMBER_TEXT, _PERIOD, _PLACEHOLDER,
    _has_spelled_out_quantity, _matches_period, _period_near, fill_numbers, verify_numbers,
)

_CURRENT_TIME = r"现在|当前|最新|现时|目前|如今|本次数据|本轮数据|新版本|\b(?:now|current|latest|today)\b"
_RECALCULATE = r"重新(?:算|计算)|重算|\b(?:recomput(?:e|ing)|recalculat(?:e|ing))\b"
_CURRENT = re.compile(rf"{_CURRENT_TIME}|{_RECALCULATE}", re.I)
_CURRENT_LINE = re.compile(rf"{_CURRENT.pattern}|本次|本轮|这次", re.I)
_PAST = re.compile(
    r"(?:上次|上回|之前|此前|旧版|先前)[^，。,.;！？!?\n]{0,12}?(?:报告|档案|分析|结果|数据|数值|多少)"
    r"|历史(?:报告|档案|分析|结果|数据|值)|当时|那份(?:报告|分析)"
    r"|\b(?:historical|archived|previous|last report|as of)(?: (?:report|analysis|result|value|data))?\b",
    re.I,
)
_PAST_RULE = re.compile(
    rf"(?:{_PAST.pattern})(?:[里内中]|(?:所)?记录的|采用的|的|计算|['’]s|\s+){{0,5}}"
    r"(?:口径|规则|定义|公式|算法|方法|标准|method|definition|formula|rule)",
    re.I,
)
_NEGATION = (
    r"(?:不要|不需要|无须|无需|不必|不用|别|不再|而非|而不是|不是|不看|不问|不查)"
    r"(?:再|进行|求|算|看|问|查|统计|给出|回算|和|跟|用|[ \t]){0,5}"
    r"|\b(?:without|do not|don't|not)\s+(?:using\s+|showing\s+|the\s+)?"
)
_NEGATED_SIDE = re.compile(
    rf"(?:{_NEGATION})(?:(?:{_RECALCULATE})(?:[ \t]*(?:{_CURRENT_TIME}))?"
    rf"|(?:{_CURRENT_TIME})|(?:{_PAST.pattern}))",
    re.I,
)
_PAST_COMPARISON = re.compile(
    rf"(?:与|和|跟)(?:{_PAST.pattern})[^，。,.;！？!?\n]{{0,10}}?(?:相比|相较|比较|对比)"
    rf"|\b(?:compared\s+with|compared\s+to|versus)\s+(?:the\s+)?(?:{_PAST.pattern})",
    re.I,
)
_ARCHIVED_DATE = re.compile(r"(?:归档(?:于|日期|时间)?|\barchived(?: on| at)?)[ \t:：]*(\d{4}-\d{2}-\d{2})(?!\d)", re.I)
_HISTORY_LINE = re.compile(r"当时|历史|此前|上次|旧版|过去|\b(?:historical|previous|archived|as of|then)\b", re.I)
_HISTORY = re.compile(
    rf"(?<![\d.])(?P<value>{_NUMBER_TEXT})[ \t]*<!--\s*da-history:\s*(?P<ref>\{{[^\r\n]*?\}})\s*-->"
)


def required_time_intent(goal: str) -> str:
    """An ambiguous question requires current evidence. The model cannot opt out."""
    # An old calculation rule can be an input to a fresh calculation. It does
    # not request an old value. A negated operation likewise supplies no side.
    requested = _PAST_RULE.sub(" ", _NEGATED_SIDE.sub(" ", goal))
    if not _PAST.search(requested):
        return "recompute"
    if _CURRENT.search(requested) or _PAST_COMPARISON.search(requested):
        return "compare"
    return "historical"


class HistoricalReference(BaseModel, extra="forbid"):
    memory_ref: str = Field(pattern=MEMORY_REF_PATTERN)
    query_ref: str = Field(min_length=1)
    column: str = Field(min_length=1)
    row: int = Field(ge=0, strict=True)
    period: str = Field(min_length=1)


@dataclass
class HistoricalText:
    visible: str
    current: str
    sources: list[str] = field(default_factory=list)


@dataclass
class HistoricalNumbers:
    """Historical citation resolver for one operation on a single task."""
    lookup: MainMemoryLookup
    evidence: AnalysisEvidence
    allowed_refs: frozenset[str]
    archives: dict[str, tuple[MemoryRecord, BaselineBody]] = field(default_factory=dict)
    archived_evidence: dict[str, AnalysisEvidence] = field(default_factory=dict)

    @classmethod
    async def for_task(cls, lookup, evidence, command_refs=()):
        receipts = await successful_tool_results(
            evidence.actions, evidence.artifacts, evidence.actor, evidence.task.id, "memory.read",
        )
        names = frozenset(
            receipt.data["ref"] for _, receipt in receipts
            if receipt.data and isinstance(receipt.data.get("ref"), str)
        )
        if command_refs is None:
            return cls(lookup, evidence, names)
        if not set(command_refs).issubset(names):
            raise AnalysisEvidenceError("each memory reference needs a successful read on this task")
        return cls(lookup, evidence, frozenset(command_refs))

    async def archive(self, ref: str) -> tuple[MemoryRecord, BaselineBody]:
        if ref not in self.allowed_refs:
            raise AnalysisEvidenceError("historical references must identify a read archive cited by this result")
        if ref not in self.archives:
            record = await self.lookup.resolve(self.evidence.task, ref)
            if record.kind is not MemoryKind.ANALYSIS:
                raise AnalysisEvidenceError("a historical number needs an analysis archive")
            archive = BaselineBody.model_validate_json(await self.lookup.contents(self.evidence.task, record))
            if record.source_ref != f"task:{archive.task_id}" or not archive.sources:
                raise AnalysisEvidenceError("archive evidence has no verified source lineage")
            self.archives[ref] = record, archive
        return self.archives[ref]

    async def _cell(self, citation: HistoricalReference, displayed: str) -> str:
        record, archive = await self.archive(citation.memory_ref)
        queries = [query for query in archive.queries if query.query_ref == citation.query_ref]
        if len(queries) != 1:
            raise AnalysisEvidenceError("historical query reference does not identify an archived query")
        query = queries[0]
        archived_citations = [NumberReference.model_validate_json(match["ref"])
                              for match in _CITATION.finditer(archive.answer)]
        if archived_citations and not any(
            (old.query_ref, old.column, old.row, old.period)
            == (citation.query_ref, citation.column, citation.row, citation.period)
            for old in archived_citations
        ):
            raise AnalysisEvidenceError("the cited metric and period are not the archived answer's cited cell")
        if (citation.row >= len(query.values) or query.columns.count("period") != 1
                or query.columns.count(citation.column) != 1 or citation.column == "period"):
            raise AnalysisEvidenceError("historical citation needs a stored period and a unique numeric cell")
        row = query.values[citation.row]
        if len(row) != len(query.columns) or str(row[query.columns.index("period")]) != citation.period:
            raise AnalysisEvidenceError("historical citation does not match the selected period row")
        archived_value = str(row[query.columns.index(citation.column)])
        # The baseline's numeric_columns records watchable scalars. Use the
        # original verified query for numeric types in older multirow archives.
        if citation.column not in (query.numeric_columns or ()):
            if archive.task_id not in self.archived_evidence:
                repos = self.lookup.delivery.repos
                task = await repos.tasks.get(record.scope_id, archive.task_id)
                actions = await repos.actions.list_for_task(task.id)
                self.archived_evidence[archive.task_id] = AnalysisEvidence(
                    task, self.evidence.artifacts, self.evidence.records, actions,
                )
            table = await self.archived_evidence[archive.task_id].table(citation.query_ref)
            cell = NumberReference(label="history", query_ref=citation.query_ref, row=citation.row,
                                   column=citation.column, period=citation.period)
            if table.number(cell) != archived_value:
                raise AnalysisEvidenceError("archived preview does not match the original query cell")
        if decimal(archived_value) != decimal(displayed):
            raise AnalysisEvidenceError("displayed historical number does not match its cited archive cell")
        return record.source_ref

    async def _source_labels(self, citation: HistoricalReference, visible: str) -> list[tuple[int, int]]:
        record, archive = await self.archive(citation.memory_ref)
        day = record.created_at.date().isoformat()
        matching_days = [match.span() for match in _ARCHIVED_DATE.finditer(visible) if match[1] == day]
        versions = {value for source in archive.sources for value in (source.sha256, source.sha256[:12])}
        matching_versions = [match.span() for version in versions
                             for match in re.finditer(rf"(?<![a-fA-F0-9]){re.escape(version)}(?![a-fA-F0-9])", visible)]
        if not matching_days or not matching_versions:
            raise AnalysisEvidenceError("state the archived date and data version alongside each historical value")
        return matching_days + matching_versions

    async def strip(self, text: str, *, allow_history: bool = True) -> HistoricalText:
        visible_lines, current_lines, sources = [], [], []
        for line in text.splitlines():
            matches = list(_HISTORY.finditer(line))
            source_labels = []
            if matches:
                visible = _COMMENT.sub(lambda m: " " * len(m[0]), line)
                if not allow_history:
                    raise AnalysisEvidenceError("current results cannot present historical cells")
                if not _HISTORY_LINE.search(visible) or _CURRENT.search(visible):
                    raise AnalysisEvidenceError("put a historical value on its own line and identify it as historical")
                for match in matches:
                    citation = HistoricalReference.model_validate_json(match["ref"])
                    labels = await self._source_labels(citation, visible)
                    source_labels.extend(labels)
                    data_text = _mask(visible, labels)
                    period = _period_near(data_text, match.start())
                    if not period or not _matches_period(period, citation.period):
                        raise AnalysisEvidenceError("the stated historical period does not match the citation")
                    sources.append(await self._cell(citation, match["value"]))
            current = _HISTORY.sub(lambda m: " " * len(m[0]), line)
            if re.search(r"<!--\s*da-history\s*:", current):
                raise AnalysisEvidenceError("put each historical citation immediately after its displayed number")
            visible_lines.append(_HISTORY.sub(lambda match: match["value"], line))
            current_lines.append(_mask(current, source_labels))
        return HistoricalText("\n".join(visible_lines), "\n".join(current_lines), sources)

    async def fill(self, evidence: AnalysisEvidence, text: str, refs: list[NumberReference],
                   *, allow_history: bool = True, history_only: bool = False) -> tuple[str, list[str]]:
        if "da-history" not in text and not history_only:
            return await fill_numbers(evidence, text, refs)
        stripped = await self.strip(text, allow_history=allow_history)
        if history_only:
            if refs or _PLACEHOLDER.search(stripped.current):
                raise AnalysisEvidenceError("a historical brief may only use archived numeric evidence")
            _reject_current_text(stripped.current)
            return stripped.visible, stripped.sources
        _, current_refs = await fill_numbers(evidence, stripped.current, refs)
        values = {ref.label: (await evidence.table(ref.query_ref)).number(ref) for ref in refs}
        return _PLACEHOLDER.sub(lambda match: values[match[1]], stripped.visible), stripped.sources + current_refs


def _mask(line: str, spans: list[tuple[int, int]]) -> str:
    for start, end in spans:
        line = line[:start] + " " * (end - start) + line[end:]
    return line


def _mentions_number(text: str) -> bool:
    return bool("da-ref:" in text or _NUMBER.search(_PERIOD.sub(" ", _NON_AMOUNT.sub(" ", text)))
                or _has_spelled_out_quantity(text))


def _reject_current_text(text: str):
    if _mentions_number(text):
        raise AnalysisEvidenceError("every number in a historical answer needs an archive citation")


class AnalysisTimeChecks:
    def __init__(self, lookup: MainMemoryLookup):
        self.lookup = lookup

    async def evidence(self, spec: CheckSpec, ctx) -> CheckResult:
        intent = ctx.candidate.time_intent
        try:
            if intent != required_time_intent(ctx.task.goal):
                raise AnalysisEvidenceError("the result's time frame does not match the user's request")
            evidence = _reader(ctx)
            history = await HistoricalNumbers.for_task(self.lookup, evidence, ctx.candidate.memory_refs)
            for ref in ctx.candidate.memory_refs:
                await self.lookup.resolve(ctx.task, ref)
            if intent == "historical":
                if ctx.candidate.evidence_refs or "chart" in ctx.candidate.artifact_refs:
                    raise AnalysisEvidenceError("a historical answer must use archived, rather than current, evidence")
                current_refs = []
            else:
                check = await query_evidence(spec, ctx)
                if check.status is not VerificationStatus.PASSED:
                    raise AnalysisEvidenceError("current values need an explicit current query receipt")
                current_refs = check.evidence_refs
                for ref in current_refs:
                    await evidence.table(ref)
                for table in await evidence.valid_query_tables():
                    for raw, sha in table.record.source_versions.items():
                        sources = self.lookup.delivery.repos.subscriptions
                        logical = await sources.version_subject(ctx.task.scope_id, raw) or raw
                        latest = (await sources.current_versions(ctx.task.scope_id, [logical])).get(logical)
                        if latest and latest.payload["sha256"] != sha:
                            raise AnalysisEvidenceError("current evidence uses an older registered version")
            if intent in ("historical", "compare"):
                for ref in history.allowed_refs:
                    record = await self.lookup.resolve(ctx.task, ref)
                    if record.kind is MemoryKind.ANALYSIS:
                        break
                else:
                    raise AnalysisEvidenceError("the historical side needs a read analysis archive")
        except RENDER_ERRORS as error:
            return _failed(spec, error)
        return CheckResult(
            id=spec.id, status=VerificationStatus.PASSED, time_intent=intent,
            evidence_refs=list(dict.fromkeys(current_refs)),
            memory_refs=list(dict.fromkeys(ctx.candidate.memory_refs)),
        )

    async def numbers(self, spec: CheckSpec, ctx) -> CheckResult:
        if ctx.pack.ref != ANALYSIS_V5:
            return await report_numbers(spec, ctx)
        intent = ctx.candidate.time_intent
        try:
            history = await HistoricalNumbers.for_task(self.lookup, _reader(ctx), ctx.candidate.memory_refs)
        except RENDER_ERRORS as error:
            return _failed(spec, error)

        async def check(evidence, text, *, answer=False):
            stripped = await history.strip(text, allow_history=intent != "recompute")
            if intent == "historical":
                _reject_current_text(stripped.current)
                current = []
            else:
                current = await verify_numbers(evidence, stripped.current)
            if answer and intent in ("historical", "compare") and not stripped.sources:
                raise AnalysisEvidenceError("the historical part needs at least one checked archive value")
            if intent == "compare" and current:
                if any(_mentions_number(line) and _HISTORY_LINE.search(line) for line in stripped.current.splitlines()):
                    raise AnalysisEvidenceError("identify historical and current values on separate lines")
                if answer and not any(_mentions_number(line) and _CURRENT_LINE.search(line)
                                      for line in stripped.current.splitlines()):
                    raise AnalysisEvidenceError("identify the checked current value on the comparison's current line")
            if answer and intent == "compare" and not current:
                raise AnalysisEvidenceError("the comparison needs at least one checked current value")
            return stripped.sources + current

        async def fill(evidence, text, refs):
            return await history.fill(evidence, text, refs, allow_history=intent != "recompute",
                                      history_only=intent == "historical")

        return await report_numbers(spec, ctx, check_text=check, fill_text=fill, history_only=intent == "historical")
