"""Per-turn selection of the skills built into the dialogue service."""
from typing import Literal

from .contracts import AgentRole, InvalidRequest

Skill = Literal["table_analysis", "data_transform", "charts", "image_read", "web_search"]

# Base execution tools are determined by the chosen mode and the deployment policy.
# The chart renderer is optional even when analysis is requested.
ANALYSIS_TOOLS = ("data.connect", "data.query", "artifacts.write")
MODE_SKILLS = {"analysis": "table_analysis", "transform": "data_transform"}
SKILLS = {
    "table_analysis": ("表格分析", "analysis", ANALYSIS_TOOLS),
    "data_transform": ("数据整理", "transform", ("de.run_pipeline",)),
    "charts": ("图表展示", "analysis", (*ANALYSIS_TOOLS, "charts.render")),
    "image_read": ("图片解读", "text", ()),
    "web_search": ("网页搜索", "text", ("public.search_web",)),
}


def skill_selection(skills, mode):
    if skills is None:
        return None
    if len(set(skills)) != len(skills):
        raise InvalidRequest("skill IDs must be unique")
    for skill in skills:
        if skill not in SKILLS or SKILLS[skill][1] != mode:
            raise InvalidRequest(f"skill {skill!r} is incompatible with mode {mode!r}")
    return sorted(skills)


def turn_allows_tool(body, name):
    if body.get("analysis_output") == "markdown" and name in {"charts.render", "reports.render"}:
        return False
    selection = body.get("skills")
    return selection is None or name != "charts.render" or "charts" in selection


def catalog(policy, actor, modes, *, vision_available):
    rows = []
    for key, (label, mode, required_tools) in SKILLS.items():
        enabled = vision_available if not required_tools else all(policy.check_tool(
            tool, scope_id=actor.scope_id, role=AgentRole.MAIN, tool_policy_ref="main_tools@1",
            capability_ref=modes[mode],
        ).allowed for tool in required_tools)
        rows.append({"id": key, "label": label, "mode": mode, "enabled": enabled})
    return rows
