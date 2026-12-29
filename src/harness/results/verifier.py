"""Verifier: decides whether a candidate result is done (spec 4.1 step 7, 6.3).

The model saying "done" only produces a ``CandidateResult``. The Verifier runs
the checks fixed in the task's acceptance at creation time and returns
``passed``, ``failed`` or ``inconclusive``:

* ``passed`` only when every check passed; then ``result_ref`` is the
  deliverable artifact and the task may become ``succeeded``.
* ``failed`` when any check failed (the result is wrong or incomplete).
* ``inconclusive`` when nothing failed but something could not be decided
  (an unknown checker, a check that cannot run). It is never treated as
  passed: the Runner turns it into ``waiting`` for the user (spec 6.3).

The Verifier runs the task's acceptance ``checks`` (each with its parameters)
and any missing ``required_checks`` from the capability pack. The task's
``required_artifacts`` and the pack's ``result_schema`` also apply. A checker named in
the acceptance but not offered by the pack is reported as unverified rather
than run, so a request cannot pick checkers the pack never promised.

Every verification is stored through ``VerificationRepository`` and a
``verification_recorded`` event is written, so the commit step can confirm
the passed verification belongs to the same ``result_ref``.
"""

from __future__ import annotations

import hashlib
import re
from contextlib import contextmanager
from contextvars import ContextVar
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Protocol

from ..capabilities.registry import CapabilityPack, CapabilityRegistry
from ..contracts import (
    Action,
    Actor,
    AgentRole,
    CandidateResult,
    CheckResult,
    CheckSpec,
    Event,
    EventType,
    FeatureFlags,
    HarnessError,
    NotFound,
    Task,
    VerificationResult,
    VerificationStatus,
    utcnow,
)
from ..interfaces import ArtifactStore
from ..capabilities.analysis import ANALYSIS_V4, ANALYSIS_V5, VERSIONED_ANALYSIS, analysis_contract, analysis_pack
from ..storage.repositories import ArtifactRepository, Repositories
from .checkers import query_evidence
from .checkers.analysis_artifacts import (
    single_answer_figure,
    GRAIN_NOTICE_CHECK, GRAIN_NOTICE_TEXT,
    GRAIN_OUTPUT_CHECK, GRAIN_REVIEW_CHECK, GRAIN_REVIEW_TEXT, chart_provenance, draft_number_issue, delivery_evidence, report_numbers,
)
from .checkers.analysis_evidence import AnalysisEvidence

_query_trace: ContextVar[list | None] = ContextVar("query_trace", default=None)


@contextmanager
def capture_query_checks():
    """Opt-in, request-local diagnostics. Never feed observations back into a model."""
    checks = []
    token = _query_trace.set(checks)
    try:
        yield checks
    finally:
        _query_trace.reset(token)


CHECKER_VERSION = "verifier@1"
PASSED, FAILED, INCONCLUSIVE = VerificationStatus.PASSED, VerificationStatus.FAILED, VerificationStatus.INCONCLUSIVE
# Text types the document checkers can read.
TEXT_TYPES = ("text/", "application/json", "application/markdown")
MAX_CHECK_BYTES = 5 * 1024 * 1024


@dataclass
class CheckContext:
    """What one checker may look at."""

    task: Task
    candidate: CandidateResult
    pack: CapabilityPack
    actor: Actor
    artifacts: ArtifactStore
    actions: Sequence[Action] = ()
    artifact_records: ArtifactRepository | None = None
    grain_review_refs: set[str] = field(default_factory=set)
    grain_unchecked_refs: set[str] = field(default_factory=set)
    grain_review_outputs: set[str] | None = None
    delivery_queries: set[str] = field(default_factory=set)
    supporting_queries: set[str] = field(default_factory=set)
    csv_output: bool = False
    output_evidence: list[str] | None = None
    complete_report: bool = False
    cited_only: bool = False
    query_sources: dict[str, set[str]] = field(default_factory=dict)
    query_checks: list[dict] | None = None

    def track_sources(self, source: str, refs) -> None:
        if self.query_checks is not None:
            for ref in refs:
                self.query_sources.setdefault(ref, set()).add(source)

    def query_event(self, stage: str, submitted: set[str]) -> dict:
        rows = self.query_checks or []
        sources = {hashlib.sha256(ref.encode()).hexdigest(): sorted(kinds)
                   for ref, kinds in self.query_sources.items()}
        for row in rows:
            row["sources"] = sources.get(row["ref_sha256"], [])
        added = set(self.candidate.evidence_refs) - submitted
        return {"stage": stage, "queries": rows, "auto": bool(self.complete_report and added),
                "added": len(added), "binding_matches": added == set(self.output_evidence or ())}

    def target_names(self, spec: CheckSpec) -> list[str]:
        """Artifacts a document check applies to: ``artifact`` / ``artifacts``
        in the check, else the pack's deliverable, else all named outputs."""
        params = spec.model_dump(exclude={"id"})
        if isinstance(params.get("artifacts"), list):
            return [str(a) for a in params["artifacts"]]
        if params.get("artifact"):
            return [str(params["artifact"])]
        if self.pack.result_artifact:
            return [self.pack.result_artifact]
        return list(self.candidate.artifact_refs)

    async def read_text(self, name: str) -> tuple[str | None, str]:
        """(text, problem). ``problem`` says why there is no text."""
        ref = self.candidate.artifact_refs.get(name)
        if not ref:
            return None, f"no artifact named {name!r} in the result"
        try:
            content = await self.artifacts.read(ref, self.actor)
        except NotFound:
            return None, f"artifact {name!r} ({ref}) cannot be read"
        except HarnessError as exc:
            return None, f"artifact {name!r} ({ref}) cannot be read: {exc.message}"
        if content.ref.size_bytes > MAX_CHECK_BYTES:
            return None, f"artifact {name!r} is {content.ref.size_bytes} bytes, over the {MAX_CHECK_BYTES} byte check limit"
        if not content.ref.media_type.startswith(TEXT_TYPES):
            return None, f"artifact {name!r} is {content.ref.media_type}, not text"
        try:
            return content.content.decode("utf-8"), ""
        except UnicodeDecodeError:
            return None, f"artifact {name!r} is not valid UTF-8 text"


class Checker(Protocol):
    async def __call__(self, spec: CheckSpec, ctx: CheckContext) -> CheckResult: ...


def _result(spec_id: str, status: VerificationStatus, detail: str = "", evidence: list[str] | None = None) -> CheckResult:
    return CheckResult(id=spec_id, status=status, detail=detail, evidence_refs=evidence or [])


# -- checkers -------------------------------------------------------------------


async def artifact_readable(spec: CheckSpec, ctx: CheckContext) -> CheckResult:
    """Each target artifact exists in this scope, is text, and is not empty."""
    names = ctx.target_names(spec)
    if not names:
        return _result(spec.id, FAILED, "the result names no artifacts")
    problems, evidence = [], []
    for name in names:
        text, problem = await ctx.read_text(name)
        if text is None:
            problems.append(problem)
        elif not text.strip():
            problems.append(f"artifact {name!r} is empty")
        else:
            evidence.append(ctx.candidate.artifact_refs[name])
    if problems:
        return _result(spec.id, FAILED, "; ".join(problems), evidence)
    return _result(spec.id, PASSED, f"readable: {', '.join(names)}", evidence)


_HEADING = re.compile(r"^\s{0,3}(#{1,6})\s+(.+?)\s*#*\s*$")
_NUMBERING = re.compile(r"^(?:\d+(?:\.\d+)*[.、)]?|[一二三四五六七八九十]+[、.．])\s*")


def _norm(title: str) -> str:
    title = _NUMBERING.sub("", title.strip())
    title = re.sub(r"[*_`]", "", title)
    return re.sub(r"\s+", "", title).casefold()


def markdown_headings(text: str) -> list[str]:
    """ATX headings outside fenced code blocks."""
    out, fenced = [], False
    for line in text.splitlines():
        if line.lstrip().startswith(("```", "~~~")):
            fenced = not fenced
            continue
        if fenced:
            continue
        m = _HEADING.match(line)
        if m:
            out.append(m.group(2))
    return out


async def required_sections(spec: CheckSpec, ctx: CheckContext) -> CheckResult:
    """Every section named in ``sections`` is a Markdown heading of the target.

    Matching ignores leading numbering ("1.", "一、"), Markdown emphasis,
    whitespace and case, so "## 1. 目标" satisfies "目标". A heading must be
    the section name, not merely contain it.
    """
    params = spec.model_dump(exclude={"id"})
    sections = params.get("sections")
    if not isinstance(sections, list) or not sections or not all(isinstance(s, str) and s.strip() for s in sections):
        return _result(spec.id, INCONCLUSIVE, "check has no 'sections' list to look for")
    names = ctx.target_names(spec)
    if not names:
        return _result(spec.id, FAILED, "the result names no artifacts")
    missing_by_doc, evidence = [], []
    for name in names:
        text, problem = await ctx.read_text(name)
        if text is None:
            return _result(spec.id, FAILED, problem)
        have = {_norm(h) for h in markdown_headings(text)}
        missing = [s for s in sections if _norm(s) not in have]
        if missing:
            missing_by_doc.append(f"{name!r} is missing: {', '.join(missing)}")
        evidence.append(ctx.candidate.artifact_refs[name])
    if missing_by_doc:
        return _result(spec.id, FAILED, "; ".join(missing_by_doc), evidence)
    return _result(spec.id, PASSED, f"all {len(sections)} sections present", evidence)


DEFAULT_CHECKERS: dict[str, Checker] = {
    "artifact_readable": artifact_readable,
    "required_sections": required_sections,
    "query_evidence": query_evidence,
    "chart_provenance": chart_provenance,
    "report_numbers": report_numbers,
}


# -- built-in checks that always apply -----------------------------------------------


async def _required_artifacts(task: Task, candidate: CandidateResult, artifacts: ArtifactStore) -> CheckResult | None:
    wanted = task.acceptance.required_artifacts
    if not wanted:
        return None
    missing = [n for n in wanted if n not in candidate.artifact_refs]
    if missing:
        return _result("required_artifacts", FAILED, f"missing artifacts: {', '.join(missing)}")
    actor = Actor(actor_id=task.actor_id, scope_id=task.scope_id)
    for name in wanted:
        ref = candidate.artifact_refs[name]
        try:
            await artifacts.read(ref, actor, length=0)
        except HarnessError as exc:
            return _result("required_artifacts", FAILED, f"artifact {name!r} ({ref}) cannot be read: {exc.message}")
    return _result("required_artifacts", PASSED, f"present: {', '.join(wanted)}",
                   [candidate.artifact_refs[n] for n in wanted])


def _result_schema(pack: CapabilityPack, candidate: CandidateResult) -> CheckResult | None:
    """The result must match the pack's schema. Like any checker, a check
    that cannot run (jsonschema missing, a broken schema) is inconclusive,
    never an exception out of verify() (review of #17)."""
    if not pack.result_schema:
        return None
    try:
        import jsonschema
    except ImportError:
        return _result("result_schema", INCONCLUSIVE, "jsonschema is not installed")
    try:
        jsonschema.validate(candidate.model_dump(mode="json"), pack.result_schema)
    except jsonschema.ValidationError as exc:
        where = "/".join(str(p) for p in exc.absolute_path)
        return _result("result_schema", FAILED, f"result does not match the pack schema{' at ' + where if where else ''}: {exc.message}")
    except Exception as exc:  # noqa: BLE001 - e.g. SchemaError, a bad $ref
        return _result("result_schema", INCONCLUSIVE, f"schema check raised {type(exc).__name__}: {exc}")
    return _result("result_schema", PASSED, f"matches {pack.ref} result schema")


async def _evidence(task: Task, candidate: CandidateResult, repos: Repositories, task_actions: Sequence[Action]) -> CheckResult | None:
    """Every evidence reference the result cites must be real and reachable.

    Spec 5.2: CandidateResult carries "事实依据引用". A reference counts only if
    it is an artifact this task's scope can read, or an action of this task
    that succeeded. Checking that the cited source actually supports each
    number (review comment 7, replaying read-only actions) needs the data
    connectors and comes after P0; this check stops made-up references.
    """
    refs = list(candidate.evidence_refs) + list(candidate.required_action_receipts)
    if not refs:
        return None
    actions = {a.id: a for a in task_actions}
    receipts = {a.receipt_ref: a for a in actions.values() if a.receipt_ref}
    bad = []
    for ref in refs:
        action = actions.get(ref) or receipts.get(ref)
        if action is not None:
            if str(action.status) != "succeeded":
                bad.append(f"{ref} (action {action.status})")
            continue
        try:
            await repos.artifacts.get(task.scope_id, ref)
        except NotFound:
            bad.append(f"{ref} (not found)")
    if bad:
        return _result("evidence_refs", FAILED, "unknown or unusable evidence: " + ", ".join(bad))
    return _result("evidence_refs", PASSED, f"{len(refs)} reference(s) found", refs)


def _required_actions(task: Task, candidate: CandidateResult) -> CheckResult | None:
    """P0 packs have no outside actions; a task asking for any cannot be
    confirmed until receipts can be checked (spec 6.3: 发送或修改远端对象检查实际回执)."""
    if not task.acceptance.required_actions:
        return None
    return _result(
        "required_actions",
        INCONCLUSIVE,
        "receipts for outside actions cannot be checked yet: " + ", ".join(task.acceptance.required_actions),
    )


def _overall(checks: list[CheckResult]) -> VerificationStatus:
    statuses = {c.status for c in checks}
    if FAILED in statuses:
        return FAILED
    if INCONCLUSIVE in statuses or not checks:
        return INCONCLUSIVE
    return PASSED


class CapabilityVerifier:
    """``interfaces.Verifier`` driven by capability packs."""

    def __init__(
        self,
        repos: Repositories,
        artifacts: ArtifactStore,
        capabilities: CapabilityRegistry,
        *,
        checkers: Mapping[str, Checker] | None = None,
        clock: Callable[[], datetime] = utcnow,
        features: Mapping[str, FeatureFlags] | None = None,
    ) -> None:
        self._repos = repos
        self._artifacts = artifacts
        self._capabilities = capabilities
        self._checkers = dict(DEFAULT_CHECKERS if checkers is None else checkers)
        self._clock = clock
        self._features = features or {}

    async def analysis_draft_issue(self, task: Task, ref: str) -> str | None:
        # Historical analyses require the time intent and memory refs of a real submission.
        effective = analysis_pack(task.capability_ref, task.agent_role, self._features.get(task.scope_id, FeatureFlags()))
        if effective != ANALYSIS_V4:
            return None
        actions = await self._repos.actions.list_for_task(task.id)
        evidence = AnalysisEvidence(task, self._artifacts, self._repos.artifacts, actions)
        return await draft_number_issue(evidence, ref)

    async def verify(self, result: CandidateResult, task: Task) -> VerificationResult:
        verdict = await self.verify_with_repair(result, task, None)
        assert verdict is not None
        return verdict

    async def verify_with_repair(
        self, result: CandidateResult, task: Task,
        repair: Callable[[list[CheckResult]], Awaitable[bool]] | None,
        *, cited_only: bool = False,
    ) -> VerificationResult | None:
        """Run the checks once. Only a scheduled correction defers recording the verdict."""
        checks: list[CheckResult] = []
        unverified: list[str] = []
        effective, acceptance = analysis_contract(
            task, task.agent_role, self._features.get(task.scope_id, FeatureFlags())
        )
        try:
            pack = self._capabilities.resolve(effective)
        except (NotFound, ValueError) as exc:
            pack = None
            unverified.append(f"capability {task.capability_ref}: {exc}")

        submitted = set(result.evidence_refs) if _query_trace.get() is not None else set()
        needs_number_receipts = pack is not None and "report_numbers" in pack.verifiers
        task_actions = (
            await self._repos.actions.list_for_task(task.id)
            if result.evidence_refs or result.required_action_receipts or needs_number_receipts else []
        )
        ctx = None
        prepared: dict[int, CheckResult] = {}
        if pack is not None:
            ctx = CheckContext(
                task=task,
                candidate=result,
                cited_only=cited_only,
                pack=pack,
                actor=Actor(actor_id=task.actor_id, scope_id=task.scope_id),
                artifacts=self._artifacts,
                actions=task_actions,
                artifact_records=self._repos.artifacts,
            )
            if _query_trace.get() is not None:
                ctx.query_checks = []
            specs = list(acceptance.checks)
            scheduled = {spec.id for spec in specs}
            specs.extend(CheckSpec(id=name) for name in pack.required_checks if name not in scheduled)
            current = (effective in VERSIONED_ANALYSIS and result.time_intent in (None, "recompute")
                       and not result.memory_refs)
            # A rule can guide a fresh computation. Only derive its query receipts
            # when the task also verifies memory reads, access and source versions.
            recompute_with_memory = (
                effective == ANALYSIS_V5 and result.time_intent == "recompute"
                and "analysis_time_evidence" in {s.id for s in specs}
            )
            derive = (current or recompute_with_memory) and result.evidence_refs == ["@outputs"]
            # New Main requests may resolve to the current-only pack. Preserve the
            # explicit v4 protocol and never replace a supplied (possibly invalid) ID.
            ctx.complete_report = (current and task.capability_ref == ANALYSIS_V5 and task.agent_role == AgentRole.MAIN
                                   and bool(result.evidence_refs) and "@outputs" not in result.evidence_refs)
            if derive or ctx.complete_report:
                if ("chart" not in result.artifact_refs and
                        {"chart_provenance", "report_numbers"} <= {s.id for s in specs}):
                    text, _ = await ctx.read_text("analysis")
                    if text and (figure := single_answer_figure(text)):
                        # A single embedded selection is unambiguous. It must still
                        # pass the same task, source and renderer checks as an explicit ID.
                        result = result.model_copy(update={"artifact_refs": {**result.artifact_refs, "chart": figure}})
                        ctx.candidate = result
                if derive:
                    ctx.candidate = result.model_copy(update={"evidence_refs": []})
                    ctx.output_evidence = []
                for name in ("chart_provenance", "report_numbers"):
                    for i, spec in enumerate(specs):
                        if spec.id == name:
                            prepared[i] = await self._run(spec, ctx, pack, unverified)
                if ctx.output_evidence is not None:
                    refs = ctx.output_evidence
                    if ctx.complete_report:
                        refs = [*result.evidence_refs, *refs]
                    result = result.model_copy(update={"evidence_refs": refs})
                    ctx.candidate = result

        for built_in in (
            await _required_artifacts(task, result, self._artifacts),
            _result_schema(pack, result) if pack else None,
            await _evidence(task, result, self._repos, task_actions),
            _required_actions(task, result),
        ):
            if built_in is not None:
                checks.append(built_in)

        if ctx is not None:
            for i, spec in enumerate(specs):
                check = prepared[i] if i in prepared else await self._run(spec, ctx, ctx.pack, unverified)
                checks.append(check)
            if ctx.delivery_queries:
                checks.append(delivery_evidence(ctx))
            if ctx.supporting_queries:
                checks.append(_result("supporting_queries", PASSED, "verified supporting queries for single CSV",
                                      sorted(ctx.supporting_queries)))
            if ctx.grain_review_refs:
                checks.append(_result(GRAIN_REVIEW_CHECK, PASSED, GRAIN_REVIEW_TEXT, sorted(ctx.grain_review_refs)))
            if ctx.grain_unchecked_refs:
                # Receipt for attaching the notice, not a successful grain check.
                checks.append(_result(GRAIN_NOTICE_CHECK, PASSED, GRAIN_NOTICE_TEXT, sorted(ctx.grain_unchecked_refs)))
            if ctx.grain_review_outputs is not None:
                checks.append(_result(GRAIN_OUTPUT_CHECK, PASSED, "identified rendered outputs requiring grain review",
                                      sorted(ctx.grain_review_outputs)))

        # The pack's result schema only checks the shape of the claim. A task
        # whose acceptance asks for nothing (no required artifacts, no checks,
        # no actions) has nothing that can confirm it is done, so it must not
        # pass on the schema alone.
        if not (acceptance.required_artifacts or acceptance.checks or acceptance.required_actions):
            unverified.append("the task has no acceptance conditions to check")
        if repair is not None:
            eligible = {"required_artifacts", "result_schema", "query_evidence"}
            if not any(c.status is FAILED and c.id in {"required_artifacts", "result_schema"} for c in checks):
                eligible.update(("required_sections", "report_numbers", "delivery_evidence"))
            failures = [c for c in checks if c.status is FAILED and c.id in eligible]
            if failures and await repair(failures):
                if ctx is not None and (trace := _query_trace.get()) is not None:
                    trace.append(ctx.query_event("preflight", submitted))
                return None
        if ctx is not None and (trace := _query_trace.get()) is not None:
            trace.append(ctx.query_event("final", submitted))
        status = _overall(checks)
        if unverified and status is PASSED:
            status = INCONCLUSIVE
        verification = VerificationResult(
            task_id=task.id,
            result_ref=self._result_ref(result, pack),
            checker_version=f"{CHECKER_VERSION}+{pack.ref}" if pack else CHECKER_VERSION,
            status=status,
            checks=checks,
            unverified_items=unverified,
            created_at=self._clock(),
        )
        stored = await self._repos.verifications.add(verification)
        now = self._clock()
        await self._repos.events.append(
            Event(
                scope_id=task.scope_id,
                task_id=task.id,
                attempt_id=task.current_attempt_id,
                type=EventType.VERIFICATION_RECORDED,
                payload={
                    "verification_id": stored.id,
                    "status": str(stored.status),
                    "result_ref": stored.result_ref,
                    "checks": {c.id: str(c.status) for c in stored.checks},
                    "unverified": list(stored.unverified_items),
                },
                occurred_at=now,
                received_at=now,
            )
        )
        return stored

    async def _run(self, spec: CheckSpec, ctx: CheckContext, pack: CapabilityPack, unverified: list[str]) -> CheckResult:
        if spec.id not in pack.verifiers:
            unverified.append(f"check {spec.id!r} is not offered by {pack.ref}")
            return _result(spec.id, INCONCLUSIVE, f"not offered by {pack.ref}")
        checker = self._checkers.get(spec.id)
        if checker is None:
            unverified.append(f"no checker implements {spec.id!r}")
            return _result(spec.id, INCONCLUSIVE, "no checker implements this check")
        try:
            return await checker(spec, ctx)
        except Exception as exc:  # noqa: BLE001 - a broken checker must not pass a result
            return _result(spec.id, INCONCLUSIVE, f"checker raised {type(exc).__name__}: {exc}")

    @staticmethod
    def _result_ref(candidate: CandidateResult, pack: CapabilityPack | None) -> str:
        """The deliverable: the pack's named artifact, else the first one."""
        if pack and pack.result_artifact and pack.result_artifact in candidate.artifact_refs:
            return candidate.artifact_refs[pack.result_artifact]
        return next(iter(candidate.artifact_refs.values()), "none")


__all__: list[Any] = ["CapabilityVerifier", "CheckContext", "Checker", "DEFAULT_CHECKERS", "markdown_headings"]
