"""Live DV-Evolution environment. Runs only in the non-networked solver container."""
import base64
import json
import os
from pathlib import Path
import socket
import sys


def send(**data):
    print("DV_NATIVE:" + json.dumps(data), flush=True)


def saved_files(root):
    """Collect the two existing artifacts on terminal replies, including normal step exhaustion."""
    files = {}
    for filename in ("result.png", "result.csv"):
        p = root / filename
        if p.is_file() and not p.is_symlink() and 0 < p.stat().st_size <= 16*1024*1024:
            files[filename] = base64.b64encode(p.read_bytes()).decode()
    return files


class ActionClock:
    """DV-Evolution counts executed actions, with invalid responses counted per assistant turn."""

    def __init__(self):
        self.steps = self.invalid = self.repeats = self.missing = 0
        self.batch_valid = False
        self.previous = self.stop = None

    def rejected(self, *, more, empty):
        if not more:
            if not self.batch_valid:
                self.invalid += 1
                if self.invalid == 10:
                    if empty:
                        self.stop = "empty_tool_calls"
                    else:
                        self.steps += 1
                        self.invalid = 0
            self.batch_valid = False

    def executed(self, name, action, observation, *, more):
        self.steps += 1
        self.invalid = 0
        self.batch_valid = more
        key = str(action)
        self.repeats = self.repeats + 1 if self.previous == key else 1
        self.previous = key
        if name == "local_db_sql":
            self.missing = self.missing + 1 if "database file not found" in observation.lower() else 0
        elif name == "bash" and any(term in observation.lower() for term in ("sqlite", "database file")):
            self.missing = 0
        if self.missing >= 2:
            self.stop = "database_not_found"
        elif self.repeats >= 5:
            self.stop = "repeated_action"


def main():
    if (os.geteuid() != 65534 or not os.statvfs("/").f_flag & os.ST_RDONLY
            or sorted(n for _, n in socket.if_nameindex()) != ["lo"]
            or any(k.endswith(("_KEY", "_TOKEN")) for k in os.environ)
            or Path("/var/run/docker.sock").exists()):
        raise RuntimeError("DV solver isolation failure")
    from dvworld_agent_fcmode.envs.spider_agent import Spider_Agent_Env
    from dvworld_agent_fcmode.agent.action import LoadImage, Python
    from dvworld_agent_fcmode.agent.prompts import DV_EVOL_PROMPT
    from dvworld_agent_fcmode.agent.tools import SpiderToolset
    from official_dv_observation import read_figure

    root = Path("/tmp/workspace")
    cfg = json.loads(Path("/source/task.json").read_bytes())
    cfg["config"] = [{"type": "copy_all_subfiles", "parameters": {"dirs": ["/source/public"]}}]
    env = Spider_Agent_Env({"init_args": {"work_dir": "/workspace", "language": "en"}},
                           cfg, "/tmp/cache", str(root))
    tools = SpiderToolset(language="en", task_id=cfg["instance_id"], viz_lang="python")
    prompt = DV_EVOL_PROMPT["python"].format(work_dir="/workspace", max_steps=60, task=cfg["instruction"])
    send(kind="start", prompt=prompt, tools=tools.build_tools_param(), public=sorted(p.name for p in root.iterdir()))
    clock = ActionClock()
    probe = False
    def reply(**data):
        if data.get("stop") or data["kind"] == "finish" or clock.steps >= 60 or choice.get("last_request"):
            data["files"] = saved_files(root)
        send(steps=clock.steps, **data)

    while clock.steps < 60:
        line = sys.stdin.readline()
        if not line:
            return
        choice = json.loads(line)
        more = choice.get("more", False)
        if choice["name"] is None:
            clock.rejected(more=more, empty=True)
            reply(kind="invalid", stop=clock.stop,
                 observation="No valid action. Send exactly one native tool call.")
            if clock.stop:
                return
            continue
        action = tools.to_action({"function": {"name": choice["name"], "arguments": choice["args"]}})
        if action is None:
            clock.rejected(more=more, empty=False)
            reply(kind="invalid", observation=(
                "Invalid tool call or missing arguments. "
                "Please resend a valid tool call with complete JSON arguments and no truncation."))
            continue
        if choice["name"] == "finish" and not probe:
            clock.executed("finish", action, "", more=more)
            reply(kind="invalid", stop=clock.stop, observation=(
                "Blocked Terminate because no database analysis has been performed yet. "
                "Run local_db_sql or a bash step that queries the database before finish."))
            if clock.stop:
                return
            continue
        if isinstance(action, LoadImage):
            path = Path(action.file_path)
            if path.is_absolute():
                path = path.relative_to("/workspace")
                # load_image_action does not map /workspace to the native mount.
                # Pass its equivalent relative filename, as for Python reads.
                action = LoadImage(file_path=str(path))
            target = root / path
            if not target.resolve().is_relative_to(root) or target.is_symlink():
                raise ValueError("External image requested")
            if target.is_file() and target.suffix.lower() == ".png":
                def read_step(item):
                    observed, done = env.step(item)
                    name = "load_image" if isinstance(item, LoadImage) else "python"
                    clock.executed(name, item, observed, more=more)
                    if clock.stop:
                        reply(kind="stopped", stop=clock.stop)
                        raise SystemExit(0)
                    return observed, done

                image = read_figure(read_step, LoadImage, Python, filename=str(path), available=60-clock.steps,
                                    allow_incomplete=clock.steps > 0)
                probe |= len(image["observations"]) > 1
                kind = "image" if "image" in image else "image_incomplete"
                reply(kind=kind, path=str(path), repeated=clock.repeats > 1, **image)
                continue
        observation, done = env.step(action)
        probe |= choice["name"] in ("python", "local_db_sql") or (
            choice["name"] == "bash" and "sqlite" in action.code.lower())
        clock.executed(choice["name"], action, observation, more=more)
        if clock.stop:
            reply(kind="stopped", observation=observation, stop=clock.stop)
            return
        if done:
            reply(kind="finish", observation=observation)
            return
        reply(kind="observation", observation=observation, repeated=clock.repeats > 1)


if __name__ == "__main__":
    main()
