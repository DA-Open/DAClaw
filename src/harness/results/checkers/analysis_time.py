"""Validate an answer's time frame and the two distinct sources of numeric evidence."""
from __future__ import annotations

import re
from dataclasses import dataclass, field

from pydantic import BaseModel, Field

from ...contracts import CheckResult, CheckSpec, MemoryKind, MemoryRecord, VerificationStatus
from ...personal.analysis_types import ANSWER_CHARS, BaselineBody
from ...capabilities.analysis import ANALYSIS_V5, VERSIONED_ANALYSIS
from ...personal.memory_lookup import MEMORY_REF_PATTERN, MainMemoryLookup
from . import query_evidence, successful_tool_results
from .analysis_artifacts import RENDER_ERRORS, _failed, _reader, markdown_answer, report_numbers
from .analysis_evidence import (
    ARCHIVE_QUERY_ERRORS, AnalysisEvidence, AnalysisEvidenceError, NumberReference, QueryTable, decimal,
)
from .analysis_numbers import (
    _CITATION, _COMMENT, _NON_AMOUNT, _NUMBER, _NUMBER_TEXT, _PLACEHOLDER, _REFERENCE_MARKER, _UNIT,
    ReportPeriod, _has_spelled_out_quantity, _mask_calendar, _matches_period, _reference_placement_hint,
    fill_numbers, verify_numbers,
)
from .analysis_periods import ReportPeriods

_CURRENT_TIME = r"现在|当前|最新|现时|目前|如今|本次|本轮|这次|新版本|\b(?:now|current|latest|today)\b"
_RECALCULATE = r"(?:重新|再)(?:算|计算|核算)|重算|\b(?:recomput(?:e|ing)|recalculat(?:e|ing))\b"
_CURRENT = re.compile(rf"{_CURRENT_TIME}|{_RECALCULATE}", re.I)
_PAST = re.compile(
    r"(?:上次|上回|之前|此前|旧版|先前)[^，。,.;！？!?\n]{0,12}?(?:报告|档案|分析|结果|数据|数值|多少)"
    r"|历史(?:报告|档案|分析|结果|数据|值)|原(?:先|来)?(?:报告|档案|分析|结果|数据|数值)"
    r"|上(?:一)?(?:次|回|轮)|前一次|旧(?:值|数据|版本)|当时|那份(?:报告|分析)"
    r"|\b(?:historical|archived|previous|last report|as of)(?: (?:report|analysis|result|value|data))?\b",
    re.I,
)
# A dated series in the selected data is different from a past *answer*.
# Strip only the time adjective in an analytical object. Retain explicit
# archive, prior-report and prior-version requests elsewhere in the sentence.
_SERIES_HISTORY = re.compile(
    r"\bhistorical\b(?=[ \t]+(?:(?!(?:reports?|results?|analys[ie]s|answers?|archives?|versions?|values?)\b)"
    r"[a-z-]+[ \t]+){0,4}(?:time[ -]series|series|trends?|trajector(?:y|ies)|patterns?|"
    r"transactions?|observations?|fluctuations?)\b)"
    r"|历史(?=数据(?:中|里的?|内|的(?:走势|趋势|变化|波动|分布|序列)))", re.I,
)
_TIME_RULE = re.compile(
    rf"(?:{_PAST.pattern}|{_CURRENT_TIME})(?:[里内中]|(?:所)?记录的|采用的|的|计算|['’]s|\s+){{0,5}}"
    r"(?:口径|规则|定义|公式|算法|方法|标准|method|definition|formula|rule)",
    re.I,
)
_OUTPUT_PREFIX = (
    r"(?:想|需要|再|进行|告诉(?:我)?|给(?:我|出)?|列(?:出)?|提供|展示|复述|复盘|回顾|回看|看|问|查|统计|[ \t]"
    r"|\b(?:showing|show|include|give|me|the)\b){0,8}"
)
_SIDE_LIMIT = re.compile(
    r"(?:(?P<exclude>不要|不需要|无须|无需|不必|不用|不再|而非|而不是|不是|不看|不问|不查"
    r"|(?<![\u3400-\u9fff])别|(?:请|先|也|都|再|可|但|就|千万)别"
    r"|\b(?:without|do not|don't|not)\b)(?:[ \t]*(?:使用|用|\busing\b))?"
    r"|(?<!不)(?:只|仅)(?:想|需|要)?|\b(?:only|just)\b)"
    rf"{_OUTPUT_PREFIX}(?:(?P<past>{_PAST.pattern})|(?:{_CURRENT.pattern}))",
    re.I,
)
_PAST_CONTEXT = re.compile(
    rf"(?:接着|继续(?:按|用)?|基于|参考|根据|沿用|延续|结合|承接|\b(?:based on|using)\b)\s*(?:{_PAST.pattern})",
    re.I,
)
_NEW_ANALYSIS = re.compile(
    r"(?:再|重新|进一步|另行)\s*(?:按|算|计算|核算|拆|细分|分组|统计|汇总|查询|分析)"
    r"|(?:按|换(?:成|用)?|(?:改)?用)(?:新的?|不同的?|另一套)(?:口径|规则|维度|方法|公式)",
)
_COMPARE_OUTPUT = re.compile(
    r"对比|对照|比较|相较|相比|并排|并列|分别|各自|都(?:列|给|展示)|\b(?:compare|comparison|side by side|versus|both)\b",
    re.I,
)
_PAST_COMPARISON = re.compile(
    rf"(?:与|和|跟)(?:{_PAST.pattern})[^，。,.;！？!?\n]{{0,10}}?(?:相比|相较|比较|对比)"
    rf"|\b(?:compared\s+with|compared\s+to|versus)\s+(?:the\s+)?(?:{_PAST.pattern})",
    re.I,
)
_CLAUSE = re.compile(r"[，,。；;！!\n]+|(?<=[？?])")
_VALUE_QUESTION = re.compile(r"多少|怎样|怎么样|如何|[呢吗？?]\s*$|\b(?:how much|what (?:is|was|are|were))\b", re.I)
_ARCHIVED_DATE = re.compile(r"(?:归档(?:于|日期|时间)?|\barchived(?: on| at)?)[ \t:：]*(\d{4}-\d{2}-\d{2})(?!\d)", re.I)
_VERSION_FIELD = re.compile(r"(?:数据版本|\bdata versions?\b)[ \t:：]*", re.I)
_SHA = r"(?:[a-f0-9]{64}|[a-f0-9]{12})(?![a-f0-9])"
_VERSION_TOKEN = rf"(?:`{_SHA}`|{_SHA})"
_VERSION_SEPARATOR = r"(?:[ \t]*(?:[,，、/+]|与|\band\b)[ \t]*|[ \t]+)"
_VERSION_LIST = re.compile(rf"{_VERSION_TOKEN}(?:{_VERSION_SEPARATOR}{_VERSION_TOKEN})*", re.I)
_VERSION_HASHES = re.compile(_SHA, re.I)
_VERSION_START = re.compile(r"`?[a-f0-9]{12}", re.I)
_VERSION_BRACKETS = {"(": ")", "（": "）", "[": "]", "【": "】"}
_VERSION_END = "），,.;；。!?！？)]】|"

_HISTORY_LINE = re.compile(r"当时|历史|此前|上次|旧版|过去|\b(?:historical|previous|archived|as of|then)\b", re.I)
_ARCHIVED_QUERY_RANGE = re.compile(r"按归档查询范围|\bas queried in the archive\b", re.I)
_CALENDAR_RANGE = re.compile(r"\b(?:19|20)\d{2}\b|(?:19|20)\d{2}年|季度|[年月周]度|\b(?:quarter|weekly|yearly)\b", re.I)
_HISTORY = re.compile(
    rf"(?<![A-Za-z\d_.])(?P<value>{_NUMBER_TEXT})(?P<unit>[ \t]*(?:{_UNIT}))?[ \t]*"
    rf"<!--\s*da-history:\s*(?P<ref>\{{[^\r\n]*?\}})\s*-->"
)


def _asks_for_both(goal: str) -> bool:
    # Separate questions about each side also request both values, even when
    # the second question only says "and now?".
    asked = set()
    for clause in _CLAUSE.split(goal):
        if not _VALUE_QUESTION.search(clause):
            continue
        past = _PAST.search(clause)
        current = _CURRENT.search(clause)
        if past and not current:
            asked.add("historical")
        elif current and not past:
            asked.add("current")
    return len(asked) == 2


def allowed_time_intents(goal: str) -> set[str]:
    """Infer requested output sides. Each allowed submission still needs their evidence."""
    # A prior method or report can provide context for a new result.
    requested = _TIME_RULE.sub(" ", _SERIES_HISTORY.sub(" ", goal))
    limits = set()
    for match in _SIDE_LIMIT.finditer(requested):
        side = "historical" if match["past"] else "recompute"
        if match["exclude"]:
            side = "recompute" if side == "historical" else "historical"
        limits.add(side)
    if limits:
        return limits if len(limits) == 1 else set()

    requested = _PAST_CONTEXT.sub(" ", requested)
    if not _PAST.search(requested):
        return {"recompute"}
    current = _CURRENT.search(requested)
    if _PAST_COMPARISON.search(requested) or (current and (_COMPARE_OUTPUT.search(requested) or _asks_for_both(requested))):
        return {"compare"}
    if current or _NEW_ANALYSIS.search(requested):
        return {"recompute", "compare"}
    return {"historical"}


def _version_field_span(visible: str, expected: set[str]) -> tuple[int, int] | None:
    labels = list(_VERSION_FIELD.finditer(visible))
    if len(labels) != 1:
        return None
    label = labels[0]
    versions = _VERSION_LIST.match(visible, label.end())
    if versions is None:
        return None
    tail = visible[versions.end():].lstrip()
    opener = visible[:label.start()].rstrip()[-1:]
    closer = _VERSION_BRACKETS.get(opener)
    if (closer and not tail.startswith(closer)) or (not closer and tail and tail[0] not in _VERSION_END):
        return None
    supplied = set()
    for token in _VERSION_HASHES.findall(versions[0].lower()):
        matches = {digest for digest in expected if digest.startswith(token)}
        if len(matches) != 1:
            return None
        supplied.update(matches)
    return versions.span() if supplied == expected else None


class HistoricalReference(BaseModel, extra="forbid"):
    memory_ref: str = Field(pattern=MEMORY_REF_PATTERN)
    query_ref: str = Field(min_length=1)
    column: str = Field(min_length=1)
    row: int = Field(ge=0, strict=True)
    period: str = Field(min_length=1)


@dataclass
class HistoricalText:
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
    answer_cells: dict[str, set[tuple[str, str, int, str]]] = field(default_factory=dict)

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

    async def _cell(self, citation: HistoricalReference, displayed: str) -> tuple[MemoryRecord, QueryTable]:
        record, archive = await self.archive(citation.memory_ref)
        queries = [query for query in archive.archived_queries if query.query_ref == citation.query_ref]
        if len(queries) != 1:
            raise AnalysisEvidenceError("historical query reference does not identify an archived query")
        query = queries[0]
        if (citation.row >= len(query.values) or query.columns.count("period") != 1
                or query.columns.count(citation.column) != 1 or citation.column == "period"):
            raise AnalysisEvidenceError("historical citation needs a stored period and a unique numeric cell")
        row = query.values[citation.row]
        if len(row) != len(query.columns) or str(row[query.columns.index("period")]) != citation.period:
            raise AnalysisEvidenceError("historical citation does not match the selected period row")
        archived_value = str(row[query.columns.index(citation.column)])
        try:
            if archive.task_id not in self.archived_evidence:
                self.archived_evidence[archive.task_id] = await AnalysisEvidence.for_archive(
                    self.lookup.delivery.repos, self.evidence.artifacts, record,
                )
            archive_evidence = self.archived_evidence[archive.task_id]
            if archive.task_id not in self.answer_cells:
                # A preview cut before (or inside) a citation must neither authorize
                # another metric with the same value nor conceal a later valid cell.
                answer = archive.answer
                task = archive_evidence.task
                if len(answer) >= ANSWER_CHARS and task.capability_ref in VERSIONED_ANALYSIS:
                    if not task.result_ref or task.actor_id != archive.actor_id:
                        raise AnalysisEvidenceError("missing published analysis")
                    raw = await archive_evidence.artifacts.read(task.result_ref, archive_evidence.actor)
                    whole = markdown_answer(raw.content.decode("utf-8")).strip()
                    if not whole.startswith(answer):
                        raise AnalysisEvidenceError("historical preview differs from the published analysis")
                    answer = whole
                cited = set()
                for match in _CITATION.finditer(answer):
                    ref = NumberReference.model_validate_json(match["ref"])
                    cited.add((ref.query_ref, ref.column, ref.row, ref.period))
                self.answer_cells[archive.task_id] = cited
            table = await archive_evidence.table(citation.query_ref)
        except ARCHIVE_QUERY_ERRORS as error:
            raise AnalysisEvidenceError(
                "cannot confirm the cited query's locked data versions. Restore its original query receipt "
                "or say the archived value is unavailable."
            ) from error

        cells = self.answer_cells[archive.task_id]
        if cells and (citation.query_ref, citation.column, citation.row, citation.period) not in cells:
            raise AnalysisEvidenceError("the cited metric and period are not the archived answer's cited cell")
        archive_evidence.use_columns(table.ref, [citation.column])
        if archive_evidence.take_grain_review_refs():
            raise AnalysisEvidenceError("the archived measure requires join grain review; recompute it from its sources")
        cell = NumberReference(label="history", query_ref=citation.query_ref, row=citation.row,
                               column=citation.column, period=citation.period)
        if decimal(table.number(cell)) != decimal(archived_value):
            raise AnalysisEvidenceError("archived preview does not match the original query cell")
        if decimal(archived_value) != decimal(displayed):
            raise AnalysisEvidenceError("displayed historical number does not match its cited archive cell")
        return record, table

    def _source_labels(self, record: MemoryRecord, table: QueryTable, visible: str) -> list[tuple[int, int]]:
        day = record.created_at.date().isoformat()
        matching_days = [match.span() for match in _ARCHIVED_DATE.finditer(visible) if match[1] == day]
        versions = _version_field_span(visible, {sha.lower() for sha in table.record.source_versions.values()})
        if not matching_days or versions is None:
            raise AnalysisEvidenceError(
                "state the archived date and data version alongside each historical value. "
                "The version field must list exactly the cited query's locked data versions."
            )
        return [*matching_days, versions]

    async def _strip(self, text: str, periods: ReportPeriods, *, allow_history: bool) -> HistoricalText:
        current_lines, sources = [], []
        for index, line in enumerate(text.splitlines()):
            visible = _COMMENT.sub(lambda m: " " * len(m[0]), line)
            current = _HISTORY.sub(lambda m: " " * len(m[0]), line)
            remaining = _CITATION.sub(lambda m: " " * len(m[0]), current)
            if marker := _REFERENCE_MARKER.search(remaining):
                hint = _reference_placement_hint(remaining, (
                    "[invalid_reference] [misplaced_reference] "
                    "use <!-- da-ref: {...} --> or <!-- da-history: {...} --> immediately after the number or unit, "
                    "before any closing Markdown emphasis marks"
                ))
                raise AnalysisEvidenceError(f"line {index + 1}, column {marker.start() + 1}: {hint}")
            matches = list(_HISTORY.finditer(line))
            labels = []
            if matches:
                if not allow_history:
                    raise AnalysisEvidenceError("current results cannot present historical cells")
                if not _HISTORY_LINE.search(visible) or _CURRENT.search(visible):
                    raise AnalysisEvidenceError("put a historical value on its own line and identify it as historical")
                for match in matches:
                    citation = HistoricalReference.model_validate_json(match["ref"])
                    record, table = await self._cell(citation, match["value"])
                    source_labels = self._source_labels(record, table, visible)
                    scoped_line = _mask(visible, source_labels)
                    period = periods.at(index, scoped_line, match.start())
                    if not _historical_period_matches(period, citation.period, scoped_line):
                        raise AnalysisEvidenceError("the stated historical period does not match the citation")
                    labels.extend(source_labels)
                    sources.append(record.source_ref)
            elif any(_VERSION_START.match(visible, field.end()) for field in _VERSION_FIELD.finditer(visible)):
                labels = [await self._current_version_span(line, visible)]
            current_lines.append(_mask(current, labels))
        return HistoricalText("\n".join(current_lines), sources)

    async def _current_version_span(self, line: str, visible: str) -> tuple[int, int]:
        digests = []
        for match in _CITATION.finditer(line):
            ref = NumberReference.model_validate_json(match["ref"])
            table = await self.evidence.table(ref.query_ref)
            digests.append({sha.lower() for sha in table.record.source_versions.values()})
        span = _version_field_span(visible, digests[0]) if digests else None
        if span is None or any(group != digests[0] for group in digests):
            raise AnalysisEvidenceError(
                "the current data version field must match the locked versions of every query cited on that line. "
                "Put values from different versions on separate lines."
            )
        return span

    async def check(self, text: str, *, allow_history: bool, history_only: bool) -> tuple[HistoricalText, list[str]]:
        periods = ReportPeriods(text)
        stripped = await self._strip(text, periods, allow_history=allow_history)
        if history_only:
            _reject_current_text(stripped.current)
            return stripped, []
        return stripped, await verify_numbers(self.evidence, stripped.current, period_at=periods.at)

    async def fill(self, evidence: AnalysisEvidence, text: str, refs: list[NumberReference],
                   *, allow_history: bool = True, history_only: bool = False) -> tuple[str, list[str]]:
        if history_only and (refs or _PLACEHOLDER.search(text)):
            raise AnalysisEvidenceError("a historical brief may only use archived numeric evidence")

        async def check(_evidence, annotated):
            stripped, current = await self.check(annotated, allow_history=allow_history, history_only=history_only)
            return stripped.sources + current

        rendered, sources = await fill_numbers(evidence, text, refs, check=check)
        rendered = _HISTORY.sub(lambda match: match["value"] + (match["unit"] or ""), rendered)
        return _CITATION.sub(lambda match: match["value"] + (match["unit"] or ""), rendered), sources


def _mask(line: str, spans: list[tuple[int, int]]) -> str:
    for start, end in spans:
        line = line[:start] + " " * (end - start) + line[end:]
    return line


def _mentions_number(text: str) -> bool:
    return bool("da-ref:" in text or _NUMBER.search(_mask_calendar(_NON_AMOUNT.sub(" ", text)))
                or _has_spelled_out_quantity(text))


def _historical_period_matches(period: ReportPeriod | tuple[str, int] | None, cited_period: str, visible: str) -> bool:
    if period is not None:
        # Older month-only references have no day component.
        return _matches_period((*period, None) if len(period) == 2 else period, cited_period)
    # Earlier whole-version overviews stored the non-calendar label "current".
    # That label proves no specific month, year, or other calendar span.
    return (cited_period == "current" and bool(_ARCHIVED_QUERY_RANGE.search(visible))
            and not _CALENDAR_RANGE.search(visible))


def _reject_current_text(text: str):
    if _mentions_number(text):
        raise AnalysisEvidenceError("every number in a historical answer needs an archive citation")


class AnalysisTimeChecks:
    def __init__(self, lookup: MainMemoryLookup):
        self.lookup = lookup

    async def evidence(self, spec: CheckSpec, ctx) -> CheckResult:
        intent = ctx.candidate.time_intent
        try:
            if intent not in allowed_time_intents(ctx.task.goal):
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
            evidence = _reader(ctx)
            history = await HistoricalNumbers.for_task(self.lookup, evidence, ctx.candidate.memory_refs)
        except RENDER_ERRORS as error:
            return _failed(spec, error)

        async def check(evidence, text, *, answer=False):
            stripped, current = await history.check(
                text, allow_history=intent != "recompute", history_only=intent == "historical",
            )
            if answer and intent in ("historical", "compare") and not stripped.sources:
                raise AnalysisEvidenceError("the historical part needs at least one checked archive value")
            if intent == "compare" and current:
                if any(_mentions_number(line) and _HISTORY_LINE.search(line) for line in stripped.current.splitlines()):
                    raise AnalysisEvidenceError("identify historical and current values on separate lines")
                if answer and not any(_mentions_number(line) and _CURRENT.search(line)
                                      for line in stripped.current.splitlines()):
                    raise AnalysisEvidenceError("identify the checked current value on the comparison's current line")
            if answer and intent == "compare" and not current:
                raise AnalysisEvidenceError("the comparison needs at least one checked current value")
            return stripped.sources + current

        async def fill(evidence, text, refs):
            return await history.fill(evidence, text, refs, allow_history=intent != "recompute",
                                      history_only=intent == "historical")

        return await report_numbers(spec, ctx, check_text=check, fill_text=fill, history_only=intent == "historical",
                                    evidence=evidence)
