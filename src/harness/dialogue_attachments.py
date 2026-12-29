"""Private, immutable conversation and project uploads on the API-owned version volume."""
from asyncio import to_thread
import base64
from contextlib import contextmanager
from contextvars import ContextVar
from hashlib import sha256
import os
from pathlib import Path
from tempfile import NamedTemporaryFile

from .contracts import AgentRole, IdempotencyConflict, InvalidRequest, NotFound
from .personal.dataset_versions import _finish_file

TABLES = {".csv", ".tsv", ".xlsx", ".parquet", ".duckdb", ".ddb", ".sqlite", ".sqlite3", ".pgdump"}
MEDIA = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".webp": "image/webp"}
NAMESPACE = "private-uploads"
IMAGE_LIMIT = 4 * 1024 * 1024
TABLE_LIMIT = 16 * 1024 * 1024
_snapshot = ContextVar("project_snapshot", default=None)


@contextmanager
def project_snapshot(project_id: str, filename: str, size: int, digest: str):
    """Authorize one exact server-prepared database within an in-process request scope."""
    if not filename.endswith(".duckdb") or not 0 < size <= 500 * 1024**2:
        raise InvalidRequest("invalid read-only project snapshot")
    token = _snapshot.set((project_id, filename, size, digest))
    try:
        yield
    finally:
        _snapshot.reset(token)


def vision_model(model):
    return os.environ.get("DARAOS_HARNESS_VISION_ENABLED") == "1" and bool(getattr(model, "supports_images", False))


def _hash(value):
    return sha256(value.encode()).hexdigest()


def private_parts(versions, path):
    if versions is None:
        return ()
    return versions.private_parts(path)


def private_ref_parts(versions, ref):
    if not ref or ("/" not in ref and "\\" not in ref):
        return ()
    raw = ref[5:].removeprefix("//") if ref.startswith("file:") else ref
    try:
        return private_parts(versions, Path(raw).expanduser())
    except (OSError, ValueError, RuntimeError) as exc:
        raise InvalidRequest("invalid file path") from exc


def owner_matches(parts, actor):
    scope = _hash(actor.scope_id)
    return len(parts) >= 4 and parts[0] in (scope[:24], scope) and parts[1] == _hash(actor.actor_id)


async def check_private_refs(dialogue, actor, refs):
    """Check the original upload and its live conversation/project before using a raw ref."""
    versions = dialogue.transform.versions
    for ref in refs:
        parts = private_ref_parts(versions, ref)
        if not parts:
            continue
        if not owner_matches(parts, actor):
            raise NotFound("private source is unavailable")
        row = await dialogue.store.lookup("attachments", parts[2])
        if not row or not row["ready"]:
            raise NotFound("private source is unavailable")
        await _check_upload_binding(dialogue.store, actor, row)


async def _check_upload_binding(store, actor, row, *, rebinding_project=None):
    target = await store.get(row["target"], row["target_id"], actor)
    if row["target"] == "conversations":
        if target["cleared"] != row["cleared"]:
            raise NotFound("private source is unavailable")
    elif target["id"] != rebinding_project and not any(
        s["path"] == row["logical"] for s in await store.sources(actor, target["id"])
    ):
        raise NotFound("private source is unavailable")


async def foreground_table(versions, repos, actor, path, *, rebinding_project=None):
    """Authorize the opt-in of the immutable upload that owns this private path."""
    from .personal.analysis_types import VERSION_SOURCE

    parts = private_parts(versions, path)
    if not owner_matches(parts, actor):
        return False
    row = await repos.dialogue.lookup("attachments", parts[2])
    if (not row or not row["ready"] or row["media"] != "table"
            or (row["scope_id"], row["actor_id"]) != (actor.scope_id, actor.actor_id)):
        return False
    event = await repos.subscriptions.event(actor.scope_id, row["event"])
    if (event.source != VERSION_SOURCE or event.subject_ref != row["logical"]
            or event.payload.get("foreground_upload") is not True):
        return False
    await _check_upload_binding(repos.dialogue, actor, row, rebinding_project=rebinding_project)
    return True


def _validate_image(data, media):
    from io import BytesIO
    from PIL import Image, UnidentifiedImageError
    try:
        with Image.open(BytesIO(data), formats=["JPEG", "PNG", "WEBP"]) as img:
            if Image.MIME.get(img.format) != media or img.width * img.height > 12_000_000 or getattr(img, "n_frames", 1) != 1:
                raise InvalidRequest("image must be a single frame within 12 megapixels and match its filename")
            img.verify()
    except (OSError, UnidentifiedImageError, Image.DecompressionBombError, SyntaxError) as exc:
        raise InvalidRequest("invalid screenshot") from exc


def _write(path, content):
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=path.parent, delete=False) as file:
        stage = Path(file.name)
        try:
            file.write(content)
            _finish_file(file, path)
        finally:
            file.close()
            stage.unlink(missing_ok=True)


async def upload(dialogue, actor, target, target_id, filename, key, chunks, *, foreground=False):
    owner = await dialogue.store.get(target, target_id, actor)
    versions = dialogue.transform.versions
    if versions is None:
        raise InvalidRequest("file storage is unavailable")
    if not filename or len(filename) > 160 or any(ord(c) < 32 or c in '/\\:' for c in filename):
        raise InvalidRequest("a filename without directory components is required")
    suffix = Path(filename).suffix.lower()
    if suffix not in TABLES and suffix not in MEDIA:
        raise InvalidRequest("unsupported attachment format")
    if foreground and suffix not in TABLES:
        raise InvalidRequest("the foreground endpoint accepts table uploads only")
    if target == "projects" and suffix in MEDIA:
        raise InvalidRequest("upload a screenshot inside a conversation")
    content = bytearray()
    byte_limit = IMAGE_LIMIT if suffix in MEDIA else TABLE_LIMIT
    grant = _snapshot.get() if target == "projects" and foreground else None
    if grant:
        if grant[:2] != (target_id, filename):
            raise InvalidRequest("project snapshot does not match destination")
        byte_limit = grant[2]
    async for chunk in chunks:
        if len(content) + len(chunk) > byte_limit:
            raise InvalidRequest("attachment exceeds the upload limit")
        content.extend(chunk)
    if not content:
        raise InvalidRequest("attachment is empty")
    if suffix in MEDIA:
        await to_thread(_validate_image, content, MEDIA[suffix])
    digest = sha256(content).hexdigest()
    if grant and (len(content), digest) != grant[2:]:
        raise InvalidRequest("project snapshot content changed")
    identity = [actor.scope_id, actor.actor_id, target, target_id, key]
    if foreground:
        identity.insert(0, "foreground-v1")
    aid = "att_" + _hash("\0".join(identity))
    folder = versions.scope_root(actor.scope_id) / NAMESPACE / _hash(actor.actor_id) / aid
    # Use generated file identities only; the original filename is display metadata.
    logical = folder / ("source" + suffix)
    path = folder / (digest + suffix)
    row = {"id": aid, "scope_id": actor.scope_id, "actor_id": actor.actor_id, "target": target,
           "target_id": target_id, "name": filename, "media": MEDIA.get(suffix, "table"),
           "logical": str(logical), "physical": str(path), "digest": digest, "size": len(content),
           "revision": None, "event": None, "ready": False, "cleared": owner.get("cleared", 0)}
    # Reserve identity before registering any version. A crash leaves an invisible
    # reservation; an identical retry can complete it without admitting other bytes.
    async with dialogue.store.transaction() as tx:
        current = await tx.owned(target, target_id, actor, lock=True)
        if current.get("cleared", 0) != row["cleared"]:
            raise NotFound("attachment destination was cleared")
        previous = await tx.get("attachments", aid)
        if previous:
            if previous["cleared"] != row["cleared"]:
                raise NotFound("attachment destination was cleared")
            if (previous["digest"], previous["name"]) != (digest, filename):
                raise IdempotencyConflict("upload key already used for another attachment")
            logical, path = Path(previous["logical"]), Path(previous["physical"])
        if path.resolve() != path or not versions.allowed(actor.scope_id, path, AgentRole.MAIN):
            raise NotFound("attachment storage is outside the configured grant")
        if suffix in TABLES and not foreground and not versions.allowed(actor.scope_id, path, AgentRole.PROACTIVE):
            raise NotFound("dataset storage is outside the configured grant")
        if previous and previous["ready"]:
            return previous
        if not previous:
            await tx.insert("attachments", row)
    await to_thread(_write, path, content)
    event = None
    if suffix in TABLES:
        event = await versions._register(actor.scope_id, logical, path, digest, len(content), key,
                                         foreground=foreground)
    async with dialogue.store.transaction() as tx:
        current = await tx.owned(target, target_id, actor, lock=True)
        if current.get("cleared", 0) != row["cleared"]:
            raise NotFound("attachment destination was cleared")
        return await tx.update("attachments", aid, {"ready": True, "event": event.id if event else None,
                                                    "revision": event.seq if event else None})


async def replace_project_version(dialogue, actor, project_id, logical, key, chunks):
    versions = dialogue.transform.versions
    parts = private_parts(versions, logical)
    if not owner_matches(parts, actor):
        raise NotFound("private source is unavailable")
    row = await dialogue.store.lookup("attachments", parts[2])
    if not row or not row["ready"] or row["target"] != "projects" or row["target_id"] != project_id or row["logical"] != logical:
        raise NotFound("private source is unavailable")
    content = await read_table_version(chunks)
    digest = sha256(content).hexdigest()
    source = Path(logical)
    dest = source.with_name(digest + source.suffix)
    if dest.resolve() != dest:
        raise NotFound("private source is unavailable")
    versions._authorize(actor.scope_id, dest)
    await to_thread(_write, dest, content)
    return await versions._register(actor.scope_id, source, dest, digest, len(content), key)


async def read_table_version(chunks):
    content = bytearray()
    async for chunk in chunks:
        if len(content) + len(chunk) > TABLE_LIMIT:
            raise InvalidRequest("attachment exceeds the upload limit")
        content.extend(chunk)
    if not content:
        raise InvalidRequest("dataset body is empty")
    return content


async def visible(dialogue, actor, conv, aid, *, pinned_event=None):
    row = await dialogue.store.lookup("attachments", aid)
    if not row or not row["ready"] or (row["scope_id"], row["actor_id"]) != (actor.scope_id, actor.actor_id):
        raise NotFound("attachment is unavailable")
    if row["target"] == "conversations":
        if row["target_id"] != conv["id"] or row["cleared"] != conv["cleared"]:
            raise NotFound("attachment is unavailable")
    elif row["target_id"] != conv["project_id"]:
        raise NotFound("attachment is unavailable")
    elif not any(s["path"] == row["logical"] for s in await dialogue.store.sources(actor, conv["project_id"])):
        raise NotFound("attachment is unavailable")
    if row["target"] == "projects" and row["media"] == "table":
        # The immutable upload key keeps its original digest. The version registry
        # is the sole authority on the currently bound project table.
        if pinned_event is None:
            event = await dialogue.source_version(actor, row["logical"], foreground=True)
        else:
            if pinned_event.subject_ref != row["logical"]:
                raise NotFound("attachment version is unavailable")
            await dialogue.check_source_version(actor, pinned_event, foreground=True)
            event = pinned_event
        row = row | {"physical": event.payload["version_path"], "digest": event.payload["sha256"],
                     "size": event.payload["size_bytes"], "revision": event.seq, "event": event.id}
    path = Path(row["physical"])
    if not dialogue.transform.versions.allowed(actor.scope_id, path, AgentRole.MAIN) or not path.is_file():
        raise NotFound("attachment is unavailable")
    return row


def pin(row):
    return {k: row[k] for k in ("id", "name", "logical", "physical", "event", "revision")}


async def image_payloads(dialogue, actor, conv, ids):
    result = []
    for aid in ids:
        row = await visible(dialogue, actor, conv, aid)
        if row["media"] != "table":
            raw = await to_thread(Path(row["physical"]).read_bytes)
            if sha256(raw).hexdigest() != row["digest"]:
                raise NotFound("attachment bytes changed")
            result.append({"media": row["media"], "data": base64.b64encode(raw).decode("ascii")})
    return result
