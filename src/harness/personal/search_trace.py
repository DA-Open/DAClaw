"""Public progress for a checked conversation turn, reconstructed from its actual actions."""
import json

from ..contracts import ActionStatus, NotFound, TaskStatus
from ..dialogue_presentation import redact_text
from ..dialogue_web import PUBLIC_PAGE_TOOL, PUBLIC_WEB_TOOL
from ..results.checkers import successful_tool_results
from .web_page import normalize_public_url


async def _steps(repos, task):
    return sorted((a for a in await repos.actions.list_for_task(task.id)
                   if a.task_id == task.id and a.read_only and a.tool in (PUBLIC_WEB_TOOL, PUBLIC_PAGE_TOOL)
                   and a.status != ActionStatus.PLANNED), key=lambda a: (a.created_at, a.logical_key))


def _requests(row):
    view = row["projection"]
    return json.loads(view).get("web_requests", {}) if view.startswith("{") else {}


async def search_revision(repos, task, row):
    actions = await _steps(repos, task)
    sent = _requests(row)
    return {"search": [(a.id, a.status.value) for a in actions],
            "web_requests": {a.id: sent[a.id] for a in actions if a.id in sent and a.status == ActionStatus.RUNNING}}


def _url(value):
    try:
        return normalize_public_url(value) if isinstance(value, str) else None
    except ValueError:
        return None


async def search_trace(dialogue, actor, row, task):
    """Never expose model drafts, arbitrary tool arguments, page bodies or internal references."""
    if task.actor_id != actor.actor_id or task.scope_id != actor.scope_id or task.id != row["task_id"]:
        return None
    actions = await _steps(dialogue.repos, task)
    if not actions:
        return None
    queries, sources = {}, {}
    phase = "summarizing"
    artifacts = dialogue.delivery.artifacts
    for action in actions[-16:]:
        running = action.status == ActionStatus.RUNNING and not task.status.terminal
        try:
            results = await successful_tool_results([action], artifacts, actor, task.id, action.tool)
            data = (results[0][1].data or {}) if results else {}
            if action.tool == PUBLIC_WEB_TOOL:
                terms = data.get("executed_queries", ())
                if running:
                    phase = "searching"
                    terms = _requests(row).get(action.id, ())
                for term in terms:
                    if isinstance(term, str):
                        queries[redact_text(term)[:180]] = None
                for hit in data.get("results", ()):
                    url = _url(hit.get("url"))
                    if url:
                        status = "snapshot" if hit.get("date_kind") in {"trading_day", "forecast_day"} else "found"
                        sources.setdefault(url, {"title": redact_text(hit.get("title") or "")[:150],
                                                 "url": url, "status": status})
            else:
                if running:
                    phase = "reading"
                url = _url(data.get("url"))
                if url and results:
                    sources[url] = {"title": redact_text(data.get("title") or sources.get(url, {}).get("title", ""))[:150],
                                    "url": url, "status": "read"}
                elif action.args_ref:
                    # Unsuccessful calls can refer to a rejected URL. Only mark an existing search hit.
                    args = json.loads((await artifacts.read(action.args_ref, actor)).content)
                    url = _url(args.get("url"))
                    if url in sources and sources[url]["status"] not in {"read", "snapshot"}:
                        sources[url]["status"] = "reading" if running else "failed"
        except (NotFound, ValueError):
            continue  # Expired artifacts do not make a verified answer unreadable.
    if task.status.terminal:
        phase = "complete" if task.status == TaskStatus.SUCCEEDED else "failed"
    return {"phase": phase, "queries": list(queries)[:8], "sources": list(sources.values())[:24]}
