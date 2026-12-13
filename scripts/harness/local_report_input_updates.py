"""Compare locally published source records after a same-device project check."""
import asyncio
import logging
import sqlite3
from urllib.parse import quote

from fastapi import Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from harness.contracts import InvalidRequest, InvalidTransition, NotFound
from harness.device_workspace import WorkspaceReadError, _Budget, _tree
from harness.order_refunds_recipe import MAX_INPUT_BYTES
from scripts.harness.local_folder_tree import _relative

log = logging.getLogger(__name__)
_NO_STORE = {"Cache-Control": "no-store"}
_SCHEMA = """
CREATE TABLE IF NOT EXISTS local_report_sources (
    owner TEXT NOT NULL, project TEXT NOT NULL, binding TEXT NOT NULL, binding_generation INTEGER NOT NULL,
    device TEXT NOT NULL, device_generation INTEGER NOT NULL, source TEXT NOT NULL, revision INTEGER NOT NULL,
    path TEXT NOT NULL, version TEXT NOT NULL,
    PRIMARY KEY (owner, project, binding, binding_generation, device, device_generation, source)
)
"""


class ReportReference(BaseModel):
    model_config = ConfigDict(extra="forbid")

    conversation_id: str = Field(pattern=r"^conv_[a-f0-9]{32}$")
    reply_id: str = Field(pattern=r"^msg_[a-f0-9]{32}:assistant$")


def _scope(session, grant):
    return (session.owner, grant.project_id, grant.binding_id, grant.binding_generation,
            grant.device_id, grant.device_generation)


def record_local_source(session, grant, path, local_version, source_id, published_revision):
    """Called only after the foreground publisher returns an accepted version."""
    try:
        with session.host_state._connect() as db, db:
            db.execute(_SCHEMA)
            db.execute(
                """INSERT INTO local_report_sources VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT DO UPDATE SET revision=excluded.revision, path=excluded.path, version=excluded.version
                   WHERE excluded.revision >= local_report_sources.revision""",
                (*_scope(session, grant), source_id, published_revision, path, local_version),
            )
    except (OSError, sqlite3.Error, InvalidTransition):
        # The cloud publication succeeded; a later check can still report unchecked.
        log.warning("Could not remember the local origin of a published report input")


def _records(session, grant, sources):
    try:
        with session.host_state._connect(read_only=True) as db:
            if not db.execute(
                "SELECT 1 FROM sqlite_master WHERE name='local_report_sources' AND type='table'"
            ).fetchone():
                return {}
            records = {}
            for source in sources:
                row = db.execute(
                    """SELECT path, version FROM local_report_sources
                       WHERE owner=? AND project=? AND binding=? AND binding_generation=? AND device=?
                         AND device_generation=? AND source=? AND revision=?""",
                    (*_scope(session, grant), source["source_id"], source["revision"]),
                ).fetchone()
                if row:
                    records[source["source_id"]] = row
            return records
    except (OSError, sqlite3.Error, InvalidTransition):
        return {}


def compare_local_sources(session, grant, local, sources):
    records = _records(session, grant, sources)
    states = {source["source_id"]: "unchecked" for source in sources}
    if not records:
        return states
    try:
        with _tree(local.path) as tree:
            if tree.identity != local.identity:
                raise WorkspaceReadError("root changed")
            budget = _Budget(4 * MAX_INPUT_BYTES)
            for source, (path, old_version) in records.items():
                try:
                    result = tree.read(
                        tuple(_relative(path).split("/")), budget, max_bytes=MAX_INPUT_BYTES, with_version=True,
                    )
                    states[source] = (
                        "unavailable" if result is None else "same" if result[1] == old_version else "changed"
                    )
                except (InvalidRequest, OSError, WorkspaceReadError):
                    states[source] = "unavailable"
            tree.verify_root()
    except (OSError, WorkspaceReadError):
        return states | dict.fromkeys(records, "unavailable")
    return states


def install_report_input_check(app, *, tree, session, authority, available):
    @app.post("/projects/{project_id}/local-folder/report-inputs")
    async def compare(project_id: str, payload: ReportReference, request: Request):
        if not available(request):
            raise NotFound("此入口仅限受信的本机网页。")
        conversation = quote(payload.conversation_id, safe="")
        reply = quote(payload.reply_id, safe="")
        cloud = await authority.user_api("GET", f"/conversations/{conversation}/messages/{reply}/report-updates")
        if cloud["project_id"] != project_id:
            raise NotFound("原报告不属于当前项目。")
        sources = cloud["sources"]
        if not sources:
            return JSONResponse({"items": []}, headers=_NO_STORE)
        grant, epoch, local = await tree._start(project_id)
        states = await asyncio.to_thread(compare_local_sources, session, grant, local, sources)
        await tree._finish(project_id, grant, epoch, local)
        return JSONResponse({"items": [{"source_id": source, "state": state} for source, state in states.items()]},
                            headers=_NO_STORE)
