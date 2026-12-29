"""Identify the missing DataClaw submission and bind the official source build to its Docker ID."""
from hashlib import sha256
import json
from pathlib import Path
import re
import subprocess

from .official_dataclawbench import CASES

SOURCE_TAG = "dara-dataclaw-native-1224:0.1.0"
DOCKERFILE = "c4a329d85a4e36f7c3051d36f2b18d41692337433a664fec939b41ddbb9aff68"
ORIGINAL = "feaec531d47fdfec87e7562dae68a88b382874d9516fbcda1fce2ef65565be7d"
SUBMISSIONS = (
    "8882c659d38838bdbaf9b7f7e8e03cf70901e562946b0ed354cc3572c2a808d3",
    "3e69d2740a932fd45a9ea58731d847019b4a3c89d4fd288d44d9dbecc9385310",
    "209a3856a779ae6be6024ca6325c755b775e8e34eab6eb596a8229baad43a928",
)


def _read(path, digest):
    body = path.read_bytes()
    if sha256(body).hexdigest() != digest:
        raise ValueError("Original DataClaw receipt changed")
    return json.loads(body)


def missing(row, status):
    return (status == {"submitted": False} and row.get("verified") is False and "answer" in row
            and row["answer"] is None and row["reply_status"] == "failed"
            and len(row["model_calls"]) == 1 and row["model_calls"][0].get("finish_reason") == "length")


def select(prior, prompts):
    results = _read(prior / "report.json", ORIGINAL)
    eligible = []
    audit = {}
    for key, digest in zip(CASES, SUBMISSIONS, strict=True):
        row = _read(prior / f"{key}.json", digest)
        if row["task_id"] != key or row["prompt_sha256"] != sha256(prompts[key].encode()).hexdigest():
            raise ValueError("Original task or input changed")
        status = results["items"][key]
        if missing(row, status):
            eligible.append(key)
        audit[key] = dict(verified=row["verified"], has_answer=bool(row["answer"]),
                          finish_reason=row["model_calls"][-1].get("finish_reason"),
                          execution_error=bool(status.get("execution_error")), eligible=key in eligible,
                          prior_sha256=digest)
    if len(eligible) != 1:
        raise ValueError("Require a unique absent submission")
    return tuple(eligible), audit


def attest(build: Path, source: bytes, image, docker, security):
    if source != (build / "image/Dockerfile").read_bytes() or sha256(source).hexdigest() != DOCKERFILE:
        raise ValueError("DataClaw Dockerfile differs from the official archive")
    log = (build / "build.log").read_text(encoding="utf-8", errors="replace")
    receipt = dict(kind="official_dockerfile", ready=False, dockerfile_sha256=DOCKERFILE)
    if not image:
        return receipt
    if (not re.fullmatch("sha256:[a-f0-9]{64}", image)
            or not re.search(r"(?:writing image|exporting config) " + re.escape(image), log)
            or "naming to docker.io/library/" + SOURCE_TAG not in log):
        raise ValueError("Completed Docker image not bound to build log")
    cmd = ["run", "--rm", *security, "--tmpfs=/root:rw,nosuid,nodev,noexec,size=256m",
           image, "/bin/bash", "-euc", "source /etc/os-release; echo $VERSION_ID; node -v; "
           "python3 -V; node -p \"require('$(npm root -g)/openclaw/package.json').version\""]
    versions = subprocess.check_output(docker + cmd, timeout=120, stderr=subprocess.PIPE).decode().splitlines()
    ubuntu, node, python, claw = versions
    if (ubuntu != "22.04" or not node.startswith("v22.") or not python.startswith("Python 3.10.")
            or claw != "2026.3.24"):
        raise ValueError("Docker runtime versions differ from official source")
    receipt.update(image=image, ubuntu=ubuntu, node=node, python=python, openclaw=claw, ready=True,
                   build_log_sha256=sha256((build / "build.log").read_bytes()).hexdigest())
    return receipt
