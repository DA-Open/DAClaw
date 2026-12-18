"""Static release inventory. Run from any directory with Python 3.10+."""
import ast
from collections import Counter
from pathlib import Path
import re
import sys

ROOT = Path(sys.argv[1]) if __name__ == "__main__" and len(sys.argv) == 2 else Path(__file__).resolve().parents[2]
WEB = ROOT / "web/src/workspace"
INVENTORY = ROOT / "packaging/release/api-surfaces.txt"


def contracts():
    for folder in ("src/harness/api", "scripts/harness"):
        for path in sorted((ROOT / folder).rglob("*.py")):
            tree = ast.parse(path.read_text("utf-8-sig"))
            module = path.relative_to(ROOT / folder).with_suffix("").as_posix()
            for fn in ast.walk(tree):
                if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    continue
                for dec in fn.decorator_list:
                    if not isinstance(dec, ast.Call) or not isinstance(dec.func, ast.Attribute):
                        continue
                    if dec.func.attr in {"get", "post", "patch", "put", "delete", "api_route", "websocket"}:
                        route = dec.args[0] if dec.args else next(k.value for k in dec.keywords if k.arg == "path")
                        yield f"{module} {dec.func.attr.upper()} {ast.unparse(route)}"


def capabilities():
    for name, key in (("src/harness/api/dialogue.py", "result"), ("scripts/harness/remote_folder_bridge.py", "payload")):
        tree = ast.parse((ROOT / name).read_text("utf-8-sig"))
        if key == "payload":
            tree = next(n for n in ast.walk(tree) if isinstance(n, ast.AsyncFunctionDef) and n.name == "proxy")
        else:
            tree = next(n for n in ast.walk(tree) if isinstance(n, ast.AsyncFunctionDef) and n.name == "skills_catalog")
        for n in ast.walk(tree):
            if isinstance(n, ast.Assign):
                for target in n.targets:
                    if (isinstance(target, ast.Subscript) and isinstance(target.value, ast.Name)
                            and target.value.id == key and isinstance(target.slice, ast.Constant)):
                        yield target.slice.value


def check():
    expected = Counter()
    for line in INVENTORY.read_text("utf-8").splitlines():
        if not line or line.startswith("#"):
            continue
        surface, entry = line.split(" ", 1)
        if surface not in {"personal", "desktop", "device", "operator", "service", "research"}:
            raise ValueError(f"Unknown surface: {line}")
        expected[entry] += 1
    actual = Counter(contracts())
    problems = [f"Assign a surface and review UI: {key}" for key in actual - expected]
    problems += [f"Remove stale contract: {key}" for key in expected - actual]
    # Check consumer code, not just declarations in the capabilities decoder.
    ui = "\n".join(p.read_text("utf-8") for p in WEB.glob("*.tsx"))
    decoder = (WEB / "harnessCapabilities.ts").read_text("utf-8")
    for flag in sorted(set(capabilities())):
        if flag == "foreground_tables":
            tokens = ("foregroundUploads", "foregroundVersions")
        elif flag == "project_report_updates":
            tokens = ("report_updates_available", "ReportInputUpdates")
        else:
            tokens = (flag,)
        if flag not in {"project_report_updates", "feishu_chat_sends"} and flag not in decoder:
            problems.append(f"Missing capability decoder: {flag}")
        for token in tokens:
            if not re.search(r"\b" + re.escape(token) + r"\b", ui):
                problems.append(f"Missing workspace consumer: {flag} -> {token}")
    if problems:
        raise SystemExit("\n".join(problems))
    print(f"Classified {sum(actual.values())} routes and checked {len(set(capabilities()))} feature flags.")


if __name__ == "__main__":
    check()
