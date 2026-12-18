"""Project-scoped device enrollment. Local path mappings never enter this service."""

from datetime import timedelta
from hashlib import sha256
import re
from secrets import token_urlsafe

from .contracts import Actor, AgentRole, ErrorCode, HarnessError, IdempotencyConflict, InvalidTransition, NotFound, VersionConflict, new_id


PAIR_TTL = timedelta(minutes=5)
PENDING_TTL = timedelta(minutes=15)
WORKSPACE_TTL = timedelta(days=7)
DEVICE_TTL = timedelta(days=30)


class DeviceAuthenticationError(HarnessError):
    code = ErrorCode.UNAUTHENTICATED


def _token(prefix):
    return prefix + token_urlsafe(32)


def _digest(value, prefix):
    if not value.startswith(prefix) or not re.fullmatch(r"[A-Za-z0-9_-]{43}", value[len(prefix):]):
        raise DeviceAuthenticationError("invalid device or pairing credential")
    return sha256(value.encode()).hexdigest()


def _owner(row):
    return Actor(scope_id=row["scope_id"], actor_id=row["actor_id"])


def _device_view(row, now, *, project_live=True):
    status = "active"
    if row["revoked_at"] is not None or not project_live:
        status = "revoked"
    elif row["expires_at"] <= now:
        status = "expired"
    return {key: row[key] for key in ("id", "name", "project_id", "generation", "expires_at")} | {"status": status}


def _binding_view(row, now):
    status = row["status"]
    if status != "revoked" and row["expires_at"] <= now:
        status = "expired"
    keys = ("id", "directory_id", "alias", "device_id", "project_id", "generation", "expires_at")
    return {key: row[key] for key in keys} | {"status": status}


class LocalDevices:
    def __init__(self, store, policy, clock):
        self.store = store
        self.policy = policy
        self.clock = clock

    def enabled(self, actor):
        flags = self.policy.features.get(actor.scope_id)
        return bool(flags and flags.local_devices and self.policy.user_grant(actor.scope_id, AgentRole.MAIN))

    def _require_management(self, actor):
        if not self.enabled(actor):
            raise NotFound("local device management is unavailable")

    @staticmethod
    async def _insert_device(tx, actor, project_id, name, token, now):
        return await tx.insert("local_devices", {
            "id": new_id("device"), "scope_id": actor.scope_id, "actor_id": actor.actor_id,
            "project_id": project_id, "name": name,
            "credential_digest": _digest(token, "dara-device-"), "generation": 1,
            "created_at": now, "expires_at": now + DEVICE_TTL, "revoked_at": None,
        })

    @staticmethod
    async def _insert_binding(tx, device, directory_id, alias, now, *, confirmed=False, expires_by=None):
        ttl = WORKSPACE_TTL if confirmed else PENDING_TTL
        expiry = min(now + ttl, device["expires_at"])
        if expires_by is not None:
            expiry = min(expiry, expires_by)
        return await tx.insert("workspace_bindings", {
            "id": new_id("workspace"), "scope_id": device["scope_id"], "actor_id": device["actor_id"],
            "project_id": device["project_id"], "device_id": device["id"], "directory_id": directory_id,
            "alias": alias, "status": "active" if confirmed else "pending", "generation": 2 if confirmed else 1,
            "expires_at": expiry,
        })

    async def start_pairing(self, actor, project_id, name):
        code = _token("dara-pair-")
        async with self.store.transaction() as tx:
            await tx.lock_scope(actor.scope_id)
            self._require_management(actor)
            await tx.owned("projects", project_id, actor, lock=True)
            row = await tx.insert("device_pairings", {
                "id": new_id("pair"), "scope_id": actor.scope_id, "actor_id": actor.actor_id,
                "project_id": project_id, "name": name, "device_id": None,
                "code_digest": _digest(code, "dara-pair-"), "expires_at": self.clock() + PAIR_TTL,
            })
        return {"pairing_id": row["id"], "code": code, "expires_at": row["expires_at"]}

    async def exchange(self, code):
        digest = _digest(code, "dara-pair-")
        token = _token("dara-device-")
        async with self.store.transaction() as tx:
            rows = await tx.rows("device_pairings", {"code_digest": digest})
            if not rows:
                raise DeviceAuthenticationError("invalid or expired device pairing")
            await tx.lock_scope(rows[0]["scope_id"])
            pairing = await tx.get("device_pairings", rows[0]["id"], lock=True)
            now = self.clock()
            if pairing is None or pairing["expires_at"] <= now:
                raise DeviceAuthenticationError("invalid or expired device pairing")
            actor = _owner(pairing)
            try:
                self._require_management(actor)
                await tx.owned("projects", pairing["project_id"], actor, lock=True)
            except NotFound:
                raise DeviceAuthenticationError("invalid or expired device pairing") from None
            if pairing["device_id"] is not None:
                raise IdempotencyConflict("device pairing has already been used")
            device = await self._insert_device(tx, actor, pairing["project_id"], pairing["name"], token, now)
            await tx.update("device_pairings", pairing["id"], {"device_id": device["id"]})
        return {"device": _device_view(device, now), "device_token": token}

    async def _check_device(self, tx, device, now):
        if device is None or _device_view(device, now)["status"] != "active":
            raise DeviceAuthenticationError("device credential is unavailable")
        actor = _owner(device)
        try:
            self._require_management(actor)
            await tx.owned("projects", device["project_id"], actor)
        except NotFound:
            raise DeviceAuthenticationError("device credential is unavailable") from None

    async def authenticate(self, credential):
        digest = _digest(credential, "dara-device-")
        async with self.store.transaction() as tx:
            rows = await tx.rows("local_devices", {"credential_digest": digest})
            device = rows[0] if rows else None
            now = self.clock()
            await self._check_device(tx, device, now)
        return _device_view(device, now)

    async def register(self, authenticated, directory_id, alias):
        async with self.store.transaction() as tx:
            selected = await tx.get("local_devices", authenticated["id"])
            if selected is None:
                raise DeviceAuthenticationError("device credential is unavailable")
            await tx.lock_scope(selected["scope_id"])
            device = await tx.get("local_devices", selected["id"], lock=True)
            now = self.clock()
            await self._check_device(tx, device, now)
            if device["generation"] != authenticated["generation"]:
                raise DeviceAuthenticationError("device credential is unavailable")
            matches = await tx.rows("workspace_bindings", {"device_id": device["id"], "directory_id": directory_id})
            if matches:
                row = matches[0]
                if row["alias"] != alias:
                    raise IdempotencyConflict("directory identifier already has a different alias")
            else:
                row = await self._insert_binding(tx, device, directory_id, alias, now)
        return _binding_view(row, now)

    async def devices(self, actor):
        self._require_management(actor)
        async with self.store.transaction() as tx:
            rows = await tx.rows("local_devices", {"scope_id": actor.scope_id, "actor_id": actor.actor_id},
                                 order="id")
            now = self.clock()
            items = []
            for row in rows:
                project = await tx.get("projects", row["project_id"])
                live = bool(project and project["deleted_at"] is None)
                items.append(_device_view(row, now, project_live=live))
        return items

    async def bindings(self, actor, project_id):
        self._require_management(actor)
        async with self.store.transaction() as tx:
            await tx.owned("projects", project_id, actor)
            rows = await tx.rows("workspace_bindings", {"scope_id": actor.scope_id, "actor_id": actor.actor_id,
                                                       "project_id": project_id}, order="id")
            now = self.clock()
        return [_binding_view(row, now) for row in rows]

    async def _bound(self, tx, actor, project_id, binding_id):
        await tx.lock_scope(actor.scope_id)
        self._require_management(actor)
        await tx.owned("projects", project_id, actor, lock=True)
        row = await tx.owned("workspace_bindings", binding_id, actor, lock=True)
        if row["project_id"] != project_id:
            raise NotFound("workspace binding is unavailable")
        return row

    async def confirm(self, actor, project_id, binding_id, expected_generation):
        async with self.store.transaction() as tx:
            row = await self._bound(tx, actor, project_id, binding_id)
            now = self.clock()
            device = await tx.get("local_devices", row["device_id"])
            try:
                await self._check_device(tx, device, now)
            except DeviceAuthenticationError:
                raise InvalidTransition("workspace device is unavailable") from None
            status = _binding_view(row, now)["status"]
            if status == "active" and row["generation"] == expected_generation + 1:
                return _binding_view(row, now)
            if row["generation"] != expected_generation:
                raise VersionConflict("workspace binding generation changed")
            if status != "pending":
                raise InvalidTransition("workspace selection is no longer pending")
            row = await tx.update("workspace_bindings", row["id"], {
                "status": "active", "generation": row["generation"] + 1,
                "expires_at": min(now + WORKSPACE_TTL, device["expires_at"]),
            })
        return _binding_view(row, now)

    async def revoke_binding(self, actor, project_id, binding_id):
        async with self.store.transaction() as tx:
            row = await self._bound(tx, actor, project_id, binding_id)
            row = await self._revoke_binding(tx, row)
        return _binding_view(row, self.clock())

    @staticmethod
    async def _revoke_binding(tx, row):
        if row["status"] == "revoked":
            return row
        bound = await tx.update("workspace_bindings", row["id"], {
            "status": "revoked", "generation": row["generation"] + 1,
        })
        await tx.revoke_workspace_snapshots(binding_id=row["id"])
        return bound

    async def revoke_device(self, actor, device_id):
        async with self.store.transaction() as tx:
            await tx.lock_scope(actor.scope_id)
            self._require_management(actor)
            row = await tx.owned("local_devices", device_id, actor, lock=True)
            now = self.clock()
            if row["revoked_at"] is None:
                row = await tx.update("local_devices", row["id"], {
                    "revoked_at": now, "generation": row["generation"] + 1,
                })
                for binding in await tx.rows("workspace_bindings", {"device_id": row["id"]}):
                    await self._revoke_binding(tx, binding)
        return _device_view(row, now)
