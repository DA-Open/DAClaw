"""Publish a private project table revision with an atomic operation receipt."""

from asyncio import CancelledError, create_task, shield, to_thread
from hashlib import sha256
import os
from pathlib import Path
from tempfile import NamedTemporaryFile

from .contracts import IdempotencyConflict, InvalidTransition, NotFound, canonical_json
from .dialogue_attachments import TABLES, owner_matches, read_table_version
from .personal.analysis_types import VERSION_SOURCE


_PUBLIC_RECEIPT_FIELDS = ("source_id", "outcome", "revision", "event_id", "sha256")


def _fingerprint(parts):
    return sha256(canonical_json(parts).encode()).hexdigest()


def _parser_fingerprint(path):
    # Private attachments have no per-upload parser options. Bump the format
    # contract here if the defaults that interpret their bytes change.
    return "private-table-v1:" + path.suffix.lower()


def _same_version(previous, candidate):
    current = previous.payload
    incoming = candidate.payload
    parser = current.get("parser_fingerprint")
    if parser is None:
        # Legacy raw private attachments used the same fixed defaults. Other
        # formats or uncertain metadata do not qualify for content deduplication.
        prior_file = Path(current["version_path"])
        source = Path(previous.subject_ref)
        if prior_file.suffix.lower() == source.suffix.lower() and source.suffix.lower() in TABLES:
            parser = _parser_fingerprint(source)
    return current["sha256"] == incoming["sha256"] and parser == incoming["parser_fingerprint"]


def _check_project_upload(actor, project, logical, row):
    if (not row or not row["ready"] or row["media"] != "table" or row["target"] != "projects"
            or row["target_id"] != project or row["logical"] != logical
            or (row["scope_id"], row["actor_id"]) != (actor.scope_id, actor.actor_id)):
        raise NotFound("project source is unavailable")


def _public(row, *, replayed):
    return {key: row[key] for key in _PUBLIC_RECEIPT_FIELDS} | {"replayed": replayed}


def _stage(directory, content):
    with NamedTemporaryFile(dir=directory, prefix=".foreground-upload-", delete=False) as output:
        path = Path(output.name)
        try:
            output.write(content)
            output.flush()
            if os.name == "posix":
                os.fchmod(output.fileno(), 0o444)
            os.fsync(output.fileno())
        except BaseException:
            output.close()
            path.unlink(missing_ok=True)
            raise
    return path


def _link(staged, destination):
    try:
        os.link(staged, destination)
    except FileExistsError:
        return False
    return True


def _sync_directory(directory):
    if os.name == "posix":
        fd = os.open(directory, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


async def publish_foreground_version(dialogue, actor, project_id, source_id, key, expected_revision, chunks):
    """Stage bounded bytes before taking the scope/project locks."""
    store = dialogue.store
    versions = dialogue.transform.versions
    await store.get("projects", project_id, actor)
    binding = await store.lookup("sources", source_id)
    if versions is None or not binding or not binding["active"] or binding["project_id"] != project_id:
        raise NotFound("project source is unavailable")
    logical = binding["path"]
    parts = versions.private_parts(logical)
    if not owner_matches(parts, actor):
        raise NotFound("project source is unavailable")
    upload_id = parts[2]
    _check_project_upload(actor, project_id, logical, await store.lookup("attachments", upload_id))
    current = await dialogue.source_version(actor, logical, foreground=True)
    if current.payload.get("lineage"):
        raise InvalidTransition("use the registered transformation to publish a derived table")

    content = await read_table_version(chunks)
    digest = sha256(content).hexdigest()
    source = Path(logical)
    # The legacy endpoint links <digest>.<format> outside the scope lock.
    # A separate content address lets this writer undo its own new link safely.
    destination = source.with_name(digest + ".foreground" + source.suffix)
    if destination.resolve() != destination:
        raise NotFound("project source is unavailable")
    key_hash = sha256(key.encode()).hexdigest()
    operation = _fingerprint([actor.scope_id, actor.actor_id, source_id, key_hash])
    parser = _parser_fingerprint(source)
    request = _fingerprint([expected_revision, digest, len(content), parser])
    candidate = versions.version_event(
        actor.scope_id, source, destination, digest, len(content), "foreground:" + operation,
        parser_fingerprint=parser,
    )
    async def decide(staged=None):
        async with store.transaction() as tx:
            await tx.lock_scope(actor.scope_id)
            await tx.owned("projects", project_id, actor, lock=True)
            remaining = await tx.get("sources", source_id)
            if (not remaining or not remaining["active"] or remaining["project_id"] != project_id
                    or remaining["path"] != logical):
                raise NotFound("project source is unavailable")
            upload = await tx.get("attachments", upload_id)
            _check_project_upload(actor, project_id, logical, upload)
            original = await tx.dataset_event(actor.scope_id, upload["event"])
            current = await tx.dataset_version(actor.scope_id, logical)
            if not original or original.source != VERSION_SOURCE or original.subject_ref != logical or not current:
                raise NotFound("project source is unavailable")
            if current.payload.get("lineage"):
                raise InvalidTransition("use the registered transformation to publish a derived table")
            foreground = original.payload.get("foreground_upload") is True
            try:
                versions._authorize(actor.scope_id, source, foreground=foreground)
                versions._authorize(actor.scope_id, Path(current.payload["version_path"]), foreground=foreground)
            except PermissionError:
                raise NotFound("project source is unavailable") from None

            previous = await tx.get("version_receipts", operation)
            if previous is not None:
                if previous["request_fingerprint"] != request:
                    raise IdempotencyConflict("Idempotency-Key already used with a different project version request")
                return _public(previous, replayed=True), None

            if current.seq != expected_revision:
                raise InvalidTransition("the project source revision changed")
            same = _same_version(current, candidate)
            try:
                write_path = Path(current.payload["version_path"]) if same else destination
                versions._authorize(actor.scope_id, write_path, foreground=foreground)
            except PermissionError:
                raise NotFound("project source is unavailable") from None
            if not same and staged is None:
                return None

            linked = False
            try:
                published = None if same else await tx.append_dataset_version(candidate)
                version = published or current
                receipt = await tx.insert("version_receipts", {
                    "id": operation, "scope_id": actor.scope_id, "actor_id": actor.actor_id, "source_id": source_id,
                    "key_hash": key_hash, "request_fingerprint": request, "outcome": "created" if published else "no_change",
                    "event_id": version.id, "revision": version.seq, "sha256": version.payload["sha256"],
                })
                if published is not None:
                    linked = _link(staged, destination)
                    if linked:
                        _sync_directory(destination.parent)
                return _public(receipt, replayed=False), published
            except BaseException:
                # Scope lock is still held and this transaction did not commit.
                # Only remove a link this operation created.
                if linked:
                    destination.unlink(missing_ok=True)
                raise

    decided = await decide()
    if decided is not None:
        return decided
    staging = create_task(to_thread(_stage, destination.parent, content))
    try:
        staged = await shield(staging)
    except CancelledError:
        def discard(result):
            if not result.cancelled() and result.exception() is None:
                result.result().unlink(missing_ok=True)

        staging.add_done_callback(discard)
        raise
    try:
        return await decide(staged)
    finally:
        staged.unlink(missing_ok=True)

