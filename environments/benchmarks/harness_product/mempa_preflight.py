"""Offline inspection of the pinned MemPABench interpreter, without a model or corpus."""

import argparse
import json
from pathlib import Path

from .personal_m2_mempa_roles import native_call


def inspect_roles(source):
    checks = native_call(source, "capabilities", {})
    menu = native_call(source, "ix_menu", {})
    settings = menu.get("settings")
    roles = checks.get("imports", {})
    problems = {}
    if checks.get("status") != "inspected" or not roles:
        problems["capabilities"] = checks.get("reason", "missing capabilities")
    for role, row in roles.items():
        if not row.get("available"):
            problems[role] = row.get("missing_module") or "import failed"
    if not isinstance(settings, dict) or len(settings) != 6 or not all(settings.values()):
        problems["ix_menu"] = menu.get("missing_module") or menu.get("reason", "invalid IX menu")
    return {"ready": not problems, "problems": problems, "imports": roles,
            "ix_attributes": sorted(settings) if isinstance(settings, dict) else []}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, required=True)
    args = parser.parse_args()
    try:
        report = inspect_roles(args.source)
    except (OSError, ValueError) as error:
        parser.error(str(error))
    print(json.dumps(report, ensure_ascii=False))
    return 0 if report["ready"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
