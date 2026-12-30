"""Views of evidence from the exact versions read by a dialogue analysis."""

from pathlib import Path

from . import dialogue_attachments as uploads
from .contracts import NotFound
from .delivery.service import verified_result
from .dialogue_presentation import projected_sample, projected_sql, redact_text
from .results.checkers.analysis_evidence import ARCHIVE_QUERY_ERRORS, AnalysisEvidence


async def _source_name(dialogue, path):
    name = Path(path).name
    parts = uploads.private_parts(dialogue.transform.versions, path)
    if parts and name.startswith("source."):
        upload = await dialogue.store.lookup("attachments", parts[2])
        if upload:
            return redact_text(upload["name"])
    return redact_text(name)


async def _pipeline(dialogue, actor, event):
    if not event.task_id or not event.payload.get("lineage"):
        return None
    upstream = await dialogue.tasks.get(actor.scope_id, event.task_id)
    await dialogue.check_task(actor, upstream)
    if not await verified_result(dialogue.repos, upstream, upstream.result_ref):
        return None
    manifest = await dialogue.transform._json(actor.scope_id, actor.actor_id, upstream.result_ref)
    if (manifest["lineage"] != event.payload["lineage"]
            or manifest["output"]["sha256"] != event.payload["sha256"]):
        return None
    return manifest


async def _queries(dialogue, task, verification):
    refs = dict.fromkeys(ref for check in verification.checks
                         if check.id == "analysis_time_evidence" and check.status == "passed"
                         for ref in check.evidence_refs)
    if not refs:
        return []
    reader = AnalysisEvidence(task, dialogue.delivery.artifacts, dialogue.repos.artifacts,
                              await dialogue.repos.actions.list_for_task(task.id))
    queries = []
    for ref in list(refs)[:4]:
        try:
            table = await reader.table(ref)
        except ARCHIVE_QUERY_ERRORS:
            continue
        sample = projected_sample({"columns": table.columns[:8], "column_count": len(table.columns),
                                   "rows": [row[:8] for row in table.rows[:3]], "row_count": table.record.row_count,
                                   "row_count_capped": table.record.row_count_capped})
        sql = projected_sql(table.record.sql)
        queries.append(sample | {"sql": sql[:4000], "sql_truncated": len(sql) > 4000})
    return queries


async def analysis_evidence(dialogue, actor, task, body, verification, *, details):
    """A historical snapshot. This read never enqueues a preview or opens the latest table."""
    sources, seen_versions = [], set()
    output = None
    nodes = []
    for pin in body["selected"]:
        event = await dialogue.repos.subscriptions.event(actor.scope_id, pin["event"])
        manifest = await _pipeline(dialogue, actor, event)
        name = await _source_name(dialogue, event.subject_ref)
        sources.append({"name": name, "revision": event.seq, "derived": bool(event.payload.get("lineage"))})
        seen_versions.add((event.subject_ref, event.seq))
        if not manifest:
            continue
        stats = {node["name"]: node for node in manifest["output"]["models"]}
        if recipe := manifest.get("recipe"):
            result, = stats.values()
            if len(body["selected"]) == 1 and result.get("sample"):
                output = projected_sample(result["sample"] | {"revision": event.seq, "row_count": result["row_count"]})
            if details:
                nodes.append({"id": f"{event.seq}:model:column_counts", "name": "列频数", "kind": "fct",
                              "row_count": result["row_count"], "upstream": [], "recipe": recipe})
            continue
        pipeline = manifest["pipeline"]
        if len(body["selected"]) == 1:
            result = stats[pipeline["output_model"]]
            if result.get("sample"):
                output = projected_sample(result["sample"] | {"revision": event.seq, "row_count": result["row_count"]})
        if not details:
            continue
        for alias, path in pipeline["sources"].items():
            version = manifest["lineage"]["input_versions"][path]
            name = await _source_name(dialogue, path)
            selection = pipeline.get("worksheets", {}).get(alias) or pipeline.get("database_tables", {}).get(alias)
            if selection:
                name = f"{name} / {redact_text(selection)}"
            identity = (path, version["revision"], selection) if selection else (path, version["revision"])
            if identity not in seen_versions:
                sample = manifest["output"].get("source_samples", {}).get(alias)
                sources.append({"name": name, "revision": version["revision"],
                                "sample": projected_sample(sample) if sample else None})
                seen_versions.add(identity)
            nodes.append({"id": f"{event.seq}:source:{alias}", "name": name, "upstream": []})
        for model in pipeline["models"]:
            node = stats[model["name"]]
            upstream = [f"{event.seq}:{ref}" for ref in node.get("upstream") or ()]
            sql = projected_sql(model["sql"])
            nodes.append({"id": f"{event.seq}:model:{model['name']}", "name": redact_text(model["name"]), "upstream": upstream,
                          "row_count": node["row_count"], "sql": sql[:4000], "sql_truncated": len(sql) > 4000})
    queries = await _queries(dialogue, task, verification) if details else []
    return {"sources": sources, "output": output, "nodes": nodes, "queries": queries}
