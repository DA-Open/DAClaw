"""Drive a schedule with a controlled source, simulated time and real Dara notice storage."""
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json

from harness.personal.web_page import PageSnapshot
from harness.runtime.models import ScriptedModelAdapter

from .session import product_session

SOURCE = "https://example.org/calendar"
ENDPOINT = "/me/scheduled-tasks"


class OfflineProfiles:
    async def adapter_for(self, actor, profile_id=None):
        return ScriptedModelAdapter()


def samples(root):
    path = root / "gaia2" / "calendar-replay.json"
    if not path.exists():
        return "built-in", ["14:00", "16:00", "16:00"]
    if path.resolve() != path or path.stat().st_size > 512:
        raise ValueError("unexpected calendar source")
    replay = json.loads(path.read_bytes())
    times = replay["times_utc"]
    if replay["gaia2-cli"] != "0.1.0" or times != ["14:00", "16:00", "16:00"]:
        raise ValueError("unexpected calendar recording")
    return "gaia2-cli-replay", times


async def exercise(root, source, *, transform=None):
    now = datetime(2030, 7, 1, 0, 10, tzinfo=timezone.utc)
    reads = []

    async def calendar(url):
        if url != SOURCE:
            raise ValueError("unexpected source")
        reads.append(now.isoformat())
        return PageSnapshot("组会日程", text, sha256(text.encode()).hexdigest())

    async with product_session(root, ScriptedModelAdapter(), clock=lambda: now) as (system, api, routes):
        runner = system.scheduler.scheduled_tasks
        runner.reader = calendar
        runner.models = OfflineProfiles()
        cid = (await api.get("/conversations/dara")).raise_for_status().json()["id"]
        task = (await api.post(ENDPOINT, json={
            "name": "组会日程", "instruction": f"检查 {SOURCE} 的日程变更",
            "kind": "web_change", "source": {"url": SOURCE},
            "schedule": {"kind": "interval", "timezone": "Asia/Shanghai", "interval_minutes": 15},
            "delivery": {"web": True, "feishu": False},
        })).raise_for_status().json()
        counts = []
        origin, times = samples(source)
        for index, stamp in enumerate(times):
            if transform is not None:
                stamp = await transform(index, stamp)
            text = f"组会 {stamp} UTC"
            await system.scheduler.tick()
            timeline = (await api.get(f"/conversations/{cid}/messages")).raise_for_status().json()
            notices = [item for item in timeline["items"] if item["kind"] == "reminder"]
            counts.append(len(notices))
            now += timedelta(seconds=901)
        route = f"{ENDPOINT}/{task['id']}/runs"
        history = (await api.get(route)).raise_for_status().json()["items"]
        notice, = notices
        detail = (await api.get(f"/conversations/{cid}/reminders/{notice['id']}")).raise_for_status().json()
        pause = None
        if transform is not None:
            paused = (await api.patch(f"{ENDPOINT}/{task['id']}", json={"paused": True})).raise_for_status().json()
            current, = (await api.get(ENDPOINT)).raise_for_status().json()["items"]
            pause = [paused["status"], current["status"]] if paused["id"] == current["id"] == task["id"] else None
        return {"product_routes": routes, "visible_summary": detail["decision"]["summary"], "pause": pause,
                "calendar": origin, "samples": times, "reads": reads, "counts": counts, "runs": list(reversed(history)),
                "notices": [notice["id"] for notice in notices]}


def check(state):
    runs = state["runs"]
    if [row["status"] for row in runs] != ["baseline", "changed", "unchanged"]:
        return False
    changed = runs[1]
    return (len(set(state["reads"])) == 3 and state["counts"] == [0, 1, 1]
            and state["notices"] == [changed["message_id"]] and "16:00" in changed["summary"]
            and state["visible_summary"] == changed["summary"]
            and changed["delivery"] == {"web": "recorded", "feishu": "not_requested"})
