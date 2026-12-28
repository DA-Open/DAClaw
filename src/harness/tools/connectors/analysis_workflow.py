"""DAClaw's deterministic workflow, scoped to the current analysis request."""

import re

from ...analysis_request import DRIVER_QUESTION, OUTCOME_QUESTION, analysis_request, event_window_request
from ...storage.repositories import TaskRepository
from ...contracts import AuthorizedCall, ErrorCode, ToolResult, ToolSpec, ToolStatus, canonical_json
from .files import _Base, _failed


class AnalysisWorkflowConnector(_Base):
    spec = ToolSpec(
        name="data.workflow_plan",
        description="Plan complex goals, comparisons, checks and outputs first. Batch independent data.query "
                    "calls. Wait for receipts before dependent steps. Plans are not evidence.",
        input_schema={
            "type": "object",
            "properties": {
                "goal": {"type": "string", "minLength": 1, "maxLength": 3000},
                "objectives": {
                    "type": "array", "minItems": 2, "maxItems": 12, "uniqueItems": True,
                    "items": {"type": "string", "minLength": 1, "maxLength": 160},
                    "description": "Requested overall and subgroup outcomes in order. Separate driver tests. "
                                   "Omit setup, charts and delivery.",
                },
                "tables": {"type": "array", "maxItems": 8, "uniqueItems": True,
                           "items": {"type": "string", "minLength": 1, "maxLength": 128}},
            },
            "required": ["goal"],
            "additionalProperties": False,
        },
        read_only=True, side_effects=False, idempotent=True,
    )

    def __init__(self, tasks: TaskRepository | None = None) -> None:
        self._tasks = tasks

    async def execute(self, call: AuthorizedCall) -> ToolResult:
        from agent.data_agent.workflow import draft_workflow

        # Never resolve the legacy process-global catalog or knowledge store.
        plan = draft_workflow(call.args["goal"], tables=call.args.get("tables", ()))
        if not plan["validation"]["ok"]:
            return _failed(ErrorCode.INVALID_REQUEST, "Use distinct table aliases for the workflow.")
        # Keep the dependencies, not legacy tool grants (e.g. story/Excel/dbt).
        nodes = {node["id"]: node for node in plan["nodes"]}
        if any(node["kind"] == "dbt" for node in nodes.values()):
            return _failed(ErrorCode.INVALID_REQUEST, "Describe the read-only analysis goal without a dbt build.")
        layers = []
        for layer in plan["execution_layers"]:
            steps = [{"step": nodes[key]["kind"], "purpose": nodes[key]["description"]} for key in layer
                     if nodes[key]["kind"] in {"source_read", "profile", "query", "visualize", "report"}]
            if steps:
                layers.append(steps)
        data = {"planned_layers": layers, "tables": plan["selected_tables"]}
        if objectives := call.args.get("objectives"):
            data["objective_count"] = len(objectives)
            data["coverage_check"] = (
                "Answer in order. Justify the comparison baseline, match entities across windows and show "
                "group sizes and gaps. Give implications and limits. Use short tables for lists and label "
                "plot axes and units. Avoid repetition and diagnostic dumps."
            )
        # A short plan may omit a user objective. Never echo the original task or
        # treat its delivery instructions or typed reference lists as analysis goals.
        task = await self._tasks.get(call.scope_id, call.task_id) if self._tasks else None
        intent = " ".join(analysis_request(goal, for_hints=True)[1]
                          for goal in [task.goal if task else "", call.args["goal"], *(objectives or [])])
        if re.search(r"\b(rank(?:ing|ed)?|top|bottom|highest|lowest)\b|排名|排行|最高|最低", intent, re.I):
            data["ranking_check"] = (
                "Rank at full precision. Give the requested list with identifiers and ties. If an additive "
                "measure is ambiguous, show the full total ranking AND the per-unit ranking with support. "
                "Check reversals. Keep any filtered shortlist secondary."
            )
        if re.search(r"\b(distributions?|variability|differences?|vary|varies|across|compare|outliers?)\b"
                     r"|分布|差异|异常值|组间", intent, re.I):
            data["distribution_check"] = (
                "For spread and tails consider data.query science={method:distribution,features:[y],group:category}. "
                "Use common bins including gaps. For inference on independent groups consider method:group_test,"
                "features:[category],target:y,diagnostics:true. Separate raw differences from adjusted pair "
                "tests. Check outlier sensitivity."
            )
        if OUTCOME_QUESTION.search(intent):
            data["outcome_check"] = (
                "Check status labels against observed behavior for the same key and window. Verify order and "
                "coverage. Keep unknowns separate. With one row per comparable key, COUNT(*) AS compared_n "
                "and filtered counts AS label_only, event_only for opposite disagreements. Show both rates "
                "and whether the decision changes. If history is missing, test relevant aggregate patterns "
                "at their own grain. Do not reconstruct individual paths from totals."
            )
        if event_window_request(intent):
            data["event_check"] = (
                "Verify unit, stable key, event time and direction. If justified, quantify dated proxies "
                "separately and label them. Keep incompatible sources apart. Count mixed and repeated events. "
                "Match equal windows by direction, excluding the event day. Use method:paired_window on "
                "observed daily totals or SQL. Optional COUNT aliases for review: AS candidates, paired_n, "
                "incomplete. Missing days are unknown unless coverage proves zero. Explain exclusions."
            )
        if DRIVER_QUESTION.search(intent):
            if re.search(r"\b(?:daily|(?:day|week|month|quarter|year)(?:s|ly)?|rolling|before|after)\b"
                         r"|[每按逐](?:日|天|周|月|季|年)|季度|滚动|前后|\d+\s*[天周月年]", intent, re.I):
                data["window_check"] = (
                    "Align eligibility, exposure and outcome windows. Count distinct entities and exclusions. "
                    "Label bounds and proxies. Check raw vs adjusted gaps, overlap and alternate eligibility. "
                    "For binary exposure use method:stratified per eligible key, group:baseline band, "
                    "target:outcome, features:[flags]. Keep unknowns NULL. Optional SQL COUNT aliases for review: "
                    "AS eligible, overlap_n, eligible_conflicts (use after last activity). "
                    "For pilots quantify reach and assumed effect."
                )
            data["effect_check"] = (
                "Use the requested population and unit, not just winners. Map each proposed driver to a raw "
                "comparison before fitting. Include weak and correlated drivers. For numeric pairs use "
                "data.query science={method:correlations,features:[y,x1,x2]} including the outcome. "
                "Use method:associations,target:y for slopes and uncertainty. For categories compare each "
                "level with its support. For text or lists test recurring features per entity vs baseline. "
                "Distinguish frequency from performance. If adjustment helps use method:ols,diagnostics:true "
                "on independent columns with a reference group. Check collinearity and influence. Use within "
                "or cluster for dependent rows. Report direction, magnitude and limits alongside each raw "
                "finding. Explain reversals. Separate actionable signals from consequences and avoid causal claims."
            )
        return ToolResult(status=ToolStatus.SUCCEEDED, data=data, summary=canonical_json(data))
