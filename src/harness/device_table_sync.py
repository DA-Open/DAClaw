"""A revocable device writer for one existing private project table."""

from .contracts import IdempotencyConflict, InvalidTransition, NotFound, VersionConflict, new_id
from .project_versions import _public, foreground_target, publish_foreground_version, receipt_id


_TABLE = "device_table_syncs"


def _key(sync_id, sequence):
    # The private namespace cannot be supplied as a normal HTTP header.
    return f"\0table-sync:{sync_id}:{sequence}"


def _view(row, current, now, expiry, *, revoked=False):
    fields = ("id", "project_id", "workspace_binding_id", "source_id", "selection_id", "format",
              "sequence", "revision", "sha256", "synced_at")
    status = "active"
    if expiry <= now and row["revoked_at"] is None:
        status = "expired"
    elif revoked or row["revoked_at"] or current is None:
        status = "revoked"
    elif current.seq != row["revision"]:
        status = "conflict"
    return {field: row[field] for field in fields} | {
        "status": status, "expires_at": expiry, "current_revision": current.seq if current else None,
    }


class DeviceTableSync:
    def __init__(self, dialogue, devices):
        self.dialogue, self.devices = dialogue, devices
        self.store, self.clock = devices.store, devices.clock

    def enabled(self, actor):
        flags = self.devices.policy.features.get(actor.scope_id)
        return bool(flags and flags.table_sync and self.devices.enabled(actor))

    def _require(self, actor):
        if not self.enabled(actor):
            raise NotFound("table sync is unavailable")

    async def _grant(self, tx, actor, project_id, workspace_id, device_id):
        device = await tx.owned("local_devices", device_id, actor)
        workspace = await tx.owned("workspace_bindings", workspace_id, actor)
        if (device["project_id"] != project_id or workspace["project_id"] != project_id
                or workspace["device_id"] != device_id):
            raise NotFound("table sync is unavailable")
        return device, workspace

    @staticmethod
    def _expiry(device, workspace):
        return min(device["expires_at"], workspace["expires_at"])

    def _live(self, device, workspace):
        return (device["revoked_at"] is None and workspace["status"] == "active"
                and self._expiry(device, workspace) > self.clock())

    @staticmethod
    def _matches(row, device, workspace):
        return (row["device_generation"] == device["generation"]
                and row["workspace_generation"] == workspace["generation"] and row["revoked_at"] is None)

    async def _bound(self, tx, actor, authenticated, sync_id):
        self._require(actor)
        row = await tx.owned(_TABLE, sync_id, actor)
        if row["device_id"] != authenticated["id"]:
            raise NotFound("table sync is unavailable")
        device, workspace = await self._grant(tx, actor, row["project_id"], row["workspace_binding_id"], row["device_id"])
        if (not self._matches(row, device, workspace) or not self._live(device, workspace)
                or device["generation"] != authenticated["generation"]):
            raise NotFound("table sync is unavailable")
        return row, self._expiry(device, workspace)

    async def _target(self, tx, actor, project_id, source_id, *, lock_project=True):
        source, current, _ = await foreground_target(self.dialogue.transform.versions, tx, actor, project_id, source_id,
                                                      lock_project=lock_project)
        return source, current

    async def recovery_version(self, actor, conversation, job):
        """Return an already-linked job's sync version without polling its device."""
        self._require(actor)
        async with self.store.transaction() as tx:
            row = await tx.owned(_TABLE, job["sync_id"], actor)
            if (row["project_id"] != conversation["project_id"] or row["device_id"] != job["device_id"]
                    or row["workspace_binding_id"] != job["binding_id"] or row["source_id"] != job["source_id"]
                    or row["device_generation"] != job["device_generation"]
                    or row["workspace_generation"] != job["binding_generation"]):
                raise NotFound("table sync is unavailable")
            device, binding = await self._grant(tx, actor, row["project_id"], row["workspace_binding_id"], row["device_id"])
            if not self._matches(row, device, binding) or not self._live(device, binding):
                raise NotFound("table sync is unavailable")
            _, version = await self._target(tx, actor, row["project_id"], row["source_id"], lock_project=False)
        return {"sync_id": row["id"], "last_synced_revision": row["revision"], "current_revision": version.seq,
                "at_last_sync": (version.seq, version.payload["sha256"]) == (row["revision"], row["sha256"]),
                "local_file_current": None}

    async def register(self, actor, authenticated, *, project_id, workspace_binding_id, directory_id, source_id,
                       selection_id, format, expected_revision):
        self._require(actor)
        async with self.store.transaction() as tx:
            await tx.lock_scope(actor.scope_id)
            source, current = await self._target(tx, actor, project_id, source_id)
            device, workspace = await self._grant(tx, actor, project_id, workspace_binding_id, authenticated["id"])
            if (not self._live(device, workspace) or device["generation"] != authenticated["generation"]
                    or workspace["directory_id"] != directory_id):
                raise NotFound("table sync is unavailable")
            if source.suffix.lower() != "." + format:
                raise InvalidTransition("the selected file format must match the project source")
            same = await tx.rows(_TABLE, {"device_id": device["id"], "selection_id": selection_id}, limit=1)
            if same:
                row = same[0]
                if any(row[name] != value for name, value in (
                    ("project_id", project_id), ("workspace_binding_id", workspace_binding_id),
                    ("source_id", source_id), ("format", format), ("initial_revision", expected_revision),
                )):
                    raise IdempotencyConflict("this local selection is already bound to a different request")
                if not self._matches(row, device, workspace):
                    raise NotFound("table sync is unavailable")
                return _view(row, current, self.clock(), self._expiry(device, workspace))
            if current.seq != expected_revision:
                raise VersionConflict("the project source revision changed")
            existing = await tx.rows(_TABLE, {"source_id": source_id, "revoked_at": None}, limit=1)
            if existing:
                prior = existing[0]
                previous_device, previous_workspace = await self._grant(
                    tx, actor, project_id, prior["workspace_binding_id"], prior["device_id"],
                )
                if self._matches(prior, previous_device, previous_workspace) and self._live(previous_device, previous_workspace):
                    raise InvalidTransition("this project source already has an active table sync")
                await tx.update(_TABLE, prior["id"], {"revoked_at": self.clock()})
            row = await tx.insert(_TABLE, {
                "id": new_id("sync"), "scope_id": actor.scope_id, "actor_id": actor.actor_id, "project_id": project_id,
                "source_id": source_id, "workspace_binding_id": workspace_binding_id, "workspace_generation": workspace["generation"],
                "device_id": device["id"], "device_generation": device["generation"], "selection_id": selection_id,
                "format": format, "sequence": 0, "initial_revision": expected_revision, "revision": current.seq,
                "sha256": current.payload["sha256"], "synced_at": None, "revoked_at": None,
            })
            return _view(row, current, self.clock(), self._expiry(device, workspace))

    async def check(self, actor, authenticated, sync_id, pending_sequence=None, retire_uncommitted=False):
        async with self.store.transaction() as tx:
            if retire_uncommitted:
                await tx.lock_scope(actor.scope_id)
            row, expiry = await self._bound(tx, actor, authenticated, sync_id)
            _, current = await self._target(tx, actor, row["project_id"], row["source_id"], lock_project=retire_uncommitted)
            previous = None
            if pending_sequence is not None:
                key = _key(sync_id, pending_sequence)
                previous = await tx.get("version_receipts", receipt_id(actor, row["source_id"], key))
                if retire_uncommitted and previous is None:
                    # Fence the old operation under the same scope lock as its
                    # final publication. A request still receiving bytes loses.
                    if pending_sequence == row["sequence"] + 1:
                        row = await tx.update(_TABLE, sync_id, {"sequence": pending_sequence})
                    elif pending_sequence > row["sequence"]:
                        raise InvalidTransition("table sync operation is out of sequence")
            result = _view(row, current, self.clock(), expiry)
            if pending_sequence is not None:
                result["pending_receipt"] = _public(previous, replayed=True) if previous else None
            return result

    async def publish(self, actor, authenticated, sync_id, sequence, expected_revision, chunks):
        async with self.store.transaction() as tx:
            row, _ = await self._bound(tx, actor, authenticated, sync_id)
        sync = _SyncWrite(self, actor, authenticated, sync_id, sequence)
        return await publish_foreground_version(
            self.dialogue, actor, row["project_id"], row["source_id"], _key(sync_id, sequence),
            expected_revision, chunks, sync=sync,
        )

    async def listing(self, actor, project_id):
        self._require(actor)
        async with self.store.transaction() as tx:
            await tx.owned("projects", project_id, actor)
            rows = await tx.rows(_TABLE, {"scope_id": actor.scope_id, "actor_id": actor.actor_id, "project_id": project_id})
            items = []
            for row in rows:
                device, workspace = await self._grant(tx, actor, project_id, row["workspace_binding_id"], row["device_id"])
                try:
                    _, current = await self._target(tx, actor, project_id, row["source_id"], lock_project=False)
                except (NotFound, InvalidTransition):
                    current = None
                revoked = not self._matches(row, device, workspace) or not self._live(device, workspace)
                items.append(_view(row, current, self.clock(), self._expiry(device, workspace), revoked=revoked))
            return items

    async def revoke(self, actor, project_id, sync_id):
        self._require(actor)
        async with self.store.transaction() as tx:
            await tx.lock_scope(actor.scope_id)
            await tx.owned("projects", project_id, actor, lock=True)
            row = await tx.owned(_TABLE, sync_id, actor)
            if row["project_id"] != project_id:
                raise NotFound("table sync is unavailable")
            if row["revoked_at"] is None:
                row = await tx.update(_TABLE, sync_id, {"revoked_at": self.clock()})
            device, workspace = await self._grant(tx, actor, project_id, row["workspace_binding_id"], row["device_id"])
            return _view(row, None, self.clock(), self._expiry(device, workspace))


class _SyncWrite:
    def __init__(self, service, actor, authenticated, sync_id, sequence):
        self.service, self.actor, self.authenticated = service, actor, authenticated
        self.sync_id, self.sequence = sync_id, sequence

    async def validate(self, tx, source, expected_revision, previous):
        row, _ = await self.service._bound(tx, self.actor, self.authenticated, self.sync_id)
        if source.suffix.lower() != "." + row["format"]:
            raise NotFound("table sync is unavailable")
        if previous is None and self.sequence != row["sequence"] + 1:
            raise InvalidTransition("table sync operation is out of sequence")
        if previous is None and expected_revision != row["revision"]:
            raise VersionConflict("the sync baseline changed")

    async def record(self, tx, receipt):
        await tx.update(_TABLE, self.sync_id, {
            "sequence": self.sequence, "revision": receipt["revision"], "sha256": receipt["sha256"],
            "synced_at": self.service.clock(),
        })
