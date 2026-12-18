"""Exercise two upstream Gaia2 CLI apps in an empty, disposable simulator.

Run inside the Gaia2 venv with the repository's src on PYTHONPATH. This is
not an official scenario and never connects to the user's calendar or drive.
"""
import asyncio
from datetime import datetime, timezone
from importlib.metadata import version
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory

from harness.contracts import Actor, canonical_hash
from harness.cross_app import Change, Conflict, Resource, Snapshot, reconcile


async def exercise(state):
    env = {"GAIA2_STATE_DIR": str(state), "PATH": os.defpath, "TZ": "UTC", "LANG": "C.UTF-8", "HOME": str(state)}
    (state / "events.jsonl").touch()
    (state / "filesystem").mkdir()
    owner = Actor(scope_id="simulator", actor_id="isolated")
    applied, plans = {}, []

    def call(app, *args):
        binary = Path(sys.executable).with_name(app)
        result = subprocess.run([binary, *args], env=env, cwd=state, timeout=5,
                                check=True, text=True, capture_output=True)
        return json.loads(result.stdout)

    def meeting(hour):
        return call("calendar", "add-event", "--title", "Study", "--start-datetime",
                    f"2030-07-01 {hour}:00:00", "--end-datetime", f"2030-07-01 {hour+1}:00:00")["event_id"]

    initial = meeting(14)

    async def calendar(actor):
        data = call("calendar", "get-events", "--start-date", "2030-07-01 00:00:00",
                    "--end-date", "2030-07-02 00:00:00")
        event, = data["events"]
        stamp = datetime.fromtimestamp(event["start_datetime"], timezone.utc)
        return Snapshot(canonical_hash(event), stamp.strftime("%Y%m%d-%H%M"))

    async def drive(actor):
        folders = call("cloud-drive", "ls", "--path", "/")
        return Snapshot(canonical_hash(folders), folders[0] if len(folders) == 1 else None)

    async def mkdir(actor, revision, value, key):
        # Single writer, isolated state. Gaia2 mkdir itself refuses duplicates.
        if actor != owner or value != "/Study-" + (await calendar(actor)).value:
            raise PermissionError
        if key in applied:
            return
        if (await drive(actor)).revision != revision:
            raise Conflict
        result = call("cloud-drive", "mkdir", "--path", value)
        if result["status"] != "success":
            raise RuntimeError("mkdir not confirmed")
        applied[key] = result["path"]

    async def plan(view):
        folder = "/Study-" + view["calendar"].value
        plans.append(folder)
        if len(plans) == 1:
            call("calendar", "delete-event", "--event-id", initial)
            meeting(16)
        return Change("drive", folder)

    async def sync():
        return await reconcile(
            owner, "study-materials", {"calendar": Resource(calendar), "drive": Resource(drive, mkdir)},
            plan, lambda v: v["drive"].value == "/Study-" + v["calendar"].value,
            permitted=lambda actor, name, op: actor == owner and (op == "read" or name == "drive"),
            timeout=60,
        )

    traces = [await sync(), await sync()]
    folders = call("cloud-drive", "ls", "--path", "/")
    if (traces != [("stale", "verified", "complete"), ("complete",)]
            or plans != ["/Study-20300701-1400", "/Study-20300701-1600"]
            or folders != list(applied.values()) or folders != plans[1:]):
        raise RuntimeError("unexpected drive state")
    return dict(gaia2_cli=version("gaia2-cli"), plans=plans, folders=folders, traces=traces, official=False)


if __name__ == "__main__":
    with TemporaryDirectory() as temp:
        print(json.dumps(asyncio.run(exercise(Path(temp)))))
