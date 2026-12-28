"""Additional diagnostics describe only syntax, never a data value or a gold answer."""
import pytest
from harness.results.checkers.analysis_evidence import AnalysisEvidenceError
from harness.results.checkers.analysis_numbers import verify_numbers


@pytest.mark.asyncio
@pytest.mark.parametrize("prefix,marker,hint", [
    ("**71**", "<!-- da-ref: {} -->", "before the closing characters"),
    ("71%,", "<!-- da-ref: {} -->", "before the closing characters"),
    ("Name hidden", "<!-- da-ref: {} -->", "text label"),
    ("71", "<!-- da-ref {} -->", "delimiters"),
])
async def test_unbound_comment_rejected_without_returning_values(prefix, marker, hint):
    with pytest.raises(AnalysisEvidenceError) as error:
        await verify_numbers(None, prefix + marker)
    text = str(error.value)
    assert "[misplaced_reference]" in text and hint in text
    assert "71" not in text and "Name hidden" not in text
    assert "line 1, column" in text
