"""Resolve explicit row-append requirements from user text and locked headers."""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
import re

from pydantic import ValidationError

from ...contracts import canonical_hash
from .analysis_evidence import AnalysisEvidenceError, CsvOutputSchema, CsvStackInput, CsvStackSchema


_APPEND = re.compile(
    r"逐行(?:追加|拼接|合并)|纵向(?:追加|拼接|合并)|上下拼接"
    r"|\b(?:append|stack)\b[^.!?;\n]{0,180}\b(?:rows?|tables?|files?|records?|reports?|csvs?)\b", re.I,
)
_NAME = r'(?:[^\W\d][\w.-]*|"[^"\n]+"|\x60[^\x60\n]+\x60)'
_OUTPUT = re.compile(r"(?:^|[。；;.!?\n])\s*(?:输出(?:列(?:为)?)?|output\s+(?:columns|fields))\s*[:：]?"
                     r"\s*([^。；;：\n.!?]+)", re.I)
_PROVENANCE = re.compile(
    rf"(?P<column>{_NAME})\s*(?:等于|填写|为|=|is|contains?)\s*"
    r"(?:来源(?P<cn>表|文件)名|(?:the\s+)?source\s+(?P<en>table|file)\s*name)", re.I,
)
_SLOT = rf"(?P<table>{_NAME})(?:\s*的\s*|\s*\.\s*|\s*['’]s\s+)(?P<column>{_NAME})"
_FACTOR = r"(?P<factor>\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)"
_UNIT = r"(?P<unit>[^\s。，、.,；;]+)"
_CONVERSION = re.compile(
    rf"{_SLOT}\s*(?:(?:按\s*|multiply\s+by\s+){_FACTOR}\s*(?:换算为|转换为|转为|to)\s*"
    rf"|(?:已是|已经是|is\s+already\s+in)\s*){_UNIT}", re.I,
)
_MAPPING = re.compile(rf"(?:\bmap\s+)?{_SLOT}\s*(?:映射(?:到|为)|改列名为|\s+to)\s*(?P<output>{_NAME})", re.I)
_BLANK = re.compile(rf"没有\s*(?P<cn>{_NAME})\s*列[^。；;\n]*?(?:留空|保留为空)"
                    rf"|(?:missing|absent)\s+(?P<en>{_NAME})\s+(?:column\s+)?(?:stays?|as|must remain)\s+(?:null|blank)", re.I)
_ALL_BLANK = re.compile(r"缺(?:失|少)的?列(?:留空|保留为空)|(?:missing|absent) columns?\s+(?:stay|as|must remain)\s+(?:null|blank)", re.I)
_KEEP = re.compile(r"保留(?:每一行|所有行|.{0,4}重复行)|(?:不|不要|禁止)去重|\b(?:keep|preserve|retain)\b[^.。;；\n]{0,32}\b(?:duplicates?|every row|all rows)\b", re.I)
_NO_DEDUP = re.compile(r"(?:不|不要|禁止)去重|(?:do not|never)\s+(?:deduplicate|remove duplicates)", re.I)
_DEDUP = re.compile(r"去重|删除重复行|\b(?:deduplicate|deduplication|remove duplicates)\b", re.I)
_WHOLE_ROW = re.compile(r"按\s*(?:整行|完整行|所有(?:输出)?列|全部(?:输出)?列)\s*去重"
                        r"|(?:deduplicate|remove duplicates)\s+by\s+(?:the\s+)?(?:entire|whole)\s+row", re.I)
_KEYED = re.compile(r"(?:按|根据)[^。；,，\n]{1,48}去重|(?:deduplicate|remove duplicates)\s+(?:by|on)\b", re.I)
_ROW_SELECTION = re.compile(r"筛选|过滤|(?:只|仅)保留|\b(?:filter|exclude|only rows)\b", re.I)
_BUSINESS_RULE = re.compile(r"填(?:补|充)?(?:为|成)?\s*(?:零|0)|用\s*(?:零|0)\s*填|(?:fill|replace)\s+(?:nulls?|blanks?|missing values)\s+with\s+(?:zero|0)", re.I)
_NO_ZERO_FILL = re.compile(rf"(?:不|不要|禁止|never\s+|do not\s+)(?:{_BUSINESS_RULE.pattern})", re.I)
_UNIT_REQUIRED = re.compile(r"换算|统一单位|\b(?:convert|conversion|units?)\b", re.I)

_REVIEW_GUIDANCE = {
    "select_two_to_twelve_tabular_inputs": "Select the tables to append.",
    "connect_each_selected_source_once": "Connect each selected input once before the final query.",
    "confirm_which_sources_to_append": "Confirm which selected inputs belong in the append.",
    "source_names_ambiguous": "Select sources with distinct names or supply an explicit source mapping.",
    "source_names_unavailable": "The selected upload names are unavailable for verification.",
    "confirm_sheet_or_table_for_each_source": "Specify which sheet or table to read from each input.",
    "confirm_duplicate_rule": "Confirm whether to keep every row, remove whole-row duplicates or use a business key.",
    "confirm_which_rows_to_append": "Specify which input rows should appear in the appended output.",
    "confirm_missing_value_rule": "Confirm the affected columns and how to handle their missing values.",
    "confirm_units_and_conversion_factors": "Confirm the original and target units and each conversion factor.",
    "confirm_output_columns": "Confirm the result columns and their order.",
    "conflicting_output_columns": "Resolve the conflicting requested output columns.",
    "confirm_source_column_and_label": "Name the output column for the source and say whether it uses table or file names.",
    "confirm_measure_output_mapping": "Specify which result column receives each measure.",
    "confirm_unmapped_columns": "Specify a source mapping or allow missing columns to stay null.",
    "row_values_or_multiplicity": "Compare full rows with the locked inputs, including duplicates, nulls and scaled values.",
    "extra_output_rows": "Remove extra rows according to the requested duplicate rule.",
    "capped_or_output_columns": "Use a complete query result with the requested output columns.",
    "parser_has_no_matching_review": "The parser did not return a matching review for the selected inputs.",
}


def stack_review_guidance(reason: str) -> str:
    return _REVIEW_GUIDANCE.get(reason, "Confirm the source columns and conversions before retrying.")


@dataclass(frozen=True)
class StackSource:
    table: str
    filename: str
    columns: tuple[str, ...]

    @property
    def label(self) -> str:
        return self.filename.rsplit(".", 1)[0]


def stack_intent_id(goal: str) -> str | None:
    # The task goal is persisted before any model action, including the proposed SQL.
    if _APPEND.search(goal):
        return canonical_hash(["user-row-append-v1", goal])
    return None


def _name(text: str) -> str:
    return text.strip().strip('"\x60')


def resolve_stack(goal: str, sources: list[StackSource], *, output_columns: list[str] | None = None) -> CsvOutputSchema:
    """Compile direct projections and declared scales. A gap is never filled from SQL."""
    labels = {source.label.casefold(): source for source in sources}
    if len(labels) != len(sources):
        raise AnalysisEvidenceError("source_names_ambiguous")
    source_keys = labels | {source.filename.casefold(): source for source in sources}
    first = re.split(r"[。；;\n]|\.(?!\w)|[!?]", goal, maxsplit=1)[0]
    named = {source for label, source in source_keys.items()
             if re.search(rf"(?<![\w.]){re.escape(label)}(?![.\w])", first, re.I)
             or (not label.isascii() and label in first)}
    if named and named != set(sources):
        raise AnalysisEvidenceError("confirm_which_sources_to_append")
    keep, dedup = _KEEP.search(goal), _DEDUP.search(_NO_DEDUP.sub("", goal))
    if (keep and dedup) or _KEYED.search(_WHOLE_ROW.sub("", goal)):
        raise AnalysisEvidenceError("confirm_duplicate_rule")
    if _ROW_SELECTION.search(goal):
        raise AnalysisEvidenceError("confirm_which_rows_to_append")
    if _BUSINESS_RULE.search(_NO_ZERO_FILL.sub("", goal)):
        raise AnalysisEvidenceError("confirm_missing_value_rule")

    output = _OUTPUT.search(goal)
    named_columns = ([_name(part) for part in re.split(r"[,、，]|\s+(?:and|和|及)\s+", output[1], flags=re.I)]
                     if output else None)
    if named_columns is not None and output_columns is not None and named_columns != output_columns:
        raise AnalysisEvidenceError("conflicting_output_columns")
    columns = named_columns or output_columns or list(sources[0].columns)
    if (not columns or len(columns) > 128 or any(not part for part in columns)
            or len({part.casefold() for part in columns}) != len(columns)):
        raise AnalysisEvidenceError("confirm_output_columns")
    provenance = list(_PROVENANCE.finditer(goal))
    if len(provenance) > 1 or (not provenance and re.search(r"来源列|来源表名|来源文件名|\bsource (?:table|file|column)", goal, re.I)):
        raise AnalysisEvidenceError("confirm_source_column_and_label")
    source_column = _name(provenance[0]["column"]) if provenance else None
    if source_column is not None and source_column not in columns:
        raise AnalysisEvidenceError("confirm_source_column_and_label")
    use_filename = bool(provenance and (provenance[0]["cn"] == "文件" or (provenance[0]["en"] or "").casefold() == "file"))

    def declarations(pattern):
        result = {}
        for match in pattern.finditer(goal):
            source = source_keys.get(_name(match["table"]).casefold())
            column = _name(match["column"]).casefold()
            if source is None or column not in {name.casefold() for name in source.columns}:
                raise AnalysisEvidenceError("confirm_declared_source_columns")
            key = (source.table, column)
            if key in result:
                raise AnalysisEvidenceError("conflicting_column_declarations")
            result[key] = match
        return result

    mapped = declarations(_MAPPING)
    measures = declarations(_CONVERSION)
    if _UNIT_REQUIRED.search(goal) and not measures:
        raise AnalysisEvidenceError("confirm_units_and_conversion_factors")
    if not (output or output_columns) and (mapped or measures or any(set(source.columns) != set(columns) for source in sources)):
        raise AnalysisEvidenceError("confirm_output_columns")
    fields = [column for column in columns if column != source_column]
    absent = {_name(m["cn"] or m["en"]).casefold() for m in _BLANK.finditer(goal)}
    allow_all_absent = _ALL_BLANK.search(goal) is not None
    inputs = []
    units: dict[str, list[str]] = {}
    for source in sources:
        headers = {name.casefold(): name for name in source.columns}
        mappings = [(_name(m["output"]).casefold(), col) for (table, col), m in mapped.items() if table == source.table]
        remapped = dict(mappings)
        if len(remapped) != len(mappings):
            raise AnalysisEvidenceError("conflicting_column_declarations")
        if set(remapped) - {name.casefold() for name in fields}:
            raise AnalysisEvidenceError("confirm_output_columns")
        input_measures = {col: m for (table, col), m in measures.items() if table == source.table}
        projection = {out: headers.get(remapped.get(out.casefold(), out.casefold())) for out in fields}
        unmatched = [col for col in input_measures if headers[col] not in projection.values()]
        unresolved = [out for out, name in projection.items() if name is None and out.casefold() not in absent]
        if len(unmatched) == 1 and len(unresolved) == 1:
            projection[unresolved[0]] = headers[unmatched[0]]
        elif unmatched:
            raise AnalysisEvidenceError("confirm_measure_output_mapping")
        if any(name is None and not (allow_all_absent or out.casefold() in absent) for out, name in projection.items()):
            raise AnalysisEvidenceError("confirm_unmapped_columns")
        scale = {}
        for out, name in projection.items():
            match = input_measures.get(name.casefold()) if name is not None else None
            if match:
                units.setdefault(out, []).append(match["unit"].casefold())
                if match["factor"]:
                    scale[out] = Decimal(match["factor"])
        label = (source.filename if use_filename else source.label) if source_column else None
        inputs.append(CsvStackInput(table=source.table, label=label, fields=projection, scale=scale))
    for out, declared in units.items():
        if len(set(declared)) != 1 or len(declared) != sum(item.fields[out] is not None for item in inputs):
            raise AnalysisEvidenceError("confirm_units_and_conversion_factors")
    try:
        schema = CsvOutputSchema(columns=columns, stack=CsvStackSchema(source_column=source_column, inputs=inputs,
                                                                    distinct=True if dedup else None))
        schema.validate_stack()
    except (AnalysisEvidenceError, ValidationError):
        raise AnalysisEvidenceError("confirm_output_columns_and_rules") from None
    return schema
