"""Harness 运行时架构边界、迁移头与状态机契约测试。

将 src/harness/README.md 中可机械判定的架构与测试规则固化为单元测试，
随 tests/harness_runtime 与 CI 自动运行。
"""

from __future__ import annotations

from pathlib import Path

import pytest
from alembic.config import Config
from alembic.script import ScriptDirectory

from harness.contracts import TASK_TRANSITIONS, TaskStatus
from scripts.lint_repo_invariants import REPO_ROOT, check_harness_invariants


def test_harness_static_invariants_pass():
    violations = check_harness_invariants(REPO_ROOT)
    assert not violations, "检出 Harness 静态不变量违规:\n" + "\n".join(v.format() for v in violations)


@pytest.mark.parametrize(("path", "statement", "blocked"), [
    ("runtime/call.py", "import harness.tools.connectors.data", True),
    ("runtime/call.py", "from ..tools import connectors", True),
    ("api/__init__.py", "from ..tools.connectors import data", True),
    ("runtime/call.py", "import sqlalchemy.orm as orm", True),
    ("runtime/call.py", "from asyncpg import Connection", True),
    ("tools/connectors/data.py", "import harness.runtime.runner", True),
    ("tools/connectors/data.py", "from ... import runtime", True),
    ("tools/connectors/data.py", "import harness.storage.postgres", True),
    ("tools/connectors/data.py", "from ...storage import migrations", True),
    ("tools/connectors/data.py", "from ...storage.repositories import Repositories", True),
    ("tools/connectors/data.py", "from harness.storage import Repositories", True),
    ("tools/connectors/data.py", "from ...storage.repositories import *", True),
    ("tools/connectors/data.py", "from ...storage.repositories import TaskRepository", False),
    ("tools/connectors/data.py", "from harness.storage.repositories import ArtifactRepository", False),
    ("tools/connectors/memory.py", "from ...storage.memory_store import is_current as current", False),
    ("tools/connectors/memory.py", "from ...storage.memory_store import MemoryStore", True),
    ("tools/connectors/data.py", "from ...storage.memory_store import is_current", True),
])
def test_harness_import_boundary(tmp_path, path, statement, blocked):
    source = tmp_path / "src" / "harness" / path
    source.parent.mkdir(parents=True)
    source.write_text(statement + "\n", encoding="utf-8")

    assert [v.rule for v in check_harness_invariants(tmp_path)] == (
        ["HARNESS_IMPORT_BOUNDARY"] if blocked else []
    )


@pytest.mark.parametrize(("ref_line", "valid"), [
    ("", True),
    ("instructions_ref: null\n", True),
    ("instructions_ref: ../prompts/guide.md\n", True),
    ("instructions_ref: ../../../outside.md\n", False),
    ("instructions_ref: ../prompts/missing.md\n", False),
    ('instructions_ref: "  "\n', False),
    ("instructions_ref: true\n", False),
])
def test_capability_instructions_ref_is_optional_and_stays_inside_package(tmp_path, ref_line, valid):
    harness_root = tmp_path / "src" / "harness"
    capabilities = harness_root / "capabilities"
    capabilities.mkdir(parents=True)
    prompts = harness_root / "prompts"
    prompts.mkdir()
    (prompts / "guide.md").write_text("# Guide\n", encoding="utf-8")
    (tmp_path / "outside.md").write_text("# Outside\n", encoding="utf-8")
    (capabilities / "demo.yaml").write_text(
        "name: demo\nversion: 1\nallowed_tools: []\n" + ref_line, encoding="utf-8"
    )

    assert [v.rule for v in check_harness_invariants(tmp_path)] == (
        [] if valid else ["HARNESS_CAPABILITY_REFS"]
    )


def test_one_migration_head():
    cfg = Config()
    migrations_dir = Path(REPO_ROOT) / "src" / "harness" / "storage" / "migrations"
    cfg.set_main_option("script_location", str(migrations_dir))
    heads = ScriptDirectory.from_config(cfg).get_heads()
    assert len(heads) == 1, f"Alembic 必须保持单一 head，当前为: {heads}"


def test_task_transitions_cover_all_statuses_and_terminals_are_absorbing():
    all_statuses = set(TaskStatus)
    assert set(TASK_TRANSITIONS.keys()) == all_statuses
    for terminal in (TaskStatus.SUCCEEDED, TaskStatus.FAILED, TaskStatus.CANCELLED):
        assert TASK_TRANSITIONS[terminal] == frozenset(), f"终态 {terminal} 不应允许再迁移"
