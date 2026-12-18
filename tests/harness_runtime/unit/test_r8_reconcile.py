"""Check durable connector recovery independently of the advisory planner."""
import asyncio
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

from harness.contracts import Actor, canonical_hash
from harness.cross_app import Change, Resource, Snapshot, Unconfirmed, reconcile


OWNER = Actor(scope_id="one", actor_id="owner")


async def run(path, *, actor=OWNER, revoked=False, crash=False, visible=True):
    # The connector owns the operation journal. The planner cannot reconstruct
    # authorization or a remote commit from a stale checkpoint.
    async def read(current):
        if not path.exists():
            return Snapshot("r1", "before")
        op = json.loads(path.read_text())
        if current.account_id != op["owner"]:
            raise PermissionError
        assert op["key"] == canonical_hash([current.account_id, "intent", "note", "r1", "after"])
        if not op["visible"]:
            raise Unconfirmed("pending remote receipt")
        return Snapshot("r2", "after")

    async def write(current, revision, value, key):
        assert revision == "r1" and value == "after"
        with path.open("x") as f:
            json.dump({"owner": current.account_id, "key": key, "visible": visible}, f)
        if crash:
            os._exit(73)
        raise TimeoutError

    async def plan(_):
        return Change("note", "after")

    return await reconcile(actor, "intent", {"note": Resource(read, write)}, plan,
                           lambda view: view["note"].value == "after",
                           permitted=lambda *_: not revoked)


@pytest.mark.parametrize("visible", [True, False])
def test_new_process_recovers_only_from_authorized_connector_state(tmp_path, visible):
    path = tmp_path / "receipt.json"
    child = subprocess.run([sys.executable, __file__, str(path), str(int(visible))], check=False, timeout=30)
    assert child.returncode == 73
    original = path.read_bytes()
    with pytest.raises(PermissionError):
        asyncio.run(run(path, actor=Actor(scope_id="two", actor_id="owner")))
    with pytest.raises(PermissionError):
        asyncio.run(run(path, revoked=True))
    if visible:
        assert asyncio.run(run(path)) == ("complete",)
    else:
        with pytest.raises(Unconfirmed):
            asyncio.run(run(path))
    assert path.read_bytes() == original


if __name__ == "__main__":
    asyncio.run(run(Path(sys.argv[1]), crash=True, visible=bool(int(sys.argv[2]))))
