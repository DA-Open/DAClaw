"""Run pinned Gaia2-CLI offline controls on Linux without a model or a container image."""

import argparse
import json
import math
import os
from pathlib import Path
import re
import subprocess
import sys

if __package__:
    from .gaia2_native_data import CLOCK_SHA, DATA_REVISION, MAX_DIAGNOSTIC_CALLS, PARTITIONS, SOURCE_COMMIT
    from .gaia2_native_data import dataset_path, public_ids, source_path, verify_hash
else:
    from gaia2_native_data import CLOCK_SHA, DATA_REVISION, MAX_DIAGNOSTIC_CALLS, PARTITIONS, SOURCE_COMMIT
    from gaia2_native_data import dataset_path, public_ids, source_path, verify_hash

_SCENARIO_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,99}")
_MODES = ("oracle", "reply-only")
_BWRAP = "/usr/bin/bwrap"


def list_tasks(root, partition=None):
    """Read only the public scenario_id column of each verified Parquet file."""
    splits = PARTITIONS if partition is None else (partition,)
    return {split: public_ids(dataset_path(root, split)) for split in splits}


def _sandbox(data, source, clock, assets):
    venv = Path(sys.prefix).resolve()
    base = Path(sys.base_prefix).resolve()
    if venv == base or not (venv / "bin" / "gaia2-init").is_file():
        raise ValueError("run with the installed upstream Gaia2-CLI virtual environment")
    tools = Path(__file__).resolve().parent
    argv = [_BWRAP, "--unshare-all", "--die-with-parent", "--new-session", "--clearenv",
            "--proc", "/proc", "--dev", "/dev", "--dir", "/dev/shm", "--tmpfs", "/tmp",
            "--dir", "/home/run", "--chdir", "/tmp"]
    mounts = [(Path(system), system) for system in ("/usr", "/bin", "/lib", "/lib64") if Path(system).exists()]
    mounts += [(base, str(base)), (venv, str(venv)), (data, "/input.parquet"),
               (source, "/upstream"), (clock, "/faketime.so.1")]
    python = venv / "bin" / "python"
    if python.is_symlink():
        target = python.readlink()
        # uv virtual environments may link through a separate stable Python alias.
        alias = target.parent.parent
        if target.is_absolute() and alias != base and alias.resolve() == base:
            mounts.append((base, str(alias)))
    mounts += [(tools / name, "/native/" + name)
               for name in ("gaia2_native_worker.py", "gaia2_native_data.py")]
    if assets is not None:
        mounts.append((assets, "/assets"))
    for path, target in mounts:
        argv.extend(("--ro-bind", str(path), target))
    env = {"PATH": f"{venv}/bin:/usr/bin:/bin", "HOME": "/home/run", "LANG": "C.UTF-8", "TZ": "UTC",
           "PYTHONPATH": "/upstream/cli:/upstream/core", "PYTHONNOUSERSITE": "1", "PYTHON_DOTENV_DISABLED": "1",
           "PYTHONDONTWRITEBYTECODE": "1", "PYTHONPYCACHEPREFIX": "/tmp/pycache"}
    for key, value in env.items():
        argv.extend(("--setenv", key, value))
    argv.extend(("--", str(python), "/native/gaia2_native_worker.py"))
    return argv


def _ungraded(reason):
    return {"status": "ungraded", "graded": False, "passed": None, "reason": reason}


def run(root, partition, scenario_id, clock, *, mode="oracle", time_speed=1.0, timeout=180, assets=None):
    """Run a single isolated upstream replay/control and return structured evidence only."""
    if not isinstance(scenario_id, str) or not _SCENARIO_ID.fullmatch(scenario_id):
        raise ValueError("invalid Gaia2-CLI scenario ID")
    if mode not in _MODES:
        raise ValueError("unsupported Gaia2-CLI control mode")
    if not math.isfinite(time_speed) or not 0.25 <= time_speed <= 20:
        raise ValueError("time speed must be between 0.25 and 20")
    if not math.isfinite(timeout) or not 15 <= timeout <= 900:
        raise ValueError("timeout must be between 15 and 900 seconds")
    if not sys.platform.startswith("linux") or not Path(_BWRAP).is_file():
        raise ValueError("Gaia2 native controls require Linux/WSL and bubblewrap")
    clock = Path(clock).resolve(strict=True)
    verify_hash(clock, CLOCK_SHA)
    if assets is not None:
        assets = Path(assets).resolve(strict=True)
        if not assets.is_dir():
            raise ValueError("filesystem backing assets must be a directory")
    data = dataset_path(root, partition)
    source = source_path(root)
    args = [*_sandbox(data.resolve(), source, clock, assets), scenario_id, mode, str(time_speed)]
    try:
        process = subprocess.run(args, env={"PATH": "/usr/bin:/bin"}, stdin=subprocess.DEVNULL,
                                 stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=timeout,
                                 check=False, text=True, encoding="utf-8")
        if process.returncode:
            outcome = _ungraded("offline runner could not start or complete")
        else:
            outcome = json.loads(process.stdout)
    except subprocess.TimeoutExpired:
        outcome = _ungraded("offline runner timed out")
    except (OSError, UnicodeError, ValueError):
        outcome = _ungraded("offline runner did not return a valid receipt")
    return {**outcome, "partition": partition, "scenario_id": scenario_id, "mode": mode,
            "source_commit": SOURCE_COMMIT, "dataset_revision": DATA_REVISION, "time_speed": time_speed,
            "model_calls": 0, "leaderboard": False}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", required=True, type=Path)
    commands = parser.add_subparsers(dest="action", required=True)
    listing = commands.add_parser("list")
    listing.add_argument("--partition", choices=PARTITIONS)
    probe = commands.add_parser("run")
    probe.add_argument("--partition", choices=PARTITIONS, required=True)
    probe.add_argument("--scenario", required=True)
    probe.add_argument("--clock-library", type=Path, required=True)
    probe.add_argument("--assets", type=Path)
    probe.add_argument("--mode", choices=_MODES, default="oracle")
    probe.add_argument("--time-speed", type=float, default=1)
    probe.add_argument("--timeout", type=float, default=180)
    probe.add_argument("--output", type=Path)
    serve = commands.add_parser("serve")
    serve.add_argument("--partition", choices=PARTITIONS, required=True)
    serve.add_argument("--scenario", required=True)
    serve.add_argument("--clock-library", type=Path, required=True)
    serve.add_argument("--assets", type=Path)
    serve.add_argument("--diagnostic-judge", action="store_true")
    serve.add_argument("--max-steps", type=int, default=10, choices=range(1, MAX_DIAGNOSTIC_CALLS + 1))
    args = parser.parse_args()
    if args.action == "list":
        print(json.dumps(list_tasks(args.root, args.partition), indent=2))
        return
    if args.action == "serve":
        if not _SCENARIO_ID.fullmatch(args.scenario):
            parser.error("invalid scenario ID")
        clock = args.clock_library.resolve(strict=True)
        verify_hash(clock, CLOCK_SHA)
        data = dataset_path(args.root, args.partition).resolve()
        source = source_path(args.root)
        assets = args.assets.resolve(strict=True) if args.assets else None
        argv = [*_sandbox(data, source, clock, assets), args.scenario, "agent", "1", str(args.max_steps)]
        if args.diagnostic_judge:
            argv.append("diagnostic-judge")
        os.execve(argv[0], argv, {"PATH": "/usr/bin:/bin"})
    if args.output and (args.output.exists() or args.output.is_symlink()):
        parser.error("use a fresh receipt path")
    receipt = run(args.root, args.partition, args.scenario, args.clock_library, mode=args.mode,
                  time_speed=args.time_speed, timeout=args.timeout, assets=args.assets)
    text = json.dumps(receipt, indent=2) + "\n"
    if args.output:
        with args.output.open("x", encoding="utf-8") as stream:
            stream.write(text)
    print(text, end="")


if __name__ == "__main__":
    main()
