"""Dara as a Harbor external agent. Commands run only inside the native SSB sandbox."""
import asyncio
from hashlib import sha256
import json
import os
from pathlib import Path
import shlex
import sys

from harbor.agents.base import BaseAgent

# SWE-agent/config/spreadsheet.yaml per_instance_call_limit. The external
# Worker also counts provider retries against this same request ceiling.
MAX_CALLS = 50


def command(action):
    if not isinstance(action, dict) or set(action) != {"name", "args"} or not isinstance(action["args"], dict):
        raise ValueError("expected one action")
    name, args = action["name"], action["args"]
    if name == "submit" and not args:
        return "submit"
    if name == "bash" and set(args) == {"command"} and isinstance(args["command"], str) and args["command"].strip():
        return shlex.join(["bash", "-c", args["command"]])
    if name == "view_xlsx" and set(args) == {"argv"} and isinstance(args["argv"], list) and args["argv"]:
        if all(isinstance(part, str) for part in args["argv"]):
            return shlex.join(["view_xlsx", *args["argv"]])
    raise ValueError("invalid SSB action")


def rejection(action):
    """Describe the expected public call shape, never echo rejected arguments."""
    name = action.get("name") if isinstance(action, dict) else None
    args = action.get("args") if isinstance(action, dict) else None
    if name == "bash":
        reason = "missing_command" if not isinstance(args, dict) or "command" not in args else (
            "extra_fields" if set(args) != {"command"} else "bad_command")
        return "bash_" + reason, "bash accepts only one field, command, a nonempty shell command string."
    if name == "view_xlsx":
        return "bad_argv", 'view_xlsx accepts only argv, an array of strings like ["input.xlsx", "list"].'
    if name == "submit":
        return "submit_fields", "submit takes an empty argument object."
    return "invalid_action", ("Send a single native call to bash (command string), view_xlsx "
                              "(argv array of strings), or submit (no fields).")


async def exchange(environment, instruction, process, trace):
    """Forward only the instruction and observations. The verifier has its own environment."""
    data = {"instruction": instruction}
    for _ in range(MAX_CALLS):
        process.stdin.write((json.dumps(data) + "\n").encode())
        await process.stdin.drain()
        line = await process.stdout.readline()
        if not line:
            raise RuntimeError("Dara stopped before submit")
        reply = json.loads(line)
        if reply.get("verified") is not True:
            trace.append({"action": "unverified", "worker": reply.get("turn", {})})
            raise RuntimeError("unverified Worker turn")
        action = reply["decision"]
        try:
            cmd = command(action)
        except ValueError:
            reason, hint = rejection(action)
            data = {"error": "No command ran. " + hint, "reason": reason}
            trace.append({"action": "invalid", "reason": reason, "worker": reply["turn"]})
            continue
        result = await environment.exec(command=cmd, cwd="/mnt/spreadsheet_data")
        data = dict(stdout=result.stdout or "", stderr=result.stderr or "", exit_code=result.return_code)
        trace.append(dict(action=action["name"], command_sha256=sha256(cmd.encode()).hexdigest(),
                          return_code=result.return_code, worker=reply["turn"],
                          output_sha256=sha256(json.dumps(data,sort_keys=True).encode()).hexdigest()))
        if cmd == "submit" and result.return_code == 0 and data["stdout"].strip() == "<<SWE_AGENT_SUBMISSION>>":
            return
    raise RuntimeError("Dara reached its call budget before submit")


class DaraSheetAgent(BaseAgent):
    @staticmethod
    def name():
        return "dara-ssb"

    def version(self):
        return "1"

    async def setup(self, environment):
        from ssb_docker import SSBDockerEnvironment
        if (not isinstance(environment, SSBDockerEnvironment) or environment._ssb_public
                or not environment._ssb_agent_env or environment.selected_image != "spreadsheetbench-v2:pinned"):
            raise RuntimeError("expected the pinned network-restricted agent environment")

    async def run(self, instruction, environment, context):
        await self.setup(environment)
        script = Path(__file__).with_name("sheet_worker.py")
        python = os.environ.get("DARA_SSB_PYTHON", sys.executable)
        if python.lower().endswith(".exe"):
            import subprocess
            script = subprocess.check_output(["wslpath", "-w", str(script.resolve())], text=True).strip()
        trace = []
        process = await asyncio.create_subprocess_exec(
            python, "-I", "-u", "-B", str(script), stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE, limit=1024*1024)
        try:
            await exchange(environment, instruction, process, trace)
        finally:
            process.stdin.close()
            try:
                await asyncio.wait_for(process.wait(), 10)
            except TimeoutError:
                process.kill()
                await process.wait()
            (self.logs_dir/"dara-tools.json").write_text(json.dumps(trace, indent=2))
