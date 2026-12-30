"""Run native data graders offline with no writable host mounts."""
import os
from pathlib import Path
import subprocess
from uuid import uuid4

from .isolated_datasci import _IMAGE

PYTHON = "/opt/harness/.venv/bin/python"


def _mount(folder: Path, target: str) -> str:
    path = folder.resolve(strict=True)
    if "," in str(path) or not path.is_dir():
        raise ValueError("Expected a local directory")
    source = ("/mnt/" + path.drive[0].lower() + path.as_posix()[2:]
              if os.name == "nt" else str(path))
    return f"type=bind,src={source},dst=/{target},readonly"


def isolated_command(source, dependencies, script):
    """Only pass reviewed shell commands. Stage untrusted submissions as files or stdin."""
    docker = (["wsl.exe", "-d", "Ubuntu-22.04", "--exec", "docker"]
              if os.name == "nt" else ["docker"])
    name = "dara-native-" + uuid4().hex
    cmd = docker + ["run", "--name", name, "--rm", "--pull=never", "-i", "--network=none", "--read-only",
                    "--cap-drop=ALL", "--security-opt=no-new-privileges", "--pids-limit=64", "--memory=2g",
                    "--cpus=2", "--log-driver=none", "--user=65534:65534", "--workdir=/tmp",
                    "--tmpfs=/tmp:rw,nosuid,nodev,noexec,size=768m", "--env=OPENBLAS_NUM_THREADS=1",
                    "--env=PYTHONDONTWRITEBYTECODE=1", "--env=HOME=/tmp", "--env=PYTHONPATH=/deps",
                    "--mount", _mount(source, "source"), "--mount", _mount(dependencies, "deps"),
                    "--entrypoint=/bin/bash", _IMAGE, "-euc", script]
    return docker, name, cmd


def isolated(source, dependencies, script, *, seconds=125, payload=None):
    docker, name, cmd = isolated_command(source, dependencies, script)
    try:
        result = subprocess.run(cmd, input=payload, capture_output=True, timeout=seconds)
    except subprocess.TimeoutExpired:
        subprocess.run(docker + ["rm", "-f", name], capture_output=True, timeout=15)
        raise
    output = result.stdout.decode("utf-8", "replace") + result.stderr.decode("utf-8", "replace")
    if result.returncode:
        raise RuntimeError(f"Native evaluator exited {result.returncode}\n{output[-2400:]}")
    return output
