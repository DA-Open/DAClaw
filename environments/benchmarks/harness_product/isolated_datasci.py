"""Opt-in offline execution of the existing, pinned DataSciBench component grader."""
import ast
import json
import os
import subprocess
from hashlib import sha256
from pathlib import Path
from uuid import uuid4

from . import native_data_components as components

_IMAGE = "sha256:24ef6039a85290aae6d144b453b4cd8a668499b353097d4cd3bfdec1eda03728"
RUNTIME_ENV = "DARA_EVAL_DATASCI_RUNTIME"
_RUNTIME = "wsl-ubuntu-docker"
# Transfer only the reviewed grading module and the single test case via stdin.
_EXECUTE = """import hashlib,json,os,sys
payload = sys.stdin.buffer.read()
grader, case, metric, answer = json.loads(payload)
# Reserve the original output for one result. Discard even buffered/native writes without capturing them.
verdict = os.fdopen(os.dup(1), "w", encoding="ascii")
with open(os.devnull, "wb") as sink:
    os.dup2(sink.fileno(), 1)
scope = {"__name__": "isolated_components"}
exec(compile(grader, "native_data_components.py", "exec"), scope)
reference = scope["_reference_checks"](metric)
result = scope["_measure_function"](metric, answer)
result["reference"] = reference
result["input_sha256"] = hashlib.sha256(payload).hexdigest()
print(json.dumps(result, allow_nan=False), file=verdict, flush=True)
"""


def _declarations(case, metric):
    """Extract identities from the pinned source without loading its executable definitions."""
    spec = components.DATA_SCI_CASES[case]
    tests, = (node for node in ast.parse(metric["testcase"]).body
              if isinstance(node, ast.ClassDef) and node.name == "TestCases")
    names = [f"TestCases.{node.name}" for node in tests.body
             if isinstance(node, ast.FunctionDef) and node.name.startswith("test")]
    metrics = [entry["metric"] for entry in metric["TMC-list"]]
    if (len(set(names)) != len(names) or len(names) != spec["tests"]
            or any(not isinstance(m, str) or not m.strip() for m in metrics)
            or len(set(metrics)) != len(metrics) or len(metrics) != spec["metrics"]):
        raise ValueError("unexpected DataSciBench declarations")
    return sorted(names), sorted(metrics)


def _verdict(report, *, expected=None):
    if not isinstance(report, dict) or type(report.get("upstream_metric_executed")) is not bool:
        raise ValueError("invalid DataSciBench result")
    if not report["upstream_metric_executed"]:
        return None
    # Only old standalone component records lack identities. score always supplies the contract.
    if expected is None:
        legacy = components.DATA_SCI_CASES[components.DATA_SCI_CASE]
        n, m = legacy["tests"], legacy["metrics"]
    else:
        n, m = map(len, expected)
    metrics = report.get("metrics")
    counts = [report.get("test_failures"), report.get("test_errors")]
    if (type(report.get("tests")) is not int or report["tests"] != n
            or not isinstance(metrics, list) or len(metrics) != m
            or any(not isinstance(row, dict) or type(row.get("passed")) is not bool for row in metrics)
            or any(type(value) is not int or value < 0 for value in counts) or sum(counts) > n):
        raise ValueError("incomplete DataSciBench component result")
    other = [report.get(key, 0 if expected is None else None)
             for key in ("test_skipped", "expected_failures", "unexpected_successes")]
    if any(type(value) is not int or value != 0 for value in other):
        raise ValueError("unexpected DataSciBench test outcome")
    if expected is not None:
        ids = report.get("test_ids")
        labels = [row.get("metric") for row in metrics]
        if (not isinstance(ids, list) or len(ids) != n or not all(isinstance(x, str) for x in ids + labels)
                or (sorted(ids), sorted(labels)) != expected):
            raise ValueError("unbound or incomplete DataSciBench checks")
    return not any(counts) and all(row["passed"] for row in metrics)


def wsl_launcher(environ):
    """Check the launcher without starting WSL, Docker or the pinned image."""
    if os.name != "nt" or environ.get(RUNTIME_ENV) != _RUNTIME:
        return None
    system = Path(environ.get("SYSTEMROOT", ""))
    launcher = system / "System32/wsl.exe"
    return launcher if system.is_absolute() and launcher.is_file() else None


def score(folder, case, evidence, *, metrics=None):
    def ungraded(reason):
        # Report finite, local reason codes only. Never forward candidate output or tracebacks.
        if metrics is not None:
            metrics["function_issue"] = reason
        return None

    launcher = wsl_launcher(os.environ)
    if launcher is None:
        return ungraded("environment")
    if (not isinstance(evidence, dict) or evidence.get("task_id") != case or evidence.get("verified") is not True
            or evidence.get("dataset", "datascibench") != "datascibench"
            or evidence.get("reply_status") != "succeeded" or not isinstance(evidence.get("question_sha256"), str)
            or not isinstance(evidence.get("answer"), str) or not evidence["answer"].strip()):
        raise ValueError("unbound function")
    if len(evidence["answer"]) > 32000:
        return ungraded("size")
    metric = components._datasci_metric(folder, case, question_sha256=evidence["question_sha256"])
    expected = _declarations(case, metric)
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
    payload = json.dumps([grader, case, metric, evidence["answer"]]).encode()
    try:
        proc = subprocess.run(command + flags, env=env, input=payload, check=False,
                              stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=30)
    except subprocess.TimeoutExpired:
        subprocess.run(command + ["rm", "-f", name], env=env, timeout=10, capture_output=True, check=False)
        return ungraded("timeout")
    if proc.returncode or len(proc.stdout) > 65536:
        return ungraded("timeout" if proc.returncode == 124 else "runner")
    report = json.loads(proc.stdout)
    if not isinstance(report, dict) or report.get("input_sha256") != sha256(payload).hexdigest():
        raise ValueError("unbound DataSciBench result")
    result = _verdict(report, expected=expected)
    if "reference" in report:
        reference = _verdict(report["reference"], expected=expected)
        if metrics is not None:
            metrics["reference_passed"] = reference
            if reference is False:
                metrics["reference_issue"] = "inconsistent_contract"
                metrics["reference_tests_failed"] = sum(report["reference"][key] for key in (
                    "test_errors", "test_failures"))
        # Keep the original submission verdict and denominator intact.
    if result is not None:
        return result
    if "candidate_execution_error" in report:
        return ungraded("execution")
    return ungraded("syntax" if "error" in report else "runner")
