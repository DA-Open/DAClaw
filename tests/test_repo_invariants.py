"""核心仓库工程不变量与跨模块集成契约测试。

将原本依赖人工阅读 AGENTS.md、CONTRIBUTING.md、ADDING_A_PLATFORM.md 维持的约束
固化为自动化单测。
"""

from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path
from textwrap import dedent
from unittest.mock import Mock

import pytest

import toolsets
from agent.prompt_builder import PLATFORM_HINTS
from daclaw_cli.commands import COMMAND_REGISTRY
from gateway.config import Platform
from scripts.lint_repo_invariants import REPO_ROOT, check_core_invariants
from tools.registry import discover_builtin_tools, registry

_VALID_COMMAND_CATEGORIES = {
    "Configuration",
    "Exit",
    "Info",
    "Session",
    "Tools & Skills",
}

# 历史遗留的工具 schema 跨 toolset 名称引用（ratchet 锁定，禁止任何新增硬编码引用）
_LEGACY_CROSS_TOOLSET_REFS: set[tuple[str, str]] = {
    ("browser_navigate", "web_extract"),
    ("browser_navigate", "web_search"),
    ("clarify", "memory"),
    ("clarify", "terminal"),
    ("delegate_task", "clarify"),
    ("delegate_task", "execute_code"),
    ("delegate_task", "memory"),
    ("delegate_task", "send_message"),
    ("delegate_task", "terminal"),
    ("execute_code", "patch"),
    ("execute_code", "process"),
    ("execute_code", "read_file"),
    ("execute_code", "search_files"),
    ("execute_code", "terminal"),
    ("execute_code", "web_extract"),
    ("execute_code", "web_search"),
    ("execute_code", "write_file"),
    ("memory", "session_search"),
    ("patch", "terminal"),
    ("read_file", "terminal"),
    ("read_file", "vision_analyze"),
    ("search_files", "terminal"),
    ("session_search", "memory"),
    ("skill_manage", "memory"),
    ("skill_manage", "patch"),
    ("skill_manage", "write_file"),
    ("terminal", "patch"),
    ("terminal", "read_file"),
    ("terminal", "search_files"),
    ("terminal", "write_file"),
    ("write_file", "terminal"),
}

# W5 既有例外：这些工具通过 data-agent-chat 暴露。
_LEGACY_UNLISTED_IN_OWN_TOOLSET: set[tuple[str, str]] = {
    ("data_dbt", "data-agent"),
    ("data_excel", "data-agent"),
    ("data_excel_edit", "data-agent"),
    ("data_excel_fix", "data-agent"),
    ("data_excel_formula", "data-agent"),
    ("data_parallel_query", "data-agent"),
    ("data_result_read", "data"),
}

# 非对话/特殊后端平台在部分集成点允许显式豁免
_PROMPT_HINT_EXEMPT_PLATFORMS = {"homeassistant", "api_server", "webhook", "wecom_callback"}
_SEND_MESSAGE_EXEMPT_PLATFORMS = {"api_server"}
_GATEWAY_WIZARD_EXEMPT_PLATFORMS = {"homeassistant", "api_server"}


def test_static_repo_invariants_pass():
    violations = check_core_invariants(REPO_ROOT)
    assert not violations, "检出仓库静态不变量违规:\n" + "\n".join(v.format() for v in violations)


def test_command_registry_integrity():
    seen_names: set[str] = set()
    seen_aliases: set[str] = set()
    for cmd in COMMAND_REGISTRY:
        assert cmd.name, "CommandDef.name 不得为空"
        assert cmd.name not in seen_names, f"重复的规范命令名: {cmd.name}"
        assert cmd.category in _VALID_COMMAND_CATEGORIES, (
            f"命令 {cmd.name} 的分类非法: {cmd.category!r}"
        )
        seen_names.add(cmd.name)
        for alias in cmd.aliases:
            assert alias not in seen_aliases, f"重复的命令别名: {alias}"
            seen_aliases.add(alias)
    overlap = seen_names & seen_aliases
    assert not overlap, f"命令规范名与别名冲突: {sorted(overlap)}"


@pytest.fixture(scope="module")
def builtin_tool_entries():
    modules = set(discover_builtin_tools(REPO_ROOT / "tools"))
    entries = [
        entry for entry in registry._snapshot_entries()
        if getattr(entry.handler, "__module__", None) in modules
    ]
    assert entries, "应至少发现一个内置工具"
    return sorted(entries, key=lambda entry: entry.name)


def test_builtin_tool_schemas_and_no_new_cross_toolset_refs(builtin_tool_entries):
    valid_toolsets = set(toolsets.TOOLSETS) | set(registry.get_registered_toolset_aliases())
    all_tool_names = {entry.name: entry.toolset for entry in builtin_tool_entries}
    new_cross_refs: list[tuple[str, str, str, str]] = []

    for entry in builtin_tool_entries:
        schema = entry.schema or {}
        fn_schema = schema.get("function") if isinstance(schema.get("function"), dict) else schema
        assert fn_schema.get("name") == entry.name, f"工具 {entry.name} 的 schema.name 不一致"
        desc = fn_schema.get("description", "")
        assert isinstance(desc, str) and desc.strip(), f"工具 {entry.name} 缺少非空 description"
        assert isinstance(fn_schema.get("parameters"), dict), f"工具 {entry.name} 缺少 parameters schema"
        assert entry.toolset in valid_toolsets, (
            f"工具 {entry.name} 使用了未登记的 toolset: {entry.toolset}"
        )

        for other_name, other_toolset in all_tool_names.items():
            if other_toolset == entry.toolset or len(other_name) < 5:
                continue
            if re.search(rf"\b{re.escape(other_name)}\b", desc):
                if (entry.name, other_name) not in _LEGACY_CROSS_TOOLSET_REFS:
                    new_cross_refs.append((entry.name, entry.toolset, other_name, other_toolset))

    assert not new_cross_refs, (
        "禁止在工具 schema description 中新增跨 toolset 工具名硬编码引用"
        "（请在 model_tools.get_tool_definitions() 中按可用工具集动态注入）:\n"
        + "\n".join(str(item) for item in new_cross_refs)
    )


def test_registered_builtin_tools_are_wired_into_toolsets(builtin_tool_entries):
    """通过运行时解析器确认内置工具可从声明的 toolset 访问。"""
    legacy_tools = set(toolsets.resolve_toolset("data-agent-chat"))
    for entry in builtin_tool_entries:
        canonical_toolset = entry.toolset
        if canonical_toolset not in toolsets.TOOLSETS:
            canonical_toolset = registry.get_toolset_alias_target(entry.toolset)
        assert canonical_toolset in toolsets.TOOLSETS, (
            f"内置工具 {entry.name} 使用了无法解析的 toolset: {entry.toolset!r}"
        )
        visible = toolsets.resolve_toolset(canonical_toolset)
        assert entry.name in visible or (
            (entry.name, entry.toolset) in _LEGACY_UNLISTED_IN_OWN_TOOLSET
            and entry.name in legacy_tools
        ), f"内置工具 {entry.name} 无法从 {canonical_toolset!r} 解析到"


def test_platform_integration_points_aligned():
    """替代 ADDING_A_PLATFORM.md 的人工 grep 检查，确保每个 Platform 枚举成员完成核心集成。"""
    platforms = [p for p in Platform if p != Platform.LOCAL]
    ts_keys = set(toolsets.TOOLSETS.keys())

    run_py = (REPO_ROOT / "gateway" / "run.py").read_text(encoding="utf-8")
    cron_py = (REPO_ROOT / "cron" / "scheduler.py").read_text(encoding="utf-8")
    send_py = (REPO_ROOT / "tools" / "send_message_tool.py").read_text(encoding="utf-8")
    gw_cli_py = (REPO_ROOT / "daclaw_cli" / "gateway.py").read_text(encoding="utf-8")

    missing: list[str] = []
    for plat in platforms:
        val = plat.value
        name = plat.name
        hyphen = val.replace("_", "-")
        if f"daclaw-{val}" not in ts_keys and f"daclaw-{hyphen}" not in ts_keys:
            missing.append(f"toolsets.py 缺少 daclaw-{hyphen}")
        if val not in run_py and name not in run_py:
            missing.append(f"gateway/run.py 未接入 Platform.{name}")
        if val not in cron_py and name not in cron_py:
            missing.append(f"cron/scheduler.py 未接入 Platform.{name}")
        if val not in _SEND_MESSAGE_EXEMPT_PLATFORMS and val not in send_py and name not in send_py:
            missing.append(f"tools/send_message_tool.py 未接入 Platform.{name}")
        if val not in _PROMPT_HINT_EXEMPT_PLATFORMS and val not in PLATFORM_HINTS:
            missing.append(f"agent/prompt_builder.py PLATFORM_HINTS 缺少 {val!r}")
        if val not in _GATEWAY_WIZARD_EXEMPT_PLATFORMS and val not in gw_cli_py and name not in gw_cli_py:
            missing.append(f"daclaw_cli/gateway.py 未接入 Platform.{name}")

    assert not missing, "新增 Platform 遗漏核心集成点:\n" + "\n".join(missing)


def test_nous_rate_guard_honors_daclaw_home_in_fallback(monkeypatch, tmp_path):
    """确保 agent/nous_rate_guard.py 在任何回退路径下都遵循 DACLAW_HOME 隔离。"""
    import agent.nous_rate_guard as guard

    custom_home = tmp_path / "profile-a"
    monkeypatch.setenv("DACLAW_HOME", str(custom_home))
    monkeypatch.setitem(sys.modules, "daclaw_constants", None)
    assert Path(guard._state_path()) == custom_home / "rate_limits" / "nous.json"


@pytest.mark.parametrize("profile", ["default", "custom", "process-precedence"])
def test_web_server_loads_only_current_profile_env(monkeypatch, tmp_path, profile):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.delenv("DACLAW_HOME", raising=False)
    from daclaw_cli import web_server

    value_key = "DACLAW_TEST_WEB_PROFILE_VALUE"
    default_only_key = "DACLAW_TEST_WEB_DEFAULT_ONLY"
    default_home = tmp_path / ".daclaw"
    default_home.mkdir()
    (default_home / ".env").write_text(
        f"{value_key}=default\n{default_only_key}=default-only\n", encoding="utf-8"
    )
    if profile != "default":
        profile_home = tmp_path / "custom"
        profile_home.mkdir()
        (profile_home / ".env").write_text(f"{value_key}=custom\n", encoding="utf-8")
        monkeypatch.setenv("DACLAW_HOME", str(profile_home))

    # Track both keys even if absent, since the loader assigns them directly.
    monkeypatch.setenv(value_key, "process")
    monkeypatch.setenv(default_only_key, "unused")
    if profile != "process-precedence":
        monkeypatch.delenv(value_key)
    monkeypatch.delenv(default_only_key)
    web_server._load_daclaw_env_into_environ()
    assert os.environ[value_key] == {
        "default": "default", "custom": "custom", "process-precedence": "process",
    }[profile]
    if profile == "default":
        assert os.environ[default_only_key] == "default-only"
    else:
        assert os.environ.get(default_only_key) is None


@pytest.mark.parametrize(("narrate", "expected_calls"), [(False, 0), ("false", 0), ("0", 0), (True, 2)])
def test_data_story_narrate_controls_tts(monkeypatch, tmp_path, narrate, expected_calls):
    from tools import data_agent_tools

    synthesize = Mock(return_value=True)
    run = Mock()
    run.save_report.return_value = {"artifact_id": "story-test"}
    monkeypatch.setattr(data_agent_tools, "_synthesize_narration", synthesize)
    monkeypatch.setattr(data_agent_tools, "_engine", Mock())
    monkeypatch.setattr(data_agent_tools, "_active_run", lambda: run)
    monkeypatch.setattr(data_agent_tools, "_output_dir", lambda: tmp_path)

    result = json.loads(data_agent_tools._handle_data_story({
        "title": "Revenue",
        "slides": [{"type": "kpi", "title": "April", "summary": "Revenue increased"}],
        "narrate": narrate,
    }))

    assert "error" not in result, result
    assert synthesize.call_count == expected_calls
    assert result["narrated"] == int(narrate is True)
    assert Path(result["html_path"]).is_file()


@pytest.mark.parametrize(("expression", "expected_count"), [
    ('bool(args.get("flag", False))', 1),
    ('bool((args or {}).get("flag", False))', 1),
    ('args.get("flag", False)', 0),
])
def test_tool_bool_guard_checks_only_boolean_fields_in_registered_handler(tmp_path, expression, expected_count):
    tools_dir = tmp_path / "tools"
    tools_dir.mkdir()
    source = dedent(f"""\
        SCHEMA: dict = {{
            "name": "demo",
            "parameters": {{
                "type": "object",
                "properties": {{
                    "flag": {{"type": "boolean"}},
                    "items": {{"type": "array"}},
                    "options": {{"type": "object"}},
                }},
            }},
        }}

        def handler(args):
            return {expression}, bool(args.get("items")), bool(args.get("options"))

        def helper(args):
            return bool(args.get("flag", False))

        registry.register(name="demo", toolset="demo", schema=SCHEMA, handler=handler)
        """)
    (tools_dir / "demo.py").write_text(source, encoding="utf-8")

    violations = check_core_invariants(tmp_path)
    assert len(violations) == expected_count, violations
    if expected_count:
        violation = violations[0]
        assert violation.rule == "NO_NAIVE_BOOL_ON_TOOL_ARGS"
        assert source.splitlines()[violation.line - 1].strip().startswith(f"return {expression},")
        assert "'flag'" in violation.message


def test_invariant_linter_catches_synthetic_violations(tmp_path):
    """负向验证：确保静态检查能可靠拦截各类违规，而不是空转。"""
    from scripts.lint_repo_invariants import check_harness_invariants

    # 1. 硬编码 Path.home() / ".daclaw"
    (tmp_path / "bad_profile.py").write_text(
        "from pathlib import Path\np = Path.home() / '.daclaw' / 'cache.json'\n",
        encoding="utf-8",
    )
    # 2. 禁止导入 simple_term_menu
    (tmp_path / "bad_menu.py").write_text(
        "from simple_term_menu import TerminalMenu\n",
        encoding="utf-8",
    )
    # 3. 禁止 ANSI \033[K
    (tmp_path / "bad_ansi.py").write_text(
        "LINE = '\\rloading\\033[K'\n",
        encoding="utf-8",
    )
    # 4. 非顶层 registry.register()
    tools_dir = tmp_path / "tools"
    tools_dir.mkdir()
    (tools_dir / "hidden_tool.py").write_text(
        "from tools.registry import registry\ndef init():\n    registry.register(name='x')\n",
        encoding="utf-8",
    )
    # 5. 非法 SKILL.md frontmatter
    bad_skill = tmp_path / "skills" / "demo" / "broken"
    bad_skill.mkdir(parents=True)
    (bad_skill / "SKILL.md").write_text("# missing frontmatter\n", encoding="utf-8")

    core_rules = {v.rule for v in check_core_invariants(tmp_path)}
    assert {
        "PROFILE_HARDCODED_HOME",
        "NO_SIMPLE_TERM_MENU",
        "NO_ANSI_ERASE_EOL",
        "TOOL_TOP_LEVEL_REGISTER",
        "SKILL_FRONTMATTER_VALID",
    }.issubset(core_rules)

    # 6. tests/harness 遮蔽 + 缺少 asyncio 标记 + runtime 越界导入 connector + 断裂 capability ref
    (tmp_path / "tests" / "harness").mkdir(parents=True)
    hr_tests = tmp_path / "tests" / "harness_runtime" / "unit"
    hr_tests.mkdir(parents=True)
    (hr_tests / "test_bad_async.py").write_text(
        "async def test_forgot_mark():\n    assert True\n",
        encoding="utf-8",
    )
    rt_dir = tmp_path / "src" / "harness" / "runtime"
    rt_dir.mkdir(parents=True)
    (rt_dir / "bad_runner.py").write_text(
        "from harness.tools.connectors.data import connect\n",
        encoding="utf-8",
    )
    cap_dir = tmp_path / "src" / "harness" / "capabilities"
    cap_dir.mkdir(parents=True)
    (cap_dir / "broken.yaml").write_text(
        "name: broken\ninstructions_ref: ../../outside.md\n",
        encoding="utf-8",
    )

    harness_rules = {v.rule for v in check_harness_invariants(tmp_path)}
    assert {
        "NO_TESTS_HARNESS_SHADOW",
        "HARNESS_ASYNC_TEST_MARK",
        "HARNESS_IMPORT_BOUNDARY",
        "HARNESS_CAPABILITY_REFS",
    }.issubset(harness_rules)
