"""Opt-in offline execution of the existing, pinned DataSciBench component grader."""
import json
import os
from pathlib import Path
import subprocess
from uuid import uuid4

from . import native_data_components as components


_IMAGE = "sha256:24ef6039a85290aae6d144b453b4cd8a668499b353097d4cd3bfdec1eda03728"
RUNTIME_ENV = "DARA_EVAL_DATASCI_RUNTIME"
_RUNTIME = "wsl-ubuntu-docker"
# Transfer only the reviewed grading module and the single test case via stdin.
_EXECUTE = """import json,sys
grader, metric, answer = json.load(sys.stdin)
scope = {"__name__": "isolated_components"}
exec(compile(grader, "native_data_components.py", "exec"), scope)
print(json.dumps(scope["_measure_function"](metric, answer), allow_nan=False))
"""


def _verdict(report):
    if report.get("upstream_metric_executed") is not True:
        return None
    metrics = report["metrics"]
    counts = [report["test_failures"], report["test_errors"]]
    if (report["tests"] != 10 or len(metrics) != 2
            or any(type(row["passed"]) is not bool for row in metrics)
            or any(type(n) is not int or not 0 <= n <= 10 for n in counts)):
        raise ValueError("incomplete DataSciBench component result")
    return not any(counts) and all(row["passed"] for row in metrics)


def wsl_launcher(environ):
    """Check the launcher without starting WSL, Docker or the pinned image."""
    if os.name != "nt" or environ.get(RUNTIME_ENV) != _RUNTIME:
        return None
    system = Path(environ.get("SYSTEMROOT", ""))
    launcher = system / "System32/wsl.exe"
    return launcher if system.is_absolute() and launcher.is_file() else None


def score(folder, case, evidence):
    launcher = wsl_launcher(os.environ)
    if launcher is None:
        return None
    if evidence.get("task_id") != case or evidence.get("verified") is not True:
        raise ValueError("unbound function")
    if len(evidence["answer"]) > 32000:
        return None
    metric = components._datasci_metric(folder, case)
    grader = Path(components.__file__).read_text(encoding="utf-8")
    command = [str(launcher), "-d", "Ubuntu-22.04", "--exec", "docker"]
    name = "dara-unit-" + uuid4().hex
    flags = ["run", "-i", "--rm", "--name", name, "--pull=never", "--network=none", "--read-only",
             "--cap-drop=ALL", "--security-opt=no-new-privileges", "--pids-limit=24", "--memory=384m",
             "--cpus=1", "--log-driver=none", "--user=65534:65534", "--workdir=/tmp",
             "--env=OPENBLAS_NUM_THREADS=1", "--entrypoint=/bin/bash", _IMAGE,
             "-o", "pipefail", "-c", 'timeout -k 1 8 "$@" | head -c 65537', "run",
             "/opt/harness/.venv/bin/python", "-I", "-B", "-c", _EXECUTE]
    env = {k: os.environ[k] for k in ("SYSTEMROOT", "WINDIR", "PATH") if k in os.environ}
    payload = json.dumps([grader, metric, evidence["answer"]]).encode()
    try:
        proc = subprocess.run(command + flags, env=env, input=payload,
                              stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=30)
    except subprocess.TimeoutExpired:
        subprocess.run(command + ["rm", "-f", name], env=env, timeout=10, capture_output=True)
        return None
    if proc.returncode or len(proc.stdout) > 65536:
        return None
    return _verdict(json.loads(proc.stdout))
