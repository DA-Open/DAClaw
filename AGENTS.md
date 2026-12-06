# DAClaw Development Guidelines

Automated checks enforce profile path safety, tool discovery/schemas, platform wiring, harness import boundaries, and test conventions. Only non-mechanizable engineering judgments are kept here.

## Irreducible Judgment Calls

1. **Preserve Prompt Caching**: Never alter past messages, change toolsets, reload memories, or rebuild the system prompt mid-conversation. Context may only be mutated during explicit context compression.
2. **Process-Global Tool Resolution**: `model_tools._last_resolved_tool_names` is temporarily saved/restored by `tools/delegate_tool.py` (`_run_single_child`) around subagent runs; do not assume it is an immutable parent snapshot in nested or concurrent paths.
3. **Skill vs. Tool Boundary**: Prefer implementing new agent capabilities as a Skill (CLI/existing tools). Add a built-in Tool only when it requires managed credentials/auth, deterministic non-LLM execution, or binary/streaming I/O.
4. **Profile-Aware Display**: Use `daclaw_constants.get_daclaw_home()` for state paths and `daclaw_constants.display_daclaw_home()` for user-facing/schema path text; profile-management roots live in `daclaw_constants.get_default_daclaw_root()`.
5. In Harness PostgreSQL, take task/usage row locks before the event-scope advisory lock.
6. Run model, tool and network calls outside database transactions.
7. Keep types local unless shared or persisted. Keep changes to contracts.py, interfaces.py and storage/repositories.py backward compatible.

## Verification Entrypoints

- Static invariants: `python scripts/lint_repo_invariants.py --scope all`
- Core invariant contract tests: `python -m pytest tests/test_repo_invariants.py -q -n0 -o addopts=""`
- Harness unit & invariant tests (no DB): `PYTHONPATH=src python -m pytest tests/harness_runtime/unit -q -n0 -o addopts="" -m "not integration"`
- Harness PostgreSQL integration tests: always pass `-n0` (default `-n auto` spawns one Docker container per worker).
