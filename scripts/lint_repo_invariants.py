#!/usr/bin/env python3
"""仓库架构与工程不变量机械化检查脚本。

将原分散在 AGENTS.md、CONTRIBUTING.md、src/harness/README.md 等文档中可机械判定的规则
转化为本机可执行的 lint 与测试门禁。
"""

from __future__ import annotations

import argparse
import ast
import os
import re
import sys
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass
from importlib.util import resolve_name
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent

# 遍历 Python 源码时跳过的目录
_SKIP_DIRS = {
    ".git",
    ".venv",
    "venv",
    ".pytest_cache",
    "__pycache__",
    "node_modules",
    "skills",
    "optional-skills",
    "website",
    "environments",
    "harness_artifacts",
    "temp_vision_images",
    "daclaw_agent.egg-info",
}

# 允许直接构造 ~/.daclaw 的合法模块（Profile 根路径定义与显式默认配置映射）
_HARDCODED_HOME_ALLOWED_FILES = {
    "daclaw_constants.py",
    "daclaw_cli/gateway.py",
    "plugins/memory/honcho/client.py",
    "scripts/lint_repo_invariants.py",
}

# 历史遗留且未包装在 DACLAW_HOME env fallback 中的硬编码位置（ratchet 锁定，禁止新增）
_HARDCODED_HOME_RATCHET: dict[str, int] = {
    "scripts/build_skills_index.py": 1,
    "scripts/discord-voice-doctor.py": 1,
    "tests/daclaw_cli/test_config.py": 1,
    "tests/tools/test_tirith_security.py": 1,
}

# 历史遗留的 simple_term_menu 导入（ratchet 锁定，禁止在任何新位置引入）
_SIMPLE_TERM_MENU_RATCHET: dict[str, int] = {
    "daclaw_cli/auth.py": 1,
    "daclaw_cli/main.py": 3,
}

# Harness connector 允许导入的纯函数白名单
_HARNESS_CONNECTOR_ALLOWED_STORAGE_IMPORTS = {
    ("tools/connectors/memory.py", "harness.storage.memory_store", "is_current"),
}
_HARNESS_STORAGE_IMPLEMENTATIONS = {"schema", "migrate", "suggestions_store", "runtime_controls"}
_HARNESS_STORAGE_IMPLEMENTATION_PREFIXES = ("postgres", "memory", "migrations")
_HANDLER_NODES = (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)

_VALID_SKILL_PLATFORMS = {"macos", "linux", "windows"}


@dataclass(frozen=True)
class Violation:
    rule: str
    path: str
    line: int
    message: str

    def format(self) -> str:
        loc = f"{self.path}:{self.line}" if self.line > 0 else self.path
        return f"[{self.rule}] {loc}: {self.message}"


def _iter_python_files(root: Path, subdir: str | None = None) -> list[Path]:
    base = root / subdir if subdir else root
    if not base.exists():
        return []
    result: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(base):
        dirnames[:] = sorted(d for d in dirnames if d not in _SKIP_DIRS)
        for fname in sorted(filenames):
            if fname.endswith(".py"):
                result.append(Path(dirpath) / fname)
    return result


def _rel(path: Path, root: Path) -> str:
    return path.relative_to(root).as_posix()


def _is_path_home_call(node: ast.AST) -> bool:
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "home"
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id == "Path"
    )


def _is_expanduser_call(node: ast.AST) -> bool:
    if not isinstance(node, ast.Call):
        return False
    fn = node.func
    return (isinstance(fn, ast.Name) and fn.id == "expanduser") or (
        isinstance(fn, ast.Attribute) and fn.attr == "expanduser"
    )


def _is_daclaw_home_env_fallback(node: ast.AST, parents: dict[ast.AST, ast.AST]) -> bool:
    """判断节点是否位于 os.getenv('DACLAW_HOME', ...) / os.environ.get('DACLAW_HOME', ...) 默认参数中。"""
    cur: ast.AST | None = node
    while cur is not None:
        parent = parents.get(cur)
        if isinstance(parent, ast.Call):
            fn = parent.func
            is_env_lookup = (
                isinstance(fn, ast.Attribute)
                and fn.attr in {"getenv", "get"}
                and parent.args
                and isinstance(parent.args[0], ast.Constant)
                and parent.args[0].value == "DACLAW_HOME"
            )
            if is_env_lookup and cur is not parent.args[0]:
                return True
        cur = parent
    return False


def _is_registry_register_expr(node: ast.AST) -> bool:
    if not isinstance(node, ast.Expr) or not isinstance(node.value, ast.Call):
        return False
    fn = node.value.func
    return (
        isinstance(fn, ast.Attribute)
        and fn.attr == "register"
        and isinstance(fn.value, ast.Name)
        and fn.value.id == "registry"
    )


def _string_literal(value: ast.AST | None) -> str | None:
    if isinstance(value, ast.Constant) and isinstance(value.value, str):
        return value.value
    return None


def _dict_entries(value: ast.AST | None) -> dict[str, ast.expr]:
    if not isinstance(value, ast.Dict):
        return {}
    return {
        key.value: item
        for key, item in zip(value.keys, value.values)
        if isinstance(key, ast.Constant) and isinstance(key.value, str)
    }


def _tool_boolean_fields(tree: ast.Module, registrations: list[ast.Call]) -> dict[ast.AST, set[str]]:
    """Bind literal boolean schema properties to the handler that receives them."""
    if not registrations:
        return {}

    bindings: dict[str, ast.AST | None] = {}
    for stmt in tree.body:
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            bindings[stmt.name] = stmt
        elif isinstance(stmt, ast.Assign):
            bindings.update({target.id: stmt.value for target in stmt.targets if isinstance(target, ast.Name)})
        elif isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name):
            bindings[stmt.target.id] = stmt.value

    # Browser registrations index a map built from a list of literal schemas.
    schemas_by_name = {}
    for node in ast.walk(tree):
        schema = _dict_entries(node)
        name = _string_literal(schema.get("name"))
        if name is not None and "parameters" in schema:
            schemas_by_name[name] = node

    fields_by_handler: dict[ast.AST, set[str]] = {}
    for registration in registrations:
        keywords = {kw.arg: kw.value for kw in registration.keywords}
        positional = dict(zip(("name", "toolset", "schema", "handler"), registration.args))
        arguments = positional | keywords
        handler = arguments.get("handler")
        if isinstance(handler, ast.Name):
            handler = bindings.get(handler.id)
        if not isinstance(handler, _HANDLER_NODES):
            continue

        schema_node = arguments.get("schema")
        if isinstance(schema_node, ast.Name):
            schema_node = bindings.get(schema_node.id)
        if isinstance(schema_node, ast.Subscript):
            schema_node = schemas_by_name.get(_string_literal(schema_node.slice))
        schema = _dict_entries(schema_node)
        if "function" in schema:
            schema = _dict_entries(schema["function"])
        properties = _dict_entries(_dict_entries(schema.get("parameters")).get("properties"))
        boolean_fields = {
            name for name, spec in properties.items()
            if _string_literal(_dict_entries(spec).get("type")) == "boolean"
        }
        if boolean_fields:
            fields_by_handler.setdefault(handler, set()).update(boolean_fields)
    return fields_by_handler


def _naive_bool_arg(node: ast.AST) -> str | None:
    if not (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "bool"
        and len(node.args) == 1
    ):
        return None
    lookup = node.args[0]
    if not (
        isinstance(lookup, ast.Call)
        and isinstance(lookup.func, ast.Attribute)
        and lookup.func.attr == "get"
        and lookup.args
    ):
        return None
    target = lookup.func.value
    if isinstance(target, ast.BoolOp) and isinstance(target.op, ast.Or) and len(target.values) == 2:
        target, fallback = target.values
        if not isinstance(fallback, ast.Dict) or fallback.keys:
            return None
    if isinstance(target, ast.Name) and target.id == "args":
        return _string_literal(lookup.args[0])
    return None


def check_core_invariants(root: Path = REPO_ROOT) -> list[Violation]:
    """检查核心仓（非 harness 专属）不变量。"""
    violations: list[Violation] = []
    hardcoded_hits: Counter[str] = Counter()
    hardcoded_lines: dict[str, list[int]] = {}
    simple_term_hits: Counter[str] = Counter()
    simple_term_lines: dict[str, list[int]] = {}
    for py_path in _iter_python_files(root):
        rel = _rel(py_path, root)
        if rel in {"scripts/lint_repo_invariants.py", "tests/test_repo_invariants.py"}:
            continue
        src = py_path.read_text(encoding="utf-8", errors="ignore")
        try:
            tree = ast.parse(src, filename=rel)
        except SyntaxError as exc:
            violations.append(
                Violation("SYNTAX_ERROR", rel, exc.lineno or 0, f"无法解析 Python 源码: {exc.msg}")
            )
            continue

        parents: dict[ast.AST, ast.AST] = {}
        for parent in ast.walk(tree):
            for child in ast.iter_child_nodes(parent):
                parents[child] = parent

        for node in ast.walk(tree):
            # 1. 禁止新增 simple_term_menu 导入
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name == "simple_term_menu" or alias.name.startswith("simple_term_menu."):
                        simple_term_hits[rel] += 1
                        simple_term_lines.setdefault(rel, []).append(node.lineno)
            elif isinstance(node, ast.ImportFrom):
                if node.module and (
                    node.module == "simple_term_menu" or node.module.startswith("simple_term_menu.")
                ):
                    simple_term_hits[rel] += 1
                    simple_term_lines.setdefault(rel, []).append(node.lineno)

            # 2. 禁止展示/生产代码使用 \033[K / \x1b[K
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                if "\x1b[K" in node.value and not rel.startswith("tests/"):
                    violations.append(
                        Violation(
                            "NO_ANSI_ERASE_EOL",
                            rel,
                            node.lineno,
                            "禁止使用 \\033[K (ANSI erase-to-EOL)，在 prompt_toolkit patch_stdout 下会泄漏乱码；请使用空格填充",
                        )
                    )

            # 3. Profile 路径安全：禁止硬编码 ~/.daclaw（白名单与 DACLAW_HOME env fallback 除外）
            if rel not in _HARDCODED_HOME_ALLOWED_FILES:
                hit_hardcoded = False
                if (
                    isinstance(node, ast.BinOp)
                    and isinstance(node.op, ast.Div)
                    and isinstance(node.right, ast.Constant)
                    and node.right.value == ".daclaw"
                    and _is_path_home_call(node.left)
                ):
                    hit_hardcoded = True
                elif isinstance(node, ast.Call):
                    if _is_expanduser_call(node) and node.args:
                        a0 = node.args[0]
                        if isinstance(a0, ast.Constant) and isinstance(a0.value, str) and ".daclaw" in a0.value:
                            hit_hardcoded = True
                    elif (
                        isinstance(node.func, ast.Attribute)
                        and node.func.attr == "join"
                        and len(node.args) >= 2
                        and _is_expanduser_call(node.args[0])
                        and isinstance(node.args[1], ast.Constant)
                        and node.args[1].value == ".daclaw"
                    ):
                        hit_hardcoded = True

                if hit_hardcoded and not _is_daclaw_home_env_fallback(node, parents):
                    hardcoded_hits[rel] += 1
                    hardcoded_lines.setdefault(rel, []).append(node.lineno)

        # 4. tools/*.py 若调用 registry.register()，必须在模块顶层才能被自动发现
        if (
            rel.startswith("tools/")
            and rel.count("/") == 1
            and Path(rel).name not in {"__init__.py", "registry.py", "mcp_tool.py"}
        ):
            registrations = [stmt.value for stmt in tree.body if _is_registry_register_expr(stmt)]
            if not registrations and any(
                isinstance(n, ast.Call)
                and isinstance(n.func, ast.Attribute)
                and n.func.attr == "register"
                and isinstance(n.func.value, ast.Name)
                and n.func.value.id == "registry"
                for n in ast.walk(tree)
            ):
                violations.append(
                    Violation(
                        "TOOL_TOP_LEVEL_REGISTER",
                        rel,
                        1,
                        "tools/*.py 中的 registry.register(...) 必须位于模块顶层，否则 discover_builtin_tools() 不会自动发现",
                    )
                )

            # 4b. 仅检查注册 handler 中声明为 boolean 的参数。
            fields_by_handler = _tool_boolean_fields(tree, registrations)
            if fields_by_handler:
                for node in ast.walk(tree):
                    name = _naive_bool_arg(node)
                    if name is None:
                        continue
                    owner = parents.get(node)
                    while owner is not None and not isinstance(owner, _HANDLER_NODES):
                        owner = parents.get(owner)
                    if owner is not None and name in fields_by_handler.get(owner, ()):
                        violations.append(
                            Violation(
                                "NO_NAIVE_BOOL_ON_TOOL_ARGS",
                                rel,
                                node.lineno,
                                f"布尔型工具参数 {name!r} 禁止用 bool() 转换；"
                                "请用 utils.is_truthy_value 或严格类型校验",
                            )
                        )

    for rel, count in sorted(simple_term_hits.items()):
        allowed = _SIMPLE_TERM_MENU_RATCHET.get(rel, 0)
        if count > allowed:
            line = simple_term_lines[rel][-1]
            violations.append(
                Violation(
                    "NO_SIMPLE_TERM_MENU",
                    rel,
                    line,
                    f"禁止新增 simple_term_menu 导入（当前 {count} 处，允许基线 {allowed} 处）；请使用 stdlib curses",
                )
            )

    for rel, count in sorted(hardcoded_hits.items()):
        allowed = _HARDCODED_HOME_RATCHET.get(rel, 0)
        if count > allowed:
            line = hardcoded_lines[rel][-1]
            violations.append(
                Violation(
                    "PROFILE_HARDCODED_HOME",
                    rel,
                    line,
                    f"禁止硬编码 ~/.daclaw（当前 {count} 处，允许基线 {allowed} 处）；请改用 daclaw_constants.get_daclaw_home()",
                )
            )

    # 5. 产品运行时 skills/ 与 optional-skills/ 的 SKILL.md frontmatter 格式校验
    for base_name in ("skills", "optional-skills"):
        base_dir = root / base_name
        if not base_dir.exists():
            continue
        for skill_md in sorted(base_dir.rglob("SKILL.md")):
            rel = _rel(skill_md, root)
            text = skill_md.read_text(encoding="utf-8", errors="replace")
            match = re.match(r"^---\r?\n(.*?)\r?\n---", text, re.DOTALL)
            if not match:
                violations.append(
                    Violation("SKILL_FRONTMATTER_VALID", rel, 1, "SKILL.md 缺少 YAML frontmatter")
                )
                continue
            try:
                data = yaml.safe_load(match.group(1))
            except Exception as exc:
                violations.append(
                    Violation("SKILL_FRONTMATTER_VALID", rel, 1, f"YAML frontmatter 解析失败: {exc}")
                )
                continue
            if not isinstance(data, dict) or not data.get("name") or not data.get("description"):
                violations.append(
                    Violation("SKILL_FRONTMATTER_VALID", rel, 1, "frontmatter 必须包含非空 name 与 description")
                )
                continue
            platforms = data.get("platforms")
            if platforms is not None:
                if not isinstance(platforms, list) or not set(platforms).issubset(_VALID_SKILL_PLATFORMS):
                    violations.append(
                        Violation(
                            "SKILL_FRONTMATTER_VALID",
                            rel,
                            1,
                            f"platforms 仅允许 {_VALID_SKILL_PLATFORMS} 的子集，实际为: {platforms!r}",
                        )
                    )

    return violations


def _import_targets(node: ast.AST, package: str) -> Iterator[tuple[str, str | None]]:
    if isinstance(node, ast.Import):
        for alias in node.names:
            yield alias.name, None
    elif isinstance(node, ast.ImportFrom):
        module = node.module or ""
        if node.level:
            try:
                module = resolve_name("." * node.level + module, package)
            except ImportError:
                return
        for alias in node.names:
            yield module, alias.name


def _in_module(target: str, module: str) -> bool:
    return target == module or target.startswith(module + ".")


def _harness_import_error(sub_rel: str, module: str, name: str | None) -> str | None:
    target = f"{module}.{name}" if name else module
    if sub_rel.startswith(("runtime/", "api/")) and _in_module(target, "harness.tools.connectors"):
        return f"{sub_rel} 不得直接导入 {target}；所有工具调用必须经由 ToolGateway"
    if sub_rel.startswith("runtime/") and any(
        _in_module(target, driver) for driver in ("sqlalchemy", "asyncpg")
    ):
        return f"{sub_rel} 不得直接依赖 {target}；必须经由 Repository Protocol"
    if not sub_rel.startswith("tools/connectors/"):
        return None
    if _in_module(target, "harness.runtime"):
        return f"connector 不得直接依赖 {target}；须通过 AuthorizedCall 与网关契约解耦"
    if not target.startswith("harness.storage."):
        return None

    storage_module = target.removeprefix("harness.storage.").split(".")[0]
    if (
        storage_module in _HARNESS_STORAGE_IMPLEMENTATIONS
        or storage_module.startswith(_HARNESS_STORAGE_IMPLEMENTATION_PREFIXES)
    ) and (sub_rel, module, name) not in _HARNESS_CONNECTOR_ALLOWED_STORAGE_IMPORTS:
        return f"connector 不得直接依赖存储实现 {target}；请依赖窄 Repository Protocol"
    if target in {
        "harness.storage.Repositories",
        "harness.storage.*",
        "harness.storage.repositories.Repositories",
        "harness.storage.repositories.*",
    }:
        return f"connector 不得导入 {target}；请仅导入所需 Repository Protocol"
    return None


def check_harness_invariants(root: Path = REPO_ROOT) -> list[Violation]:
    """检查 src/harness 与 tests/harness_runtime 架构边界与测试不变量。"""
    violations: list[Violation] = []

    # 1. 禁止存在 tests/harness 遮蔽 src/harness
    if (root / "tests" / "harness").exists() or (root / "tests" / "harness.py").exists():
        violations.append(
            Violation(
                "NO_TESTS_HARNESS_SHADOW",
                "tests/harness",
                0,
                "禁止创建 tests/harness 包或模块（会遮蔽 src/harness）；请放在 tests/harness_runtime/",
            )
        )

    # 2. tests/harness_runtime 下 async 测试必须显式标记 asyncio
    for py_path in _iter_python_files(root, "tests/harness_runtime"):
        if not py_path.name.startswith("test_"):
            continue
        rel = _rel(py_path, root)
        src = py_path.read_text(encoding="utf-8", errors="ignore")
        try:
            tree = ast.parse(src, filename=rel)
        except SyntaxError as exc:
            violations.append(Violation("SYNTAX_ERROR", rel, exc.lineno or 0, exc.msg))
            continue

        has_module_pytestmark = any(
            isinstance(stmt, ast.Assign)
            and any(isinstance(t, ast.Name) and t.id == "pytestmark" for t in stmt.targets)
            and "asyncio" in ast.dump(stmt.value)
            for stmt in tree.body
        )
        if has_module_pytestmark:
            continue

        for node in ast.walk(tree):
            if isinstance(node, ast.AsyncFunctionDef) and node.name.startswith("test_"):
                if not any("asyncio" in ast.dump(dec) for dec in node.decorator_list):
                    violations.append(
                        Violation(
                            "HARNESS_ASYNC_TEST_MARK",
                            rel,
                            node.lineno,
                            f"异步测试 {node.name} 缺少 pytestmark = pytest.mark.asyncio 或 @pytest.mark.asyncio",
                        )
                    )

    # 3. Harness 模块导入所有权边界
    harness_root = root / "src" / "harness"
    for py_path in _iter_python_files(root, "src/harness"):
        sub_rel = py_path.relative_to(harness_root).as_posix()
        full_rel = _rel(py_path, root)
        src = py_path.read_text(encoding="utf-8", errors="ignore")
        try:
            tree = ast.parse(src, filename=full_rel)
        except SyntaxError as exc:
            violations.append(Violation("SYNTAX_ERROR", full_rel, exc.lineno or 0, exc.msg))
            continue

        package = ".".join(("harness", *py_path.relative_to(harness_root).parent.parts))
        for node in ast.walk(tree):
            for module, name in _import_targets(node, package):
                message = _harness_import_error(sub_rel, module, name)
                if message:
                    violations.append(Violation("HARNESS_IMPORT_BOUNDARY", full_rel, node.lineno, message))

    # 4. capability 声明了 instructions_ref 时，必须指向 src/harness/ 内有效文件。
    cap_dir = harness_root / "capabilities"
    if cap_dir.exists():
        resolved_root = harness_root.resolve()
        for cap_yaml in sorted(cap_dir.glob("*.yaml")):
            rel = _rel(cap_yaml, root)
            data = yaml.safe_load(cap_yaml.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                violations.append(Violation("HARNESS_CAPABILITY_REFS", rel, 1, "capability YAML 顶层须为映射"))
                continue
            ref = data.get("instructions_ref")
            if ref is None:
                continue
            if not isinstance(ref, str) or not ref.strip():
                violations.append(Violation("HARNESS_CAPABILITY_REFS", rel, 1, "instructions_ref 须为非空字符串"))
                continue
            target = (cap_yaml.parent / ref).resolve()
            try:
                target.relative_to(resolved_root)
            except ValueError:
                violations.append(
                    Violation(
                        "HARNESS_CAPABILITY_REFS",
                        rel,
                        1,
                        f"instructions_ref ({ref}) 越界逃出 src/harness/",
                    )
                )
                continue
            if not target.is_file():
                violations.append(
                    Violation(
                        "HARNESS_CAPABILITY_REFS",
                        rel,
                        1,
                        f"instructions_ref ({ref}) 指向的文件不存在: {target}",
                    )
                )

    return violations


def run_all(scope: str = "all", root: Path = REPO_ROOT) -> list[Violation]:
    violations: list[Violation] = []
    if scope in {"all", "core"}:
        violations.extend(check_core_invariants(root))
    if scope in {"all", "harness"}:
        violations.extend(check_harness_invariants(root))
    return violations


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="检查 DAClaw 仓库工程与架构不变量")
    parser.add_argument(
        "--scope",
        choices=("all", "core", "harness"),
        default="all",
        help="检查范围（默认 all）",
    )
    args = parser.parse_args(argv)
    violations = run_all(scope=args.scope, root=REPO_ROOT)
    if violations:
        for item in violations:
            print(item.format(), file=sys.stderr)
        print(f"\nFAIL: 检出 {len(violations)} 项不变量违规。", file=sys.stderr)
        return 1
    print(f"OK: scope={args.scope} 全部仓库不变量检查通过。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
