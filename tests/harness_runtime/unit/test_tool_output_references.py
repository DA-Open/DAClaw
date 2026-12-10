"""Only scoped read results reserve space for artifact and action references."""

import pytest

from harness.contracts import ToolOutcome, ToolSpec, ToolStatus
from harness.runtime.runner import MAX_TOOL_TEXT, _tool_text


def _spec(tool, *, side_effects=False):
    return ToolSpec(
        name=tool, description="Synthetic connector", read_only=not side_effects, side_effects=side_effects,
    )


@pytest.mark.parametrize("tool", ["files.read", "data.query", "data.profile"])
def test_long_read_keeps_status_and_references_within_unicode_character_budget(tool):
    summary = "中😀a" * 3000
    outcome = ToolOutcome(
        status=ToolStatus.SUCCEEDED, summary=summary, action_id="act_saved",
        artifact_refs=["art_original", "art_preview"], receipt_ref="receipt_source",
    )
    rendered = _tool_text(outcome, spec=_spec(tool))
    status, preview, artifacts, action, receipt, truncation = rendered.splitlines()
    assert len(rendered) == MAX_TOOL_TEXT
    assert len(rendered.encode("utf-8")) > MAX_TOOL_TEXT
    assert rendered.encode("utf-8").decode("utf-8") == rendered
    assert status == "status: succeeded"
    assert "😀" in preview and preview == summary[:len(preview)]
    assert artifacts == "artifacts: art_original, art_preview"
    assert action == "action: act_saved"
    assert receipt == "receipt: receipt_source"
    assert truncation == "[truncated]"


def test_short_read_keeps_legacy_shape():
    outcome = ToolOutcome(
        status=ToolStatus.SUCCEEDED, summary="short\n正文", action_id="act_saved",
        artifact_refs=["art_original"], receipt_ref="receipt_source",
    )
    assert _tool_text(outcome, spec=_spec("files.read")) == (
        "status: succeeded\nshort\n正文\nartifacts: art_original\naction: act_saved"
    )


@pytest.mark.parametrize(
    ("tool", "side_effects"),
    [("memory.search", False), ("background_results.read", False), ("feishu.send_message", True), ("files.read", True)],
)
def test_other_tool_families_keep_the_existing_long_receipt(tool, side_effects):
    summary = '[{"ref":"memory:example","summary":"' + "x" * 9000 + '"}]'
    outcome = ToolOutcome(
        status=ToolStatus.SUCCEEDED, summary=summary, action_id="act_saved", artifact_refs=["art_original"],
    )
    before = "status: succeeded\n" + summary + "\nartifacts: art_original\naction: act_saved"
    assert _tool_text(outcome, spec=_spec(tool, side_effects=side_effects)) == before[:MAX_TOOL_TEXT] + "\n[truncated]"


def test_unrepresentable_reference_metadata_keeps_legacy_rendering(caplog):
    outcome = ToolOutcome(
        status=ToolStatus.SUCCEEDED, summary="preview", action_id="act_saved",
        artifact_refs=[f"art_{i:04d}" for i in range(1500)],
    )
    rendered = _tool_text(outcome, spec=_spec("data.query"))
    before = "status: succeeded\npreview\nartifacts: " + ", ".join(outcome.artifact_refs) + "\naction: act_saved"
    assert rendered == before[:MAX_TOOL_TEXT] + "\n[truncated]"
    assert "data.query reference metadata is" in caplog.text and "budget 8000" in caplog.text
