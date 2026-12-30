"""Describe complete CSV results to the author without choosing an answer."""
from __future__ import annotations

import csv
from dataclasses import dataclass, field

from pydantic import ValidationError

from ..contracts import HarnessError, Task, canonical_json
from ..interfaces import ArtifactStore
from ..results.checkers.analysis_artifacts import CsvResultContract
from ..results.checkers.analysis_evidence import AnalysisEvidence, AnalysisEvidenceError
from ..storage.repositories import Repositories


@dataclass
class CsvDelivery:
    contract: CsvResultContract
    candidates: dict[str, dict] = field(default_factory=dict)
    has_cell_preview: bool = False

    @classmethod
    def from_goal(cls, goal: str) -> CsvDelivery | None:
        try:
            contract = CsvResultContract.from_goal(goal)
        except AnalysisEvidenceError:
            return None  # Leave invalid output declarations to the final verifier.
        return cls(contract) if contract and (contract.schema or contract.require_full) else None

    async def observe(self, task: Task, ref: str, repos: Repositories, artifacts: ArtifactStore) -> tuple[str, str]:
        """Only offer actual, version-locked results matching the public output contract."""
        evidence = AnalysisEvidence(task, artifacts, repos.artifacts, await repos.actions.list_for_task(task.id))
        try:
            receipt = (await evidence.receipts("data.query")).get(ref)
            if not receipt:
                return self._feedback("unverified")
            data = receipt[1].data or {}
            full = data.get("full_csv") is True
            if self.contract.require_full and not full:
                return self._feedback("preview")
            schema = self.contract.schema
            if data.get("row_count_capped") is not False:
                return self._feedback("capped")
            if schema and data.get("columns") != schema.columns:
                return self._feedback("columns", data.get("columns"))
            table = await evidence.table(ref)
            if table.record.row_count_capped:
                return self._feedback("capped")
            self.contract.verify(table)
        except AnalysisEvidenceError as exc:
            # Never echo a table value or a database exception into the eligibility hint.
            if str(exc).startswith("CSV output column "):
                return self._feedback("blank")
            if str(exc).startswith(("CSV stack could not be verified", "CSV append is unverified")):
                return self._feedback("stack")
            return self._feedback("unverified")
        except (HarnessError, ValidationError, UnicodeError, csv.Error):
            # Unreadable or incomplete evidence cannot become an export suggestion.
            return self._feedback("unverified")
        # Preserve a distinguishing part of the author's own SQL for equal-size tables.
        sql = table.record.sql
        excerpt = sql if len(sql) <= 240 else sql[:100] + " ... " + sql[-135:]
        info = {"rows": table.record.row_count, "full_csv": full, "sql_excerpt": excerpt}
        if not schema:
            info["columns"] = table.columns
        self.candidates[ref] = info
        return self._feedback("candidate")

    def writing(self, *, revision: bool = False) -> str:
        schema = self.contract.schema
        columns = [schema.columns] if schema else [info["columns"] for info in self.candidates.values()]
        note = ("Keep the requested CSV columns unchanged. If only a file is requested, use a short delivery "
                "note in Answer without repeating rows, totals or codes. State material limitations. "
                "Include any requested prose results and cite numerical claims.")
        if revision and not self.has_cell_preview:
            note += (" No bindable preview confirmed. Do not invent cell tokens. Leave table values in the CSV. "
                     "State the gap for any required amount without support.")
        elif revision:
            note += (" Use only visible preview tokens with the indicated rows and numeric columns. "
                     "Skip blocked rows. Match the metric, period and unit. State any gaps.")
        elif columns and all(cols.count("period") != 1 for cols in columns):
            note += (" The export lacks a unique period column for inline citations. Keep its schema. "
                     "Cite required prose amounts from supporting results with a period. State any gaps.")
        return note

    def _feedback(self, reason: str, actual: list[str] | None = None) -> tuple[str, str]:
        if reason == "candidate":
            return reason, ("CSV structure checked. Verify the requested scope and contents before choosing this table. "
                            + self.writing())
        help_text = {
            "preview": "Request full_csv=true for the final query.",
            "capped": "The result was capped. Check completeness before exporting.",
            "columns": "Match the requested column names and order exactly.",
            "blank": "Check required nonempty columns for blanks against the source.",
            "stack": "Check the requested stack against the input mappings.",
            "unverified": "The query receipt could not be verified.",
        }
        if reason == "columns" and isinstance(actual, list) and self.contract.schema:
            # Report only positions and counts, never result text or SQL aliases.
            expected = self.contract.schema.columns
            first = next((i for i, (a, b) in enumerate(zip(actual, expected), 1) if a != b),
                         min(len(actual), len(expected)) + 1)
            help_text[reason] = (f"Column names or order first differ at position {first}. "
                                 f"Received {len(actual)} columns, expected {len(expected)}.")
        return reason, "This table is not eligible for CSV submission. " + help_text[reason]

    def selection(self) -> str:
        if not self.candidates:
            return ("No complete result query matching the CSV request was verified. "
                    "Do not choose a diagnostic table. State what is missing.")
        schema = self.contract.schema
        columns = " Columns: " + canonical_json(schema.columns) if schema else ""
        choices = self.candidates
        if len(choices) == 1:
            choices = {ref: {k: v for k, v in info.items() if k != "sql_excerpt"} for ref, info in choices.items()}
        return ("For the CSV, select exactly one final query_ref in submit_result.evidence. "
                "Choose by the requested result, not by recency. These checks cover structure only."
                + columns + " Complete queries: " + canonical_json(choices))
