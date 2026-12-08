"""Run one deployed parser operation and report its cgroup resource usage."""
from pathlib import Path
import runpy
import sys

MODULES = {
    "connect": "harness.tools.connectors.data_sql",
    "query": "harness.tools.connectors.data_sql",
    "profile": "harness.tools.profile_process",
    "transform": "harness.tools.transform_executor",
}


def main():
    runpy.run_module(MODULES[sys.argv[1]], run_name="__main__")
    cgroup = Path("/sys/fs/cgroup")
    try:
        value = (cgroup / "memory.peak").read_text(encoding="ascii").strip()
    except FileNotFoundError:
        pass
    else:
        print(f"parser-memory-peak-bytes={value}", file=sys.stderr)
    try:
        cpu = dict(line.split() for line in (cgroup / "cpu.stat").read_text(encoding="ascii").splitlines())
    except FileNotFoundError:
        return
    if "usage_usec" in cpu:
        print(f"parser-cpu-usage-usec={cpu['usage_usec']}", file=sys.stderr)


if __name__ == "__main__":
    main()
