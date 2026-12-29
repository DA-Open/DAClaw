"""Private, offline DAComp Answer diagnostics. Never copy this data into a trial."""
import argparse
import asyncio
import json
import os
from pathlib import Path
import re
from types import SimpleNamespace

from harness.results.checkers.analysis_artifacts import _answer, _current_text
from harness.results.checkers.analysis_evidence import AnalysisEvidence, AnalysisEvidenceError, QueryTable, _QueryRecord
from harness.results.checkers.analysis_numbers import _CITATION, _DISPLAY_UNIT, draft_amounts
from harness.results.checkers.analysis_preview import PERIOD_PREFIX, period_notice, visible_periods
from harness.runtime.analysis_cells import (
    CellBindingError, PendingReport, _append_declarations, _cite_points, _resolve_cell, expand_cells, issue_kind, query_alias,
    expand_rows, scoped_revision, validate_replacement,
)

from .session import SCOPE

_REPAIR_ERRORS = {"repair_base", "repair_position"}


def _issue(text):
    match = re.search(r"\bline ([0-9]{1,8}), column ([0-9]{1,8}):", text)
    if match:
        text = text[match.end():]
    code = re.search(r"\[([a-z_]+(?::[a-z_]+)?)\]", text)
    if re.search(r"\[invalid_reference\]\s*\[answer_section\]", text):
        return dict(code="answer_section", line=None, column=None)
    return dict(code=code[1] if code else issue_kind(text),
                line=int(match[1]) if match else None, column=int(match[2]) if match else None)


def _positions(body):
    for index, line in enumerate(body.splitlines(), 1):
        for col, amount in draft_amounts(line).items():
            unit = _DISPLAY_UNIT.match(line, amount.end())
            yield dict(line=index, column=col, unit=unit[0].strip() if unit else "", source=None)
        for match in _CITATION.finditer(line):
            try:
                ref = json.loads(match["ref"])
            except ValueError:
                continue
            if isinstance(ref, dict):
                yield dict(line=index, column=match.start()+1, unit=(match["unit"] or "").strip(),
                           source={k: ref.get(k) for k in ("query_ref", "column", "period", "row")})


def point_outcome(shown, attempted, stats, final_issue):
    if not attempted:
        return "not_used" if shown else "not_offered"
    if stats.get("rejected"):
        return "binding_mismatch" if stats["rejected"] == "revision_point_mismatch" else "rejected"
    if stats.get("point_citations"):
        if final_issue or stats["review"] not in {"no_issue", "unchecked"}:
            return "bound_still_invalid"
        return "bound"
    return "unconfirmed"


def _terminal(task):
    from .product import is_verified

    ref = task["result_ref"]
    passed = bool(task["status"] == "succeeded" and ref and ref != "none" and is_verified(task))
    attempted = any(s["type"] == "model_call" and s.get("step_kind") == "candidate_result" for s in task["steps"])
    # flush precedes DAComp export. A passed task has no seal evidence yet.
    sealed = None if passed else False
    return dict(status=task["status"], error=task["error"], final_verdict=bool(task["verification"]),
                candidate_attempted=attempted, verification_passed=passed, verified_result_ref=ref if passed else None,
                submission_sealed=sealed, submitted=sealed)


def terminal_status(snapshot, *, trial=None, case=None):
    """Interpret historical candidate flags and optionally check the independently exported submission."""
    status = dict(snapshot["terminal"])
    legacy = "candidate_attempted" not in status
    if legacy:
        status["candidate_attempted"] = status.get("submitted", False)
        status["verification_passed"] = None if status.get("final_verdict") else False
        status["verified_result_ref"] = None
    sealed = False if status["verification_passed"] is False else None
    if trial is not None:
        from . import dacomp_official as official

        run = official.read(trial / "run.json")
        task = run["tasks"][-1]
        if (run["suite"] != official.SUITE or task["id"] != snapshot["task"]
                or task["status"] != status["status"] or (case and run["case"] != case.id)):
            raise ValueError("DAComp run does not match the diagnostic task")
        status = _terminal(task)
        sealed = False
        if status["verification_passed"] and (trial / "submission").exists():
            if case is None:
                sealed = None
            elif (run.get("report") or {}).get("ref") != status["verified_result_ref"]:
                raise ValueError("DAComp report does not match the verified result")
            else:
                official.sealed(case, trial)
                sealed = True
    if legacy:
        status["legacy_submitted"] = snapshot["terminal"].get("submitted")
    return dict(status, submission_sealed=sealed, submitted=sealed)


class DraftTrace:
    def __init__(self, trial):
        self.trial = trial.resolve()
        self.turns = []
        self.drafts = []
        self._period_notices = {}

    def observe(self, messages, turn):
        # Inspect only the exact context entering the adapter. Do not retain messages.
        offered, visible, cells, repair = False, {}, [], False
        for message in messages:
            kind = message.get("kind")
            text = message.get("content", "")
            if kind == "analysis_report_sources":
                for record in json.loads(text):
                    if record["name"] == "data.query" and not record["is_error"]:
                        self._observe_query(record["content"], turn, visible)
                continue
            if kind == "analysis_draft_compression":
                offered |= "N:C|" in text
                repair |= "K|" in text
            elif kind == "analysis_pending_feedback":
                repair |= "K|" in text
            if kind == "analysis_revision_excerpt":
                packet = json.loads(text)
                for line in packet.get("lines", []):
                    cells.extend([line["line"], col] for col in line.get("uncited_columns", []))
                for query in packet.get("queries", []):
                    if query.get("ref"):
                        visible[query["ref"]] = len(query.get("preview", []))
                        if query.get("full_periods"):
                            self._period_notices[turn, query["ref"]] = period_notice(query["full_periods"])
            if message.get("name") == "data.query" and message["role"] == "tool" and not message.get("is_error"):
                self._observe_query(text, turn, visible)
        self.turns.append(dict(turn=turn, point_instruction=offered, repair_instruction=repair,
                               point_addresses=cells, visible_queries=visible))

    def _observe_query(self, text, turn, visible):
        ref = re.search(r"(?m)^query_ref: (art_[a-f0-9]{32})", text)
        if ref:
            visible[ref[1]] = max(0, len(re.findall(r"(?m)^\| .* \|$", text)) - 1)
            for line in text.splitlines():
                if line.startswith(PERIOD_PREFIX):
                    self._period_notices[turn, ref[1]] = line

    def submit(self, candidate):
        self.turns[-1]["submitted"] = candidate.artifact_refs.get("analysis")
        # Never retain free-form model text where a query ID was expected.
        self.turns[-1]["requested_sources"] = [
            s if re.fullmatch(r"art_[0-9a-f]{32}|@cited", s) else None for s in candidate.evidence_refs
        ]

    def write(self, task, stats, content, queries):
        locations = re.findall(r"(?m)^\s*(\d{1,8}):(\d{1,8})\s*\|", content)
        self.drafts.append(dict(task=task, turn=self.turns[-1]["turn"], stats=stats, queries=queries,
                                points=[[int(i), int(j)] for i, j in locations],
                                action="repair" if content.startswith("{{repair:") else
                                "point" if locations else "revise" if content.startswith("{{revise:") else "write"))

    def saved(self, stats, ref):
        draft = next(d for d in reversed(self.drafts) if d["stats"] is stats)
        draft["ref"] = ref

    def rejected(self, stats, content, latest, editable, sources, *, pending=None):
        draft = next(d for d in reversed(self.drafts) if d["stats"] is stats)
        # Keep only the failed author tool argument and its runtime scope, never assistant messages.
        draft["attempt"] = content
        if stats["rejected"] == "repair_incomplete":
            draft["pending"] = True
            return
        if stats["rejected"] in _REPAIR_ERRORS or content.lstrip().startswith("{{repair:"):
            # An explicit null means there was no pending draft. Older snapshots
            # lack the field altogether. Never duplicate the pending text here.
            draft["repair_scope"] = None if pending is None else dict(
                task=pending.task_id, key=pending.key, indices=sorted(pending.errors))
            if pending and pending.table_issue:
                draft["repair_scope"]["table_issue"] = True
            if pending and pending.declaration_issues:
                draft["repair_scope"]["declaration_lines"] = sorted(pending.declaration_issues)
            return
        draft.update(base=latest, editable=sorted(editable) if editable is not None else None,
                     sources=list(sources) if sources is not None else None)
        if sources:
            draft["full_periods"] = {ref: src["full_periods"] for ref, src in sources.items()
                                     if src.get("full_periods")}

    def review(self, stats, receipt, queries):
        draft = next(d for d in reversed(self.drafts) if d["stats"] is stats)
        draft.update(queries=queries, preflight=None if stats["review"] == "no_issue" else
                     _issue(receipt.partition("Draft check, Answer: ")[2]))

    async def flush(self, system, tasks):
        # A sibling of the trial, outside the product policy root, submission and judge.
        folder = self.trial.with_name(self.trial.name + ".private-diagnostics")
        folder.mkdir(mode=0o700)
        for record in tasks:
            task = await system.repos.tasks.get(SCOPE, record["id"])
            evidence = AnalysisEvidence(task, system.artifacts, system.repos.artifacts,
                                        await system.repos.actions.list_for_task(task.id))
            drafts = [d for d in self.drafts if d["task"] == task.id]
            reviews = await system.repos.verifications.list_for_task(task.id)
            tables = {}
            for draft in drafts:
                if "ref" not in draft:
                    continue
                ref = draft["ref"]
                meta = await system.repos.artifacts.get(SCOPE, ref)
                if meta.task_id != task.id or meta.name != "analysis":
                    raise ValueError("unbound draft")
                markdown = (await system.artifacts.read(ref, evidence.actor)).content.decode()
                try:
                    body = _answer(markdown)
                except AnalysisEvidenceError:
                    # A malformed report has no extractable Answer. Keep the bound
                    # artifact in the private snapshot, never the model message.
                    draft.update(markdown=markdown, markdown_positions=list(_positions(markdown)))
                    body = ""
                draft.update(answer=body, positions=list(_positions(body)))
                for verdict in reviews:
                    if verdict.result_ref == ref:
                        sources = next((c.evidence_refs for c in verdict.checks if c.id == "query_evidence"), [])
                        for check in verdict.checks:
                            if check.id == "report_numbers":
                                final = dict(status=check.status.value, sources=sources,
                                             issue=_issue(check.detail or "") if check.status.value == "failed" else None)
                                if bad := re.match(r"evidence\[(\d+)\]: query_ref was not returned", check.detail or ""):
                                    final["issue"] = dict(code="evidence_id", index=int(bad[1]))
                                draft["final"] = final
            receipts = await evidence.receipts("data.query")
            corpus = "\n".join(d.get("answer", "") for d in drafts)
            for table in await evidence.valid_query_tables():
                # Preserve numeric rows including those outside previews. Blank unrelated text.
                keep = set(table.record.series_numeric_columns) | {"period"}
                rows = [[v if col in keep or v in corpus else "" for col, v in zip(table.columns, row, strict=True)]
                        for row in table.rows]
                query = table.record.model_dump(include={"sql", "columns", "row_count", "row_count_capped",
                                                         "series_numeric_columns", "csv_ref"})
                receipt = receipts[table.ref][1]
                preview = receipt.data.get("citation_rows", 0)
                periods = visible_periods(receipt)
                counts = []
                for index in range(min(preview, len(rows))):
                    count = 0
                    for col, name in enumerate(table.columns):
                        if name not in table.record.series_numeric_columns:
                            continue
                        try:
                            _resolve_cell(table, 1, index, col, full_periods=periods)
                        except (CellBindingError, AnalysisEvidenceError):
                            continue
                        count += 1
                    counts.append(count)
                tables[table.ref] = dict(record=query, rows=rows, preview=preview, candidates_per_row=counts,
                                         citation_periods=periods)
            for turn in self.turns:
                turn.update(visible_cells=0, visible_period_rows={})
                for ref, rows in turn["visible_queries"].items():
                    if ref not in tables:
                        continue
                    periods = tables[ref]["citation_periods"]
                    shown = self._period_notices.get((turn["turn"], ref)) == period_notice(periods)
                    if shown and periods:
                        turn["visible_period_rows"][ref] = list(periods)
                    turn["visible_cells"] += sum(n for i, n in enumerate(tables[ref]["candidates_per_row"][:rows])
                                                 if shown or str(i) not in periods)
            for draft in drafts:
                turn = self.turns[draft["turn"]-1]
                draft["point_outcome"] = point_outcome(turn["point_instruction"], draft["points"], draft["stats"],
                                                       draft.get("final", {}).get("issue"))
            terminal = _terminal(record)
            raw = json.dumps(dict(task=task.id, goal=task.goal, drafts=drafts, turns=self.turns, tables=tables,
                                  terminal=terminal),
                             ensure_ascii=False, indent=2)
            for key in ("DEEPSEEK_KEY", "OPENAI_API_KEY", "OPENAI_OFFICIAL_KEY", "CODEX_PENGUINE_KEY"):
                if os.getenv(key) and json.dumps(os.environ[key], ensure_ascii=False)[1:-1] in raw:
                    raise ValueError("credential in private diagnostic")
            with (folder / f"{task.id}.json").open("x", encoding="utf8") as stream:
                stream.write(raw)


class _OfflineEvidence:
    """Read stored rows only. No model, database or execution of archived SQL."""
    def __init__(self, record, refs):
        self.task = SimpleNamespace(id=record["task"], goal=record["goal"])
        self.tables = {ref: QueryTable(ref, _QueryRecord.model_validate(dict(data["record"], source_versions={})),
                                       data["rows"]) for ref, data in record["tables"].items() if ref in refs}

    async def valid_query_tables(self):
        return list(self.tables.values())

    async def table(self, ref):
        if ref not in self.tables:
            raise AnalysisEvidenceError("unknown query")
        return self.tables[ref]

    def use_columns(self, ref, columns):
        pass  # Grain review is separate from the numeric check.


async def _rejected(record, draft):
    """Repeat parsing and cell expansion on the original preview scope, without saving an artifact."""
    text = draft["attempt"]
    if draft.get("pending") or "repair_scope" in draft:
        try:
            if draft.get("pending"):
                validate_replacement(text)
            elif text.lstrip().startswith("{{repair:"):
                scope = draft["repair_scope"]
                if scope is None:
                    return dict(code="repair_base", bad_cells=[])
                original = next((d["attempt"] for d in reversed(record["drafts"])
                                 if d["turn"] < draft["turn"] and "bad_cells" in d["stats"]), "")
                pending = PendingReport(scope["task"], scope["key"], original, dict.fromkeys(scope["indices"], ""),
                                        "table" if scope.get("table_issue") else "",
                                        declaration_issues=dict.fromkeys(scope.get("declaration_lines", ()), ""))
                if original:
                    pending.repair(record["task"], text, goal=record.get("goal", ""))
                else:
                    pending.validate(record["task"], text)
        except CellBindingError as exc:
            return dict(code=exc.code, bad_cells=[])
        return None
    evidence = _OfflineEvidence(record, draft["queries"])
    sources = None if draft["sources"] is None else {
        ref: {"id": query_alias(evidence.task.id, ref), "columns": evidence.tables[ref].columns,
              "full_periods": draft.get("full_periods", {}).get(ref, {})}
        for ref in draft["sources"] if ref in evidence.tables}
    receipts = {}
    for ref in evidence.tables:
        table = record["tables"][ref]
        # Older snapshots contain the original query rows, but no proof of a complete preview label.
        periods = table.get("citation_periods", {})
        receipts[ref] = (None, SimpleNamespace(data={"citation_rows": table["preview"], "citation_periods": periods},
                                               summary=period_notice(periods)))
    try:
        if sources is not None:
            text = expand_rows(text)
        if draft["editable"] is not None:
            text = scoped_revision(text, draft["base"], frozenset(draft["editable"]))
        bound = await expand_cells(text, evidence.task, evidence, receipts, sources=sources,
                                   stage=sources is not None and not text.startswith("{{revise:"))
        if draft["base"] and bound.startswith("{{revise:"):
            lines = bound.splitlines()[1:]
            declarations = [line[2:].strip() for line in lines if line.startswith("+|")]
            if not draft["points"] and not declarations:
                return None
            original = next(d["answer"] for d in record["drafts"] if d.get("ref") == draft["base"])
            if draft["points"]:
                edits = [edit for edit in lines if ":" in edit.partition("|")[0]]
                _cite_points("## Answer\n" + original, edits, sources)
            if declarations and draft["editable"] is not None:
                _append_declarations("## Answer\n" + original, declarations, record["goal"])
    except CellBindingError as exc:
        bad = [{"index": i, "code": code} for i, code in exc.pending.errors.items()] if exc.pending else []
        return dict(code=exc.code, bad_cells=bad)
    return None


async def replay(record):
    results = []
    for draft in record["drafts"]:
        if "answer" not in draft:
            if "attempt" in draft:
                expected = dict(code=draft["stats"]["rejected"], bad_cells=draft["stats"].get("bad_cells", []))
                if expected["code"] in _REPAIR_ERRORS and "repair_scope" not in draft:
                    results.append(dict(turn=draft["turn"], stage="binding", expected=expected, actual=None,
                                        matches=None, unavailable="missing_repair_scope"))
                    continue
                actual = await _rejected(record, draft)
                results.append(dict(turn=draft["turn"], stage="binding", expected=expected, actual=actual,
                                    matches=expected == actual))
            continue
        stages = [key for key in ("preflight", "final") if key in draft]
        for stage in stages or ["offline_only"]:
            expected = draft["final"]["issue"] if stage == "final" else draft.get("preflight")
            if not draft["answer"] and "markdown" not in draft:
                # Older snapshots discarded the original on extraction failure.
                # A synthetic empty heading would spuriously reproduce the error.
                results.append(dict(turn=draft["turn"], stage=stage, expected=expected, actual=None,
                                    observed_review=draft["stats"]["review"], matches=None,
                                    unavailable="missing_original_markdown"))
                continue
            evidence = _OfflineEvidence(record, record["tables"] if stage == "final" else draft["queries"])
            actual = None
            try:
                if stage == "final" and "sources" in draft["final"]:
                    turn = next((t for t in reversed(record["turns"]) if t.get("submitted") == draft["ref"]), {})
                    ids = turn.get("requested_sources", [])
                    if ids == ["@cited"] and draft["final"]["sources"]:
                        ids = list(dict.fromkeys(json.loads(m["ref"])["query_ref"]
                                                for m in _CITATION.finditer(draft["answer"])))
                    for index, ref in enumerate(ids):
                        if ref not in evidence.tables:
                            actual = dict(code="evidence_id", index=index)
                            break
                    if actual is not None:
                        results.append(dict(turn=draft["turn"], stage=stage, expected=expected, actual=actual,
                                            matches=expected == actual))
                        continue
                    if ids != draft["final"]["sources"]:
                        raise AnalysisEvidenceError("[evidence_selection] Submission and receipts differ.")
                answer = _answer(draft["markdown"]) if "markdown" in draft else draft["answer"]
                await _current_text(evidence, answer, answer=True)
            except AnalysisEvidenceError as exc:
                actual = _issue(str(exc))
            results.append(dict(turn=draft["turn"], stage=stage, expected=expected, actual=actual,
                                matches=None if stage == "offline_only" else expected == actual))
    return results


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("snapshot", type=Path)
    parser.add_argument("--trial", type=Path, help="check the task and verifier in this solve directory")
    parser.add_argument("--data", type=Path, help="official/ directory for independent submission verification")
    parser.add_argument("--status-only", action="store_true", help="skip draft replay")
    args = parser.parse_args()
    snapshot = json.loads(args.snapshot.read_bytes())
    case = None
    if args.data:
        if not args.trial:
            parser.error("--data requires --trial")
        from . import dacomp_official as official

        bank = args.data / official.SUITE
        uid = official.read(args.trial / "run.json")["case"]
        case = official.prepare(bank, uid, official.questions(bank)[uid], large_sqlite=True)
    status = terminal_status(snapshot, trial=args.trial, case=case)
    rows = [] if args.status_only else asyncio.run(replay(snapshot))
    print(json.dumps(dict(terminal=status, checks=rows), indent=2))
    if args.status_only:
        raise SystemExit(0)
    if not rows or any(row["matches"] is False for row in rows):
        raise SystemExit(1)
    if any(row.get("unavailable") for row in rows):
        raise SystemExit(2)
