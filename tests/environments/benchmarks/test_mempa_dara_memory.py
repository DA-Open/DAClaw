"""Synthetic check of optional Dara memory against the pinned MemPABench interface."""
import asyncio
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest


def test_dara_memory_copy_is_independent_and_read_only(tmp_path):
    from environments.benchmarks.harness_product.personal_m2_mempa_roles import _unpack_code

    archive = os.getenv("DARA_MEMPA_TEST_ARCHIVE")
    if not archive:
        pytest.skip("set DARA_MEMPA_TEST_ARCHIVE to the pinned official-code.zip")
    _unpack_code(archive, tmp_path / "native")
    # Both projects publish a package called harness. Keep imports out of the pytest process.
    env = {k: os.environ[k] for k in ("WINDIR", "SYSTEMROOT", "TEMP", "TMP") if k in os.environ}
    env.update(HOME=str(tmp_path), USERPROFILE=str(tmp_path))
    subprocess.run([sys.executable, "-IB", str(Path(__file__).resolve())], cwd=tmp_path,
                   env=env, timeout=90, check=True)


async def exercise():
    from memory.adapter import MemoryAdapter
    from memory.events import MemoryEvent
    from memory.results import WriteStatus
    from memory.scope import AdapterMode, MemoryRetrievalBudget, MemoryScope, RetrieveRequest

    from environments.benchmarks.harness_product.mempa_dara_memory import DaraMemoryAdapter
    from src.harness.results.artifacts import ArtifactIntegrityError

    scope = MemoryScope("fixture", "speaker")
    root = Path.cwd().resolve()
    main_dir = root / "main" / scope.persona_id / "dara_memory"
    copy_dir = root / "copy" / scope.persona_id / "dara_memory"

    async def write(adapter, event, word):
        return await adapter.record_event(MemoryEvent(
            messages=[{"role": "user", "content": word}, {"role": "assistant", "content": "OK"}],
            run_id=scope.run_id, persona_id=scope.persona_id, agent_id="nanobot", session_id="s",
            turn_id=event, event_id=event, timestamp=datetime(2025, 1, 1, tzinfo=timezone.utc),
        ))

    def find(adapter, word, owner=scope, limit=20):
        return adapter.retrieve(RetrieveRequest(word, owner, "s", MemoryRetrievalBudget(max_items=limit)))

    main = DaraMemoryAdapter(main_dir, create=True)
    assert isinstance(main, MemoryAdapter)
    await main.setup_scope(scope)
    first = await write(main, "first", "pear")
    assert first.status == WriteStatus.committed and len(first.native_ids) == 2
    again = await write(main, "first", "pear")
    assert again.status == WriteStatus.accepted_no_change and again.native_ids == first.native_ids
    with pytest.raises(ValueError):
        await write(main, "first", "changed")
    shutil.copytree(main_dir, copy_dir)
    copy = DaraMemoryAdapter(copy_dir, branch=True)
    await copy.setup_scope(scope)
    before = copy.index.read_bytes()
    assert (await write(copy, "later", "plum")).status == WriteStatus.skipped_read_only
    with pytest.raises(PermissionError):
        await copy.set_mode(AdapterMode(read_only=False))
    with pytest.raises(PermissionError):
        await copy.reset_scope(scope)
    with pytest.raises(ValueError):
        await find(copy, "pear", MemoryScope("fixture", "another"))
    with pytest.raises(ValueError):
        await find(copy, "pear", MemoryScope("fixture", "speaker", backend_namespace="foreign"))
    with pytest.raises(ValueError):
        await DaraMemoryAdapter(copy_dir, branch=True).setup_scope(MemoryScope("other", "speaker"))

    await write(main, "later", "plum")
    restored = DaraMemoryAdapter(main_dir)
    await restored.setup_scope(scope)
    future = await find(restored, "plum")
    assert len(future.raw) == 1
    # A caller mixing up results must not inject a later turn into a frozen probe.
    with pytest.raises(ValueError):
        copy.format_context(future)
    other = DaraMemoryAdapter(root / "main" / "another" / "dara_memory", create=True)
    await other.setup_scope(MemoryScope("fixture", "another"))
    with pytest.raises(ValueError):
        other.format_context(future)
    with pytest.raises(ValueError):
        await find(copy, "pear", MemoryScope("fixture", "speaker", agent_id="other"))
    with pytest.raises(ValueError):
        await find(copy, "pear", MemoryScope("other", "speaker"))
    assert "plum" in restored.format_context(future)
    future.raw[0]["message"]["content"] = "modified"
    with pytest.raises(ValueError):
        restored.format_context(future)
    future.raw[0]["message"]["content"] = "plum"
    await restored.reset_scope(scope)
    with pytest.raises(ValueError):
        restored.format_context(future)
    assert (await find(copy, "plum")).raw == []
    assert (await find(copy, "pear", limit=0)).raw == []
    main_dir.rename(root / "detached")
    await copy.health()
    result = await find(copy, "pear")
    assert [row["id"] for row in result.raw] == first.native_ids[:1]
    context = json.loads(copy.format_context(result))
    assert set(context) == {"timestamp", "message"}
    assert context["message"] == {"role": "user", "content": "pear"}
    assert copy.index.read_bytes() == before
    blob = next(f for f in (copy_dir / "files").rglob("*") if f.is_file())
    blob.write_bytes(b"")
    with pytest.raises(ArtifactIntegrityError):
        await copy.health()


if __name__ == "__main__":
    sys.path[:0] = [str(Path.cwd() / "native"), str(Path(__file__).resolve().parents[3])]
    asyncio.run(exercise())
