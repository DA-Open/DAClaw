"""Record a synthetic change in the official Gaia2 CLI without a model or a benchmark question."""
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory

from importlib.metadata import version


def record():
    with TemporaryDirectory() as tmp:
        binary = Path(sys.executable).parent / "calendar"
        (Path(tmp) / "events.jsonl").touch()

        def invoke(*args):
            return json.loads(subprocess.check_output(
                [str(binary), *args], env={"GAIA2_STATE_DIR": tmp, "HOME": tmp, "TZ": "UTC"},
                cwd=tmp, timeout=15,
            ))

        def add(hour):
            start = f"2030-07-01 {hour:02}:00:00"
            end = f"2030-07-01 {hour + 1:02}:00:00"
            return invoke("add-event", "--title", "Meeting", "--start-datetime", start,
                          "--end-datetime", end)["event_id"]

        def read(key):
            event = invoke("get-event", "--event-id", key)
            if event["event_id"] != key or event["title"] != "Meeting":
                raise ValueError("unexpected event")
            return datetime.fromtimestamp(event["start_datetime"], timezone.utc).strftime("%H:%M")

        original = add(14)
        before = read(original)
        if invoke("delete-event", "--event-id", original)["status"] != "success":
            raise ValueError("calendar update failed")
        current = add(16)
        samples = [before, read(current), read(current)]
        if samples != ["14:00", "16:00", "16:00"]:
            raise ValueError("calendar readback mismatch")
        return {"gaia2-cli": version("gaia2-cli"), "times_utc": samples}


if __name__ == "__main__":
    result = record()
    with Path("calendar-replay.json").open("x", encoding="utf8") as target:
        json.dump(result, target, indent=2)
    print(result)
