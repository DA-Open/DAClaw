"""Run one deployed parser operation and report its cgroup memory peak."""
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
    try:
        value = Path("/sys/fs/cgroup/memory.peak").read_text(encoding="ascii").strip()
    except FileNotFoundError:
        return
    print(f"parser-memory-peak-bytes={value}", file=sys.stderr)


if __name__ == "__main__":
    main()
