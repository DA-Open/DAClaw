"""Small current-result tables, reproducible without copying cells through the model."""
from __future__ import annotations

import re
from typing import Annotated

from pydantic import BaseModel, Field

from ...dialogue_presentation import secret_field
from .analysis_evidence import AnalysisEvidenceError, NumberReference, QueryTable
from .analysis_numbers import citation_text


class TableReference(BaseModel, extra="forbid"):
    label: str = Field(pattern=r"^[a-zA-Z_][a-zA-Z_0-9]*$", max_length=80)
    query_ref: str = Field(min_length=1)
    columns: list[str] | None = Field(default=None, min_length=1, max_length=8)
    rows: list[Annotated[int, Field(strict=True, ge=0)]] | None = Field(default=None, min_length=1, max_length=20)


def _literal(value: str) -> str:
    if not value:
        return "—"
    if len(value) > 256 or not value.isprintable() or not value.strip():
        raise AnalysisEvidenceError("[table_text] Select short, nonblank, single-line labels.")
    # Query text is data. It cannot add Markdown links, citations or new cells.
    return re.sub(r"([\\|\x60*\[\]{}<>!~&$]|(?<!\w)_|_(?!\w))", r"\\\1", value)


def render_table(table: QueryTable, spec: TableReference, index: int, places: int | None,
                 *, references: dict[str, NumberReference] | None = None) -> tuple[str, set[str]]:
    columns = spec.columns or table.columns
    offsets = range(len(table.rows)) if spec.rows is None else sorted(spec.rows)
    if table.record.row_count_capped or not 1 <= len(offsets) <= 20:
        raise AnalysisEvidenceError("[table_size] Use an uncapped result. For large results select 1–20 rows.")
    if offsets[-1] >= len(table.rows) or len(set(offsets)) != len(offsets):
        raise AnalysisEvidenceError("[table_size] Choose distinct, zero-based rows from the query result.")
    if (not 1 <= len(columns) <= 8 or len(set(columns)) != len(columns)
            or any(table.columns.count(c) != 1 for c in columns)):
        raise AnalysisEvidenceError("[table_columns] Choose up to eight unique output columns.")
    if any(secret_field(name) for name in columns):
        raise AnalysisEvidenceError("[table_columns] Exclude sensitive fields from the displayed columns.")
    if table.columns.count("period") != 1:
        raise AnalysisEvidenceError("[reference_period_column] Query the actual scope AS period.")
    period = table.columns.index("period")
    projection = [table.columns.index(c) for c in columns]
    numeric = set(table.record.series_numeric_columns)
    if table.is_prediction and table.prediction_key not in columns:
        raise AnalysisEvidenceError("[reference_prediction_key] Include the prediction key in the table.")

    def line(values):
        return "| " + " | ".join(values) + " |"

    lines = [line(map(_literal, columns)), line(["---"] * len(columns))]
    used = set()
    for offset in offsets:
        row = table.rows[offset]
        if not row[period].strip() or len(row[period]) > 256 or not row[period].isprintable():
            raise AnalysisEvidenceError("[reference_period] Use a short, nonempty scope for each result row.")
        cells = []
        for pos in projection:
            column, value = table.columns[pos], row[pos]
            if column in numeric and value:
                ref = NumberReference(label=f"dara_tbl_{index}_{offset}_{pos}", query_ref=table.ref,
                                      column=column, row=offset, period=row[period])
                cells.append(citation_text(ref, table.number(ref), places))
                used.add(column)
                if references is not None and column.isidentifier():
                    references[f"{spec.label}.{offset}.{column}"] = ref
            else:
                cells.append(_literal(value))
        lines.append(line(cells))
    if not used:
        raise AnalysisEvidenceError("[table_columns] Include numeric result columns with observed values.")
    caption = "*Selected rows*\n\n" if len(offsets) < len(table.rows) else ""
    return caption + "\n".join(lines), used


_CELL = re.compile(r"\{\{([a-zA-Z_]\w*\.[^{}\r\n]*)\}\}")


def cite_display_cells(text, refs, cells):
    """Reuse visible cells in prose, still verifying periods, units, context and precision."""
    if not _CELL.search(text):
        return text, refs
    expanded = list(refs)

    def replace(match):
        ref = cells.get(match[1])
        if not ref or len(expanded) >= 50:
            raise AnalysisEvidenceError(
                "[table_cell] Use {{table.0.column}} with the original zero-based query row of a visible numeric cell. "
                "Use an identifier alias and at most 50 narrative amounts."
            )
        label = f"dara_tbl_quote_{len(expanded)}"
        expanded.append(ref.model_copy(update={"label": label}))
        return "{{" + label + "}}"

    return _CELL.sub(replace, text), expanded
