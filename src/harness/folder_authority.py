"""Server-side authority for projects opened from an installation-bound folder."""

from hmac import compare_digest

from .contracts import IdempotencyConflict, InvalidTransition, NotFound, new_id
from .local_devices import DEVICE_TTL, WORKSPACE_TTL, _binding_view, _device_view, _digest

ROOTS = "local_folder_projects"
RECEIPTS = "local_folder_open_receipts"


class FolderAuthority:
    def __init__(self, devices, clock, owner):
        self.devices = devices
        self.store = devices.store
        self.clock = clock
        self.owner = owner

    async def _same_locator(self, tx, folder_id, locator_id):
        rows = await tx.rows(ROOTS, {"scope_id": self.owner.scope_id, "actor_id": self.owner.actor_id,
                                    "locator_id": locator_id}, limit=1)
        if rows and rows[0]["id"] != folder_id:
            raise InvalidTransition("原位置已换成其他文件夹，请检查原项目后再授权。")

    async def _resolve(self, tx, link, credential):
        if (link["scope_id"], link["actor_id"]) != (self.owner.scope_id, self.owner.actor_id):
            raise NotFound("文件夹项目不可用。")
        project = await tx.owned("projects", link["project_id"], self.owner)
        device = await tx.owned("local_devices", link["device_id"], self.owner)
        binding = await tx.owned("workspace_bindings", link["binding_id"], self.owner)
        if (project["id"] != device["project_id"] or project["id"] != binding["project_id"]
                or device["id"] != binding["device_id"]
                or (credential is not None
                    and not compare_digest(device["credential_digest"], _digest(credential, "dara-device-")))):
            raise NotFound("文件夹项目不可用。")
        return project, device, binding

    @staticmethod
    def _status(device, binding, now):
        if device["revoked_at"] is not None or binding["status"] != "active":
            return "revoked"
        if device["expires_at"] <= now or binding["expires_at"] <= now:
            return "expired"
        return "available"

    @staticmethod
    def _view(project, device, binding, link, now):
        return {"project": {field: project[field] for field in ("id", "name")},
                "binding": _binding_view(binding, now) | {"permission": "read"},
                "device": _device_view(device, now),
                "folder_id": link["id"], "status": FolderAuthority._status(device, binding, now)}

    async def lookup(self, folder_id, locator_id, credential):
        self.devices._require_management(self.owner)
        async with self.store.transaction() as tx:
            await self._same_locator(tx, folder_id, locator_id)
            link = await tx.get(ROOTS, folder_id)
            if link is None:
                return None
            project, device, binding = await self._resolve(tx, link, credential)
            return self._view(project, device, binding, link, self.clock())

    async def grant(self, project_id, credential):
        self.devices._require_management(self.owner)
        async with self.store.transaction() as tx:
            await tx.owned("projects", project_id, self.owner)
            rows = await tx.rows(ROOTS, {"project_id": project_id}, limit=1)
            if not rows:
                return None
            project, device, binding = await self._resolve(tx, rows[0], credential)
            return self._view(project, device, binding, rows[0], self.clock())

    def _receipt(self, prior, folder_id, fingerprint):
        if prior is not None and (prior["scope_id"] != self.owner.scope_id or prior["actor_id"] != self.owner.actor_id
                                  or prior["folder_id"] != folder_id or prior["request_fingerprint"] != fingerprint):
            raise IdempotencyConflict("此操作键已用于另一份确认，请重新确认后提交。")

    async def open(self, *, folder_id, locator_id, alias, name, credential, receipt_id, fingerprint,
                   selection_expiry, grant_expiry):
        self.devices._require_management(self.owner)
        owner = {"scope_id": self.owner.scope_id, "actor_id": self.owner.actor_id}
        async with self.store.transaction() as tx:
            await tx.lock_scope(self.owner.scope_id)
            now = self.clock()
            if selection_expiry <= now:
                raise InvalidTransition("目录选择已失效，请重新选择。")
            await self._same_locator(tx, folder_id, locator_id)
            prior = await tx.get(RECEIPTS, receipt_id)
            self._receipt(prior, folder_id, fingerprint)
            link = await tx.get(ROOTS, folder_id)
            if link:
                project, device, binding = await self._resolve(tx, link, credential)
                if self._status(device, binding, now) != "available":
                    raise InvalidTransition("原项目的目录授权已失效，请检查原项目的设备设置。")
                if link["locator_id"] != locator_id:
                    await tx.update(ROOTS, link["id"], {"locator_id": locator_id})
            elif prior:
                raise NotFound("文件夹项目不可用。")
            else:
                project = await tx.insert("projects", owner | {
                    "id": new_id("project"), "name": name, "created_at": now, "pinned": False, "deleted_at": None,
                })
                device = await self.devices._insert_device(tx, self.owner, project["id"], "我的电脑", credential, now)
                binding = await self.devices._insert_binding(
                    tx, device, new_id("dir"), alias, now, confirmed=True, expires_by=grant_expiry,
                )
                link = await tx.insert(ROOTS, owner | {
                    "id": folder_id, "locator_id": locator_id, "project_id": project["id"],
                    "device_id": device["id"], "binding_id": binding["id"],
                })
            if prior is None:
                await tx.insert(RECEIPTS, owner | {"id": receipt_id, "folder_id": folder_id,
                                                    "request_fingerprint": fingerprint})
            return self._view(project, device, binding, link, now)

    async def renew(self, project_id, *, folder_id, credential, receipt_id, fingerprint,
                    device_generation, binding_generation):
        self.devices._require_management(self.owner)
        async with self.store.transaction() as tx:
            await tx.lock_scope(self.owner.scope_id)
            now = self.clock()
            link = await tx.get(ROOTS, folder_id)
            if link is None or link["project_id"] != project_id:
                raise NotFound("文件夹项目不可用。")
            project, device, binding = await self._resolve(tx, link, credential)
            prior = await tx.get(RECEIPTS, receipt_id)
            self._receipt(prior, folder_id, fingerprint)
            generations = device["generation"], binding["generation"]
            expected = device_generation, binding_generation
            status = self._status(device, binding, now)
            if prior:
                if status != "available" or generations != (expected[0] + 1, expected[1] + 1):
                    raise InvalidTransition("原续权已失效，请检查项目状态。")
                return self._view(project, device, binding, link, now)
            if status != "expired" or generations != expected:
                raise InvalidTransition("只能续期当前已到期且未撤销的原目录授权。")
            device = await tx.update("local_devices", device["id"], {
                "generation": device_generation + 1, "expires_at": now + DEVICE_TTL,
            })
            binding = await tx.update("workspace_bindings", binding["id"], {
                "generation": binding_generation + 1, "expires_at": now + WORKSPACE_TTL,
            })
            await tx.insert(RECEIPTS, {"id": receipt_id, "scope_id": self.owner.scope_id, "actor_id": self.owner.actor_id,
                                      "folder_id": folder_id, "request_fingerprint": fingerprint})
            return self._view(project, device, binding, link, now)
