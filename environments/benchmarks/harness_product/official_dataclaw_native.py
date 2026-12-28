"""DataClawBench public programming tasks with the original Linux image and a private workspace."""
import argparse
import asyncio
from functools import partial
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
from tempfile import TemporaryDirectory
from uuid import uuid4

from . import native_data_components as components
from .official_data_sandbox import _mount
from .official_dataclaw_delivery import _SCRIPT, PYTHON, deliver, execute
from .official_dataclawbench import CASES, prepare
from .official_dataclaw_recovery import SOURCE_TAG, attest, select

TAG = "dara-dataclaw-release-1224:0.1.0"
RELEASE_SHA256 = "d9210f2516bb2f99fcd64bd897b6017e25c9a07818657a0da5f3b0ecf6c493aa"
DOCKER = (["wsl.exe", "-d", "Ubuntu-22.04", "--exec", "docker"] if os.name == "nt" else ["docker"])
SECURITY = ["--network=none", "--read-only", "--cap-drop=ALL", "--security-opt=no-new-privileges",
            "--pids-limit=128", "--memory=3g", "--cpus=2", "--log-driver=none", "--pull=never",
            "--tmpfs=/tmp:rw,nosuid,nodev,noexec,size=256m",
            "--tmpfs=/tmp_workspace:rw,nosuid,nodev,noexec,size=512m,mode=1777"]


def openclaw_security():
    """Allow upstream docker cp into disposable tmpfs volumes while keeping rootfs read-only."""
    flags = ["--rm", *(flag for flag in SECURITY if not flag.startswith("--tmpfs="))]
    for path, size, mode in (("/tmp", 256, "1777"), ("/tmp_workspace", 512, "1777"), ("/root", 512, "0700")):
        flags += ["--mount", f"type=volume,target={path},volume-nocopy,volume-driver=local,"
                  "volume-opt=type=tmpfs,volume-opt=device=tmpfs,"
                  f'"volume-opt=o=size={size}m,mode={mode},nosuid,nodev,noexec"']
    return flags


SCRIPT = _SCRIPT.replace("cd /source", "cp -R /source/database /tmp_workspace/\ncd /tmp_workspace").replace(
    PYTHON, "/usr/bin/python3")
PUBLIC_CHECK = """import pathlib, json, hashlib, os, sys
root = pathlib.Path.cwd()
data = {str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in root.rglob('*') if p.is_file()}
status = dict(line.split(':', 1) for line in pathlib.Path('/proc/self/status').read_text().splitlines())
safe = dict(no_new_privileges=status['NoNewPrivs'].strip() == '1',
            no_capabilities=int(status['CapEff'].strip(), 16) == 0,
            root_readonly=bool(os.statvfs('/').f_flag & os.ST_RDONLY),
            source_readonly=bool(os.statvfs('/source').f_flag & os.ST_RDONLY),
            no_host_socket=not pathlib.Path('/var/run/docker.sock').exists(),
            no_credentials=not any(k.endswith(('_KEY','_TOKEN','_SECRET','_PASSWORD')) for k in os.environ))
print(json.dumps(dict(workdir=str(root), python=sys.version.split()[0], files=data, uid=os.getuid(),
                      isolation=safe, interfaces=sorted(os.listdir('/sys/class/net')))))"""


def pinned_image(tag=TAG):
    result = subprocess.run(DOCKER + ["image", "inspect", tag], capture_output=True, timeout=90)
    if result.returncode:
        if b"no such image" in result.stderr.lower() or b"no such object" in result.stderr.lower():
            return None
        raise RuntimeError("Docker unavailable; do not start a model task")
    image, = json.loads(result.stdout)
    if (not re.fullmatch("sha256:[a-f0-9]{64}", image["Id"]) or
            "OPENCLAW_VERSION=2026.3.24" not in image["Config"]["Env"]):
        raise ValueError("Unexpected DataClaw image")
    version = subprocess.check_output(DOCKER + ["run", "--rm", *SECURITY, "--tmpfs=/root:rw,nosuid,nodev,noexec,size=256m", image["Id"],
                                      "openclaw", "--version"], timeout=120)
    if b"2026.3.24" not in version:
        raise ValueError("OpenClaw release mismatch")
    return image["Id"]


def sandbox(root, code, timeout, *, image):
    tag = "dara-dataclaw-" + uuid4().hex
    args = DOCKER + ["run", "--rm", "--name", tag, "-i", *SECURITY, "--user=65534:65534",
                    "--env=HOME=/tmp", "--mount", _mount(root, "source"), image, "/bin/bash", "-euc", SCRIPT]
    try:
        result = subprocess.run(args, input=code, capture_output=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        subprocess.run(DOCKER + ["rm", "-f", tag], capture_output=True, timeout=45)
        raise
    if result.returncode:
        raise RuntimeError(f"DataClaw workspace failed before delivery ({result.returncode})")
    return result.stdout.decode("utf-8", "replace")


def run(bank, out, live, *, prior=None, source_build=None, keep_public=False):
    if source_build and not prior:
        raise ValueError("Source recovery requires original submission receipts")
    out.mkdir(parents=True, exist_ok=False)
    with components._checked_archive(bank, "dataclawbench") as archive:
        dockerfile = components._archive_member(archive, "Dockerfile")
    report = dict(tag=TAG, dockerfile_sha256=sha256(dockerfile).hexdigest(), expected=CASES,
                  live=live, items={}, judged=False, max_solver_requests=9)
    path = out / "report.json"
    with TemporaryDirectory(dir=out) as tmp:
        root = Path(tmp)
        cases = CASES
        if prior:
            previous = json.loads((prior / "visible.json").read_bytes())
            cases, audit = select(prior, previous)
            report.update(expected=cases, prior=audit, max_solver_requests=3)
        prompts, sources = prepare(bank, root, cases=cases)
        if prior and prompts != {key: previous[key] for key in cases}:
            raise ValueError("Public task or inputs differ from the original attempt")
        for key, value in prompts.items():
            value = value.replace("with these files in the working directory.",
                                  "in /tmp_workspace with Python 3 standard library only.")
            if len(value) >= 7600 or re.search(r"rubric|qa_gold|expected behavior|checkpoint", value, re.I):
                raise ValueError("Unexpected public prompt")
            prompts[key] = value
        (out / "visible.json").write_text(json.dumps(prompts, ensure_ascii=False, indent=2), encoding="utf-8")
        report["workspace_sha256"] = sources
        report["input_bytes"] = sum((root / name).stat().st_size for name in sources)
        report["tag"] = SOURCE_TAG if source_build else TAG
        report["image"] = pinned_image(report["tag"])
        if source_build:
            report["source"] = attest(source_build, dockerfile, report["image"], DOCKER, SECURITY)
        path.write_text(json.dumps(report, indent=2), encoding="utf-8")
        if not report["image"]:
            if live:
                raise ValueError("Pinned DataClaw image unavailable")
            return report
        if not source_build:
            receipt = json.loads((out.parent / "loaded-release.json").read_bytes())
            if receipt["image"] != report["image"] or receipt["sha256"] != RELEASE_SHA256:
                raise ValueError("The image is not bound to the upstream release")
            report["release_sha256"] = RELEASE_SHA256
        runner = partial(sandbox, image=report["image"])
        reply = "\x60\x60\x60python\n" + PUBLIC_CHECK + "\n\x60\x60\x60"
        probe = json.loads(execute(root, reply, 180, sandbox=runner)["answer"])
        if (not probe["isolation"] or not all(probe["isolation"].values()) or probe["files"] != sources
                or probe["interfaces"] != ["lo"] or probe["uid"] != 65534
                or probe["workdir"] != "/tmp_workspace" or not probe["python"].startswith("3.10.")):
            raise ValueError("Official workspace or isolation mismatch")
        report["workspace"] = probe
        path.write_text(json.dumps(report, indent=2), encoding="utf-8")
        if live or keep_public:
            shutil.copytree(root, out / "public-workspace")
        if live:
            for key in cases:
                if prior:
                    (out.parent / ("attempt-" + key)).touch(exist_ok=False)
                task = deliver(key, prompts[key], root, out / key, sandbox=runner)
                try:
                    result = asyncio.run(asyncio.wait_for(task, timeout=1200))
                except (TimeoutError, subprocess.TimeoutExpired):
                    result = {"id": key, "status": "timeout", "complete_trace": False}
                report["items"][key] = result
                path.write_text(json.dumps(report, indent=2), encoding="utf-8")
        return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("check", "solve"))
    parser.add_argument("--bank", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--source-build", type=Path)
    parser.add_argument("--prior", type=Path)
    parser.add_argument("--keep-public", action="store_true", help="Retain only public input files for isolated preflight")
    args = parser.parse_args()
    result = run(args.bank.resolve(), args.out.resolve(), args.action == "solve",
                 prior=args.prior, source_build=args.source_build, keep_public=args.keep_public)
    print("image", result["image"], "files", len(result["workspace_sha256"]), "attempted", len(result["items"]))
