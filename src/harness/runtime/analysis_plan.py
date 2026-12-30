"""Progress for versioned analysis. Rebuild from the guarded transcript, never a second task store."""

from __future__ import annotations

from dataclasses import dataclass, field, replace
import json
import re

from ..analysis_cohorts import predictive_question
from ..analysis_request import (
    COLUMN_NAME, DRIVER_QUESTION, QUESTION_BULLET, analysis_request, event_window_request, monthly_request,
)
from ..contracts import RemainingBudget, ToolCall, canonical_hash, canonical_json
from ..results.checkers.analysis_evidence import SQL_GOAL_TAG
from ..results.checkers.analysis_stack import stack_intent_id

PLAN_KIND = "analysis_plan"
_LIMIT_REVIEW = {
    "aggregate_groups": "these group totals do not establish independent membership. If the comparison affects "
                        "the decision, check membership on underlying keys and comparable dates before acting",
    "shared_members": "the same identifiers appear across groups. Check whether their observation dates "
                      "also overlap before using a group as an independent control",
    "shared_observations": "the same identifier and date appear across groups. Count unique subject-dates, "
                           "quantify overlap and repeat the comparison on disjoint, time-matched observations. "
                           "Keep the population receiving the proposed action intact when constructing its "
                           "outside comparison. Removing members from both sides answers a different question. "
                           "State which comparison supports the requested action and whether the decision changes",
    "chronology": "check the time definitions and counting unit before excluding any conflicts",
    "discordance": "compare decisions under both definitions and quantify disagreements",
    "ordering": "verify the two compared fields and the unit of the filtered count",
    "subset": "verify the subset definition and its denominator",
    "support": "check common support before generalizing a subgroup estimate",
    "tracking": "exclude unknown exposure from nonusers and show the denominator",
    "pairs": "show exclusions where no complete pairs remain and withhold that change estimate",
    "join": "verify the unit and fanout before relying on joined totals",
}
_OUTPUTS = {"analysis": "artifacts.write", "chart": "charts.render", "report": "reports.render"}
_SPLIT = re.compile(r"[;；？?]\s*|，?然后|并且|并给出|并分析|再计算|\b(?:and )?then\b|"
                    r"\band (?=(?:explain|recommend|compare|rank|predict|forecast|calculate|report)\b)|"
                    r"(?<!\b[A-Za-z])\.\s+(?=(?:compare|calculate|estimate|evaluate|explain|identify|quantify|"
                    r"rank|recommend|assess|break down|conclude|determine|verify)\b)|"
                    r"。\s*(?=比较|计算|分析|评估|解释|分解|给出|验证)", re.I)
_DECIDE = re.compile(
    r"\b(?:invest\w*|prioriti[sz]\w*|rollout|pilot|expand|allocat\w*|scale up)\b|投资|优先|试点|推广|资源分配", re.I)
_TAG = re.compile(r"^\s*\[goals (\d{1,2}(?:[,;]\s*\d{1,2}){0,23})\]", re.I)
_LEADING_COMMENTS = re.compile(r"\A(?:\s*(?:--[^\n]*(?:\n|$)|/\*.*?\*/))+\s*", re.S)
_ROWS = re.compile(r"(?m)^[1-9][\d,]* rows(?: \(capped\))?; showing [1-9]\d*\. Columns: ")
_SCHEMA_PROBE = re.compile(
    r'\bfrom\s+(?:"?(?:information_schema|pg_catalog)"?\s*\.|(?:pragma_table_info|duckdb_columns|duckdb_tables)\s*\()'
    r'|^\s*select\s+(?:distinct\s+)?typeof\s*\([^()]+\)(?:\s+as\s+\w+)?\s+from\b', re.I)
_BASIC_PROBE = re.compile(
    rf"\s*select\s+(?:count\s*\(\s*[*1]\s*\)|distinct\s+{COLUMN_NAME})(?:\s+(?:as\s+)?{COLUMN_NAME})?"
    rf"\s+from\s+{COLUMN_NAME}(?:\s+limit\s+\d+)?\s*;?\s*", re.I)


def _source_query(sql: str) -> bool:
    """Exclude obvious probes from forced writing, not from normal query evidence."""
    if _SCHEMA_PROBE.search(sql):
        return False
    return bool(re.search(r"\bfrom\b", sql, re.I) and not re.fullmatch(
        r'\s*select\s+\*\s+from\s+(?:"[^"]+"|\w+)\s+limit\s+\d+\s*;?\s*', sql, re.I))


def _retry_sql(args: dict) -> str:
    text = str(args.get("sql", "")).strip()
    # Whitespace inside quoted data, identifiers and comments can be significant.
    if any(token in text for token in ("'", '"', "$", "--", "/*")):
        return text
    return " ".join(text.split())


def independent_queries(messages: list[dict], calls: list[ToolCall]) -> bool:
    """Do not pre-dispatch a later call that deduplication or a failed read could suppress."""
    return (
        all(c.tool == "data.query" and c.native_call_id and c.args.keys() <= {"sql", "limit", "full_csv"}
            and c.args.get("full_csv", False) is False
            and isinstance(c.args.get("sql"), str) and not repeated_sql_failure(messages, c.args)
            for c in calls)
        and len({c.native_call_id for c in calls}) == len({_retry_sql(c.args) for c in calls}) == len(calls)
    )


def repeated_sql_failure(messages: list[dict], args: dict) -> bool:
    """Stop a third known-invalid request. Never veto a changed projection or new catalog."""
    failures = 0
    calls = {}
    for message in messages:
        if message["role"] == "assistant":
            calls = {c["id"]: c.get("args", {}) for c in message.get("tool_calls", []) if c["name"] == "data.query"}
        elif message["role"] == "tool" and message.get("name") == "data.connect":
            failures = 0
        elif message["role"] == "tool" and message.get("name") == "data.query":
            prior = calls.get(message.get("tool_call_id"))
            if not prior:
                continue
            text = message.get("content", "")
            if not message.get("is_error"):
                failures = 0
                continue
            if not text.startswith(("status: failed\nerror (invalid_request): invalid science field ",
                                    "status: failed\nerror (invalid_request): science column missing ",
                                    "status: failed\nerror (invalid_request): cannot parse sql:",
                                    "status: failed\nerror (tool_error): query failed: BinderException:")):
                continue
            # Preview length and CSV export cannot repair binding or projection.
            if (_retry_sql(prior) == _retry_sql(args)
                    and canonical_hash(prior.get("science")) == canonical_hash(args.get("science"))):
                failures += 1
    return failures >= 2


@dataclass(frozen=True)
class AnalysisPlan:
    goals: int
    basis: str
    outputs: tuple[str, ...]
    csv: bool
    outputs_only: bool
    decision: bool = False
    decision_goals: tuple[int, ...] = ()
    event_window: bool = False
    predictive: bool = False
    monthly: bool = False

    @property
    def analysis_only(self) -> bool:
        return self.outputs_only and self.outputs == ("analysis",)

    def can_finish_report(self, messages: list[dict], evidence: list[str]) -> bool:
        """Limit a last-resort write to actual data, never a failed probe or flagged join."""
        progress = _progress(messages, set(evidence), self.goals)
        return (self.analysis_only and bool(progress.latest_source) and not _BASIC_PROBE.fullmatch(progress.latest_source)
                and not progress.historical
                and not progress.problem and not progress.partial and not progress.grain_warning
                and (not progress.observed or len(progress.linked) == self.goals))

    @classmethod
    def draft(cls, goal: str, required: list[str], *, required_actions: bool = False,
              closing: bool = False) -> AnalysisPlan | None:
        question, counted, schema, rules = analysis_request(goal)
        outputs = tuple(key for key in _OUTPUTS if key == "analysis" or key in required)
        count = len(QUESTION_BULLET.findall(counted))
        basis = "list items"
        if count < 2:
            count = sum(bool(part.strip()) for part in _SPLIT.split(counted))
            basis = "request parts"
        elif counted != question:
            # A question before the reference can be followed by several listed tasks.
            prefix = QUESTION_BULLET.split(counted, maxsplit=1)[0].rstrip()
            if prefix.endswith(("?", "？")):
                count += sum(bool(part.strip()) for part in _SPLIT.split(prefix))
                basis = "request parts"
        # CSV selection can be a submission prerequisite even when the only
        # named artifact is Markdown. Leave those turns open for export queries.
        outputs_only = (set(required) == set(outputs) and not required_actions and not schema
                        and not re.search(r"^CSV output (?:schema|files):|\bfull_csv\s*=\s*true\b", goal, re.I | re.M)
                        and not stack_intent_id(goal))
        intent = analysis_request(goal, for_hints=True)[1]
        prose = outputs_only or (not required and not required_actions and not schema and not rules)
        decision = bool(prose and DRIVER_QUESTION.search(intent) and _DECIDE.search(intent) and re.search(
            r"\b(?:adopt\w*|expos\w*|usage|users?|participants?|reach|conversion|uptake|treat\w*)\b"
            r"|使用|采用|覆盖|触达|转化|干预|参与|暴露", intent, re.I))
        event_window = prose and event_window_request(intent)
        predictive = prose and predictive_question(intent)
        if (count < 2 and len(outputs) == 1 and not schema and not closing and not rules
                and not (decision or event_window or predictive)):
            return None
        targets = ()
        if decision:
            if basis == "list items":
                starts = [m.start() for m in QUESTION_BULLET.finditer(counted)] + [len(counted)]
                parts = [counted[i:j] for i, j in zip(starts, starts[1:])]
            else:
                parts = [part for part in _SPLIT.split(counted) if part.strip()]
            if len(parts) == count:
                targets = tuple(i for i, text in enumerate(parts, 1) if i <= 12 and _DECIDE.search(text))
        return cls(max(count, 1), basis, outputs, bool(schema), outputs_only, decision, targets, event_window,
                   predictive, prose and monthly_request(intent))

    def with_workflow(self, messages: list[dict]) -> AnalysisPlan:
        """Use the first accepted breakdown for prose, never renumber an explicit list."""
        if self.basis == "list items" or self.csv:
            return self
        calls = {}
        for msg in messages:
            if msg.get("role") == "assistant":
                calls = {c["id"]: c.get("args", {}).get("objectives", [])
                         for c in msg.get("tool_calls", []) if c["name"] == "data.workflow_plan"}
            elif (msg.get("role") == "tool" and msg.get("name") == "data.workflow_plan"
                  and not msg.get("is_error")):
                objectives = calls.get(msg.get("tool_call_id"), [])
                if isinstance(objectives, list) and 2 <= len(objectives) <= 12:
                    if len(objectives) < self.goals:
                        break
                    targets = tuple(i for i, text in enumerate(objectives, 1)
                                    if self.decision and isinstance(text, str) and _DECIDE.search(text))
                    return replace(self, goals=len(objectives), basis="planned outcomes", decision_goals=targets)
        return self

    def repeated_prefix(self, calls: list[ToolCall], slots: int, messages: list[dict],
                        artifacts: dict[str, str], evidence: list[str]) -> int:
        """Protect requested writes in an oversubscribed batch, without reordering calls."""
        excess = len(calls) - slots
        if excess <= 0 or slots <= 0 or not evidence:
            return 0
        writes = {_OUTPUTS[name] for name in self.outputs if name not in artifacts}
        for call in calls[excess:]:
            if call.tool not in writes or (call.tool == "artifacts.write" and call.args.get("name") != "analysis"):
                return 0
            writes.remove(call.tool)
        # Identical SQL need not be deterministic. Only prioritize writes that
        # already chose the previous receipt. Never manufacture a new result.
        payload = canonical_json([c.args for c in calls[excess:]])
        cited = set(re.findall(r"(?:\b|\\[nrt])(art_[a-f0-9]{32})\b", payload))
        reusable = _progress(messages, cited.intersection(evidence), self.goals, collect_queries=True).reusable
        if all(c.tool == "data.query" and canonical_hash(c.args) in reusable for c in calls[:excess]):
            return excess
        return 0

    def turn(self, messages: list[dict], available: set[str], artifacts: dict[str, str],
             evidence: list[str], remaining: RemainingBudget, reserve: int, last_turn: bool,
             *, work_turns: int | None = None) -> tuple[str, str | None]:
        """Only successful tool receipts count. Tags describe intent, never semantic correctness."""
        needed = [name for name in self.outputs if name not in artifacts]
        writable = [name for name in needed if _OUTPUTS[name] in available]
        # Independent writes fit in one batch, each consumes one tool reservation.
        rounds = remaining.model_calls - max(1, reserve)
        if work_turns is not None:
            rounds = min(rounds, work_turns)
        rounds = max(0, rounds - int(bool(writable)))
        slots = max(0, remaining.tool_calls - len(writable))
        tight = last_turn or not rounds or not slots
        progress = _progress(messages, set(evidence), self.goals)
        # The last model-work turn already has an explicit write reminder.
        # A lone tool slot can run out earlier, even just after the first result.
        if (self.analysis_only and self.goals == 1 and not progress.followed_up and not progress.repair_pending
                and remaining.tool_calls != 1
                and not (self.predictive and self.monthly and not any(m["role"] == "assistant" for m in messages))
                and not ((self.decision or self.event_window or self.predictive)
                         and (progress.usable or progress.new_limits))):
            return "", None
        # A query-only reply here cannot inform a later write. Do not force a
        # single tool for multi-artifact batches, CSV or estimated token cutoffs.
        final_write = (self.outputs_only and not last_turn and needed == writable
                       and 0 < len(needed) <= remaining.tool_calls and remaining.model_calls > reserve > 0
                       and (remaining.model_calls == reserve + 1 or (remaining.tool_calls == len(needed) and progress.usable)))
        initial = not any(m.get("kind") == PLAN_KIND for m in messages) or not any(
            m["role"] == "assistant" for m in messages)
        if self.basis == "planned outcomes":
            initial = not any(m.get("kind") == PLAN_KIND and "planned outcomes" in m.get("content", "")
                              for m in messages)
        # Receipts are already in the transcript. Repeat only actionable progress.
        lines = []
        if progress.failed:
            lines.append(f"Earlier failed calls {progress.failed}.")
        if (initial and self.monthly and not progress.usable and not tight
                and not any(m.get("kind") == PLAN_KIND and "Monthly scope:" in m.get("content", "") for m in messages)
                and "analysis" in writable and "data.query" in available):
            lines.append("Monthly scope: check missing and repeated months per entity before computing changes. "
                         "Follow the requested calendar. Aggregate flows and select a justified snapshot for stocks. "
                         "Use month offsets throughout, including controls. Label any row-based proxy separately.")
        if self.goals > 1:
            if initial:
                lines.append(f"Track {self.goals} {self.basis} in order. Start SQL with /* [goals 1,2] */ "
                             "for shared evidence. Cite main answers first. Match population, denominator, "
                             "time window and comparison groups. Flag gaps. Checks cannot replace answers.")
                if self.goals >= 3:
                    lines.append("Quantify requested relationships, not just averages. If a join is unsupported, "
                                 "test relevant associations within each source and state what remains unidentified.")
            if (self.basis == "planned outcomes" and progress.usable and not progress.observed
                    and "analysis" in needed):
                lines.append("Check each outcome against a result. Resolve gaps where possible or state limits.")
            if progress.observed:
                pending = sorted(set(range(1, min(self.goals, 12) + 1)) - progress.observed)
                review = sorted(progress.observed - progress.linked)
                if progress.linked:
                    lines.append(f"Query-linked {sorted(progress.linked)}.")
                if review:
                    lines.append(f"Review flagged receipts for {review} or state limitations.")
                if progress.partial:
                    lines.append(f"Partial or unknown SQL scope for {sorted(progress.partial)}. "
                                 "Check missing sources, measures and join-key multiplicity or disclose the gap.")
                if pending:
                    lines.append(f"Review unlinked {pending}.")
                if self.goals > 12:
                    lines.append("Review items beyond the first twelve too.")
                if not pending and not review:
                    lines.append("Tags are not verification. Check each answer against its evidence.")
        room = (not tight and not final_write and not progress.historical
                and "analysis" in writable and "data.query" in available)

        def review_due(label: str) -> bool:
            return room and progress.usable and not progress.failed_write and not any(
                m.get("kind") == PLAN_KIND and label in m.get("content", "") for m in messages)

        if self.goals > 1 and not self.csv and review_due("Report check:"):
            lines.append("Report check: cite relevant overall and subgroup results together. Explain reversals. "
                         "If a cutoff or population matters, test a plausible alternative (e.g. peer baseline) "
                         "and show who changes. Give proxy time coverage and denominator. State the action and "
                         "decisive limitation once. Move query details to Evidence.")
        if self.predictive and review_due("Prediction review:"):
            lines.append("Prediction review: use only information available at each cutoff. Count distinct "
                         "subject-dates and repeated subjects. Separate early, target and late outcomes without "
                         "overlap. On comparable periods show denominators and compare combined signals with "
                         "individual signals and a baseline. Match the denominator to who would actually receive "
                         "the action. Separate screening accuracy from the effect of acting.")
        if self.predictive and self.monthly and review_due("Warning review:"):
            lines.append("Warning review: for event prediction, anchor each population independently. "
                         "Check eligible months at each lead and apply the same follow-up rule to controls. "
                         "Replay the first actionable alert per entity. Separate misses, false alarms and unknown "
                         "outcomes. Give counts and rates with the relevant denominators.")
        if self.event_window and not progress.paired and review_due("Event review:"):
            lines.append("Event review: verify a dated anchor and stable subject ID. Where justified, test "
                         "a clearly labelled proxy separately from the requested outcome. Quantify exclusions "
                         "and within-subject changes using paired_window or SQL. If pairing is impossible, "
                         "report coverage and the closest defensible comparison without inventing events.")
        if self.decision and review_due("Decision review:"):
            review = progress.decision_review(self.decision_goals)
            if review:
                lines.append(review)
        if room and not progress.repair_pending and (self.decision or self.event_window or self.predictive):
            updates = []
            for issue, cue in _LIMIT_REVIEW.items():
                targets = progress.new_limits.get(issue, set())
                if self.decision_goals and not self.event_window and not issue.startswith("shared_"):
                    targets = targets.intersection((0, *self.decision_goals))
                if targets:
                    scope = f"goals {sorted(targets)} " if 0 not in targets else ""
                    updates.append(scope + cue)
            if updates:
                lines.append("Comparison review: " + "; ".join(updates)
                             + ". Rows may repeat subjects. Recheck or narrow the conclusion if affected.")
        if self.csv and not progress.exported:
            lines.append("Final CSV pending. Check full_csv output against the requested schema.")
        if final_write and progress.usable:
            calls = [_OUTPUTS[key] for key in needed]
            lines.append(f"Pending {', '.join(needed)}. Call {', '.join(calls)} in this turn and reserve submission. "
                         "No more queries. Cite only supporting query refs. State unverified gaps. "
                         "Do not infer zero from missing data.")
            if progress.grain_warning:
                lines.append("Exclude unresolved JOIN totals and explain the grain risk.")
            return " ".join(lines), calls[0] if len(calls) == 1 else None
        if progress.problem:
            lines.append(progress.problem)
        if not evidence and not progress.historical and "data.query" in available:
            if any("Verified DE stages (data only)" in m.get("content", "") for m in messages[:2]):
                lines.append("Use the published input. Check DE warnings and stage counts before interpreting it.")
            if progress.connected:
                if self.goals > 1 and slots >= 2 and not tight and not progress.failed:
                    lines.append("Use prepared fields. Batch independent checks with answers. Reuse previews.")
                else:
                    lines.append("Use prepared fields and grain.")
            elif "data.connect" in available:
                lines.append("Connect inputs. Review preparation.")
        if needed:
            repair_window = (self.analysis_only and self.goals > 1 and progress.usable
                             and not progress.historical and not progress.exported)
            lines.append(f"Pending {', '.join(needed)}.")
            if len(writable) < len(needed):
                lines.append("Report unavailable outputs.")
            if len(writable) > remaining.tool_calls:
                lines.append("Too few tool calls for all outputs. State the missing deliverables.")
            elif self.analysis_only and final_write and not progress.historical:
                lines.append("No clear nonempty result for delivery. Do not claim completion. "
                             "Explain missing evidence or unresolved risks.")
            elif tight and (progress.usable or progress.historical or progress.exported):
                lines.append("Stop optional work. Batch supported outputs and reserve submission.")
            elif tight:
                lines.append("Only essential evidence now. If supported, write and reserve submission. State gaps.")
            elif (repair_window and rounds == 3 and slots >= 3 and not progress.partial
                  and len(evidence) >= 2 and not progress.problem):
                lines.append("Verify all requested outcomes now. Write once supported to reserve "
                             "two citation repairs and submission.")
            elif repair_window and rounds == 2 and slots >= 2:
                lines.append("Batch essential remaining checks now. Next: write, repair if needed, submit.")
            elif (repair_window and (rounds == 1 or slots == 1) and progress.latest_source
                  and not progress.problem and not progress.grain_warning and not progress.partial
                  and (not progress.observed or len(progress.linked) == self.goals)):
                lines.append("Stop optional work. Write if supported now to leave one repair before submission. "
                             "Only query if an essential answer is missing.")
            elif work_turns == 2 and self.goals > 1 and self.outputs_only and not progress.historical:
                # One retrieval can still inform a write. Neither rows nor goal tags prove coverage.
                if needed != writable or "data.query" not in available or not (progress.connected or evidence):
                    lines.append("State any gaps.")
                elif not progress.usable:
                    lines.append("Key query now if needed.")
                elif progress.problem or progress.partial or (progress.observed and len(progress.linked) < self.goals):
                    lines.append("Query gaps or flag them.")
                elif "analysis" in writable:
                    lines.append("Stop optional work. Write if supported.")
                else:
                    lines.append("Render if supported.")
            elif rounds == 1 and "analysis" in writable and progress.usable and (not self.csv or progress.exported):
                lines.append("Stop optional work. Verify or write. Allow fixes.")
            else:
                lines.append(f"≤{rounds} work turns, ≤{slots} tools.")
                if initial:
                    lines.append("Batch independent calls. Reserve repair and delivery.")
        else:
            lines.append("Check coverage and cite supporting receipts only. Submit if complete.")
        return " ".join(lines), None


@dataclass
class _Progress:
    observed: set[int] = field(default_factory=set)
    linked: set[int] = field(default_factory=set)
    partial: set[int] = field(default_factory=set)
    reusable: set[str] = field(default_factory=set)
    failed: int = 0
    connected: bool = False
    historical: bool = False
    exported: bool = False
    usable: bool = False
    latest_source: str = ""
    followed_up: bool = False
    grain_warning: bool = False
    problem: str = ""
    failed_write: bool = False
    repair_pending: bool = False
    paired: bool = False
    comparisons: dict[int, set[str]] = field(default_factory=dict)
    new_limits: dict[str, set[int]] = field(default_factory=dict)

    def observe_columns(self, columns: set[str], goals: set[int]) -> None:
        found = set()
        # Only projection names from a successful, scoped receipt. Never parse row values.
        # Equivalent SQL may suppress a cue, but no projection can grant verification.
        if {"paired_n", "mean_change"} <= columns or {"pre_mean", "post_mean", "pairs"} <= columns:
            self.paired = True
        if {"eligible", "unknown"} <= columns or {"eligible_n", "observed_n"} <= columns:
            found.add("coverage")
        if {"overlap_n", "adjusted_gap"} <= columns or {"stratum", "treated_mean", "control_mean"} <= columns:
            found.add("adjusted")
        if {"reach_gap_r", "domain_gap"} & columns:
            found.add("reach")
        if {"scenario_total_gap", "pilot_gap"} & columns:
            found.add("pilot")

        for goal in goals or {0}:
            self.comparisons.setdefault(goal, set()).update(found)

    def decision_review(self, targets: tuple[int, ...]) -> str:
        items = {
            "coverage": "use one explicit active cohort and date range for exposure and reach, separate unknowns and vary eligibility",
            "adjusted": "compare raw and within-baseline gaps on common support, test prior activity intensity and regression sensitivity",
            "reach": "compare reach vs adjusted gap across candidates or domains, not across individuals",
            "pilot": "size a pilot under explicit adoption, zero-effect and downside assumptions",
        }
        gaps = []
        # A result for a different decision cannot discharge this comparison.
        # When tags are absent, use only the unscoped receipts as advisory evidence.
        scoped = targets if targets and self.observed else ()
        for key, cue in items.items():
            if scoped:
                missing = [i for i in scoped if key not in self.comparisons.get(i, ())]
                if missing:
                    gaps.append(f"goals {missing} {cue}")
            elif not any(key in found for found in self.comparisons.values()):
                gaps.append(cue)
        if not gaps:
            return ""
        return ("Decision review: match the outcome, comparison groups and unit for each choice. "
                + "; ".join(gaps) + ". For binary exposures consider stratified "
                "with diagnostics:true, optional window and uptake. Reuse equivalent SQL. If unsupported, "
                "explain the limitation and how it changes the decision. Lead with choices and trade-offs. "
                "For a proposed pilot give the evaluation window and stopping criteria.")


def _scope(line: str) -> set[str]:
    tables, _, fields = line.removeprefix("SQL inputs: ").partition(" | ")
    if not tables or not fields or "?" in line:
        return set()
    return {"table:" + t for t in tables.split(",")} | {"field:" + f for f in fields.split(",")}


def _progress(messages: list[dict], refs: set[str], goals: int, *, collect_queries: bool = False) -> _Progress:
    state = _Progress()
    seen_limits = set()
    flagged: dict[int, set[str]] = {}
    queries = {}
    labels = {}
    for message in messages:
        if message.get("kind") == PLAN_KIND:
            # A generic plan, a suppressed optional note or a tight-budget reminder
            # does not acknowledge a limitation. Only the delivered cue counts.
            review = message.get("content", "").partition("Comparison review: ")[2]
            for issue, cue in _LIMIT_REVIEW.items():
                if cue in review:
                    for goal in state.new_limits.pop(issue, ()):
                        seen_limits.add((goal, issue))
        if message["role"] == "assistant":
            tag = _TAG.match(message.get("content", ""))
            queries = {c["id"]: c.get("args", {}) for c in message.get("tool_calls", []) if c["name"] == "data.query"}
            groups = tag[1].split(";") if tag else []
            labels = dict(zip(queries, groups)) if len(groups) == len(queries) else {}
            if not tag:
                for key, args in queries.items():
                    if match := SQL_GOAL_TAG.match(str(args.get("sql", ""))):
                        labels[key] = match[1]
            state.problem = ""
            continue
        if message["role"] != "tool":
            continue
        name = message.get("name")
        # Successful older receipts remain usable for normal work. Only the
        # latest healthy query can justify taking away the query tool.
        if message.get("is_error") or name in ("data.connect", "data.query"):
            state.latest_source = ""
        if message.get("is_error"):
            state.failed += 1
            state.problem = "Review failed calls. Fix before retry."
            if name == "artifacts.write":
                state.failed_write = state.repair_pending = True
                detail = message.get("content", "")[:600]
                if "[reference_period_column]" in detail or "[period_mismatch]" in detail:
                    state.problem = ("The report failed a time check. Inspect the cited row and the surrounding "
                                     "date. If the required interval is absent, query its actual scope AS period "
                                     "and rebind the affected claims. Do not relabel a different interval.")
        elif name == "data.connect":
            state.connected = True
            state.reusable.clear()
            state.comparisons.clear()
            state.paired = False
            state.new_limits.clear()
            seen_limits.clear()
        elif name == "memory.read":
            # An approved filter is not an archived measurement. It still needs a query.
            try:
                receipt, _ = json.JSONDecoder().raw_decode(message.get("content", "").partition("\n")[2].lstrip())
            except (ValueError, RecursionError):
                receipt = None
            if not isinstance(receipt, dict) or receipt.get("kind") != "fact":
                state.historical = True
        elif name == "artifacts.read" and state.usable:
            state.followed_up = True
        elif name == "data.query":
            text = message.get("content", "")
            head = text.split("\n", 6)
            index = 2 if len(head) > 1 and head[1].startswith("csv_ref ") else 1
            if (len(head) <= index or not head[index].startswith("query_ref: ")
                    or head[index].removeprefix("query_ref: ") not in refs):
                continue
            # Keep the requested scope of a successful but flagged result across
            # turns. Only unflagged receipts may count as linked or reusable.
            call_id = message.get("tool_call_id")
            group = labels.get(call_id)
            indices = {int(n) for n in group.split(",") if 1 <= int(n) <= min(goals, 12)} if group else set()
            state.observed.update(indices)
            detail = head[index + 1] if len(head) > index + 1 else ""
            limits = set()
            if detail.startswith("Comparison limits: "):
                reported = set(detail.removeprefix("Comparison limits: ").split(","))
                if reported <= _LIMIT_REVIEW.keys():
                    limits = reported
                index += 1
                detail = head[index + 1] if len(head) > index + 1 else ""
            scope = None
            if detail.startswith("SQL inputs: "):
                scope = _scope(detail)
                detail = head[index + 2] if len(head) > index + 2 else ""
            if detail.startswith(("CSV not suitable for final delivery.", "CSV generated. Required values")):
                state.problem = "Revise the export or reuse a valid earlier result."
                continue
            if "\n0 rows; no rows returned." in text:
                state.problem = ("Check filter values and unmatched keys against the source. "
                                 "Explain genuine absence without relaxing the requested filters.")
                continue
            sql = _LEADING_COMMENTS.sub("", str(queries.get(call_id, {}).get("sql", "")))
            header = _ROWS.search(text)
            # A grain warning blocks reuse below. It must not hide a separate
            # comparison risk from the same successful, uncapped query.
            if (head[0] == "status: succeeded" and header and "(capped)" not in header[0]
                    and call_id in queries and _source_query(sql)):
                state.repair_pending = False
                for issue in limits:
                    for goal in indices or ({0} if not group else set()):
                        if (goal, issue) not in seen_limits:
                            state.new_limits.setdefault(issue, set()).add(goal)
            # Inspect the connector header, not strings contained in data cells.
            identity = detail.startswith("Identity conflict: ")
            if identity or "\nJOIN grain review:" in text:
                state.grain_warning = True
                state.problem = ("Verify the counting unit and repeated contributions before relying on sums."
                                 if identity else "Resolve the grain warning before relying on the result.")
                if scope is not None:
                    for goal in indices:
                        previous = flagged.get(goal, scope)
                        # Another warning on a subset cannot shrink the scope
                        # still requiring review. An unknown scope stays unknown.
                        flagged[goal] = previous | scope if previous and scope else set()
                        state.linked.discard(goal)
                continue
            if detail.startswith("Full CSV generated."):
                state.exported = True
            if call_id in queries and not _source_query(sql):
                # Preview and schema probes cannot clear pending analysis or JOIN warnings.
                continue
            if head[0] == "status: succeeded" and header and call_id in queries:
                state.followed_up |= state.usable
                state.usable = True
                state.latest_source = sql
                if "(capped)" not in header[0]:
                    fields = text[header.end():].partition("\n")[0]
                    state.observe_columns({col.strip().lower() for col in fields.split(",")}, indices)
            if collect_queries and call_id in queries:
                state.reusable.add(canonical_hash(queries[call_id]))
            for goal in indices:
                # A narrower or opaque follow-up cannot clear a multi-source
                # warning just by repeating the model's original goal labels.
                if goal in flagged and not (scope and flagged[goal] and flagged[goal] <= scope):
                    state.partial.add(goal)
                    continue
                flagged.pop(goal, None)
                state.partial.discard(goal)
                state.linked.add(goal)
    return state
