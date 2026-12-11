"""Use the normal artifact contract without writing protected plaintext blobs."""

from hashlib import sha256

from ..contracts import Artifact, ArtifactRef, NotFound
from ..workspace_pages import PRIVATE_URI, active_snapshot
from .artifacts import FileArtifactStore


class WorkspaceArtifactStore(FileArtifactStore):
    pages = None

    async def put(self, value):
        context = active_snapshot()
        if context is None:
            return await super().put(value)
        if self.pages is None or context[2] != value.scope_id:
            raise NotFound("workspace content is unavailable")
        artifact = Artifact(scope_id=value.scope_id, task_id=value.task_id, name=value.name,
                            uri=PRIVATE_URI, media_type=value.media_type,
                            content_hash="sha256:" + sha256(value.content).hexdigest(),
                            size_bytes=len(value.content), source_refs=list(value.source_refs))
        await self.pages.put_sealed(artifact.id, value.content, context)
        return ArtifactRef.of(await self._repo.add(artifact))

    async def _read_bytes(self, artifact, actor):
        if artifact.uri == PRIVATE_URI:
            if self.pages is None:
                raise NotFound("workspace content is unavailable")
            return await self.pages.get_sealed(artifact, actor)
        return await super()._read_bytes(artifact, actor)
