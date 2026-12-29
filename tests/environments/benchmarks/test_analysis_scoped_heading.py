"""An Answer label on a displayed line patch cannot authorize other edits."""
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from harness.runtime.analysis_cells import CellBindingError, prepare_analysis


REF = "art_" + "b" * 32
REPORT = "## Question\r\nStock?\r\n## Answer\r\nWest\r\nKeep\r\nEast\r\n## Evidence\r\nInventory"


async def _edit(text, latest=REF):
    task = SimpleNamespace(id="stock", scope_id="warehouse")
    meta = SimpleNamespace(task_id=task.id, name="analysis")
    repos = SimpleNamespace(artifacts=SimpleNamespace(get=AsyncMock(return_value=meta)))
    store = SimpleNamespace(read=AsyncMock(return_value=SimpleNamespace(content=REPORT.encode())))
    return await prepare_analysis(text, task, repos, store, None, latest, {}, editable=frozenset({1, 3}))


@pytest.mark.asyncio
async def test_answer_label_on_displayed_lines_preserves_hidden_content():
    body = "1|West | available\n3|East | reserved"
    expected = REPORT.replace("West", "West | available").replace("East", "East | reserved")
    assert await _edit("## Answer\n" + body) == expected
    assert await _edit(body) == expected
    with pytest.raises(CellBindingError) as error:
        await _edit("## Answer\n" + body, latest=None)
    assert error.value.code == "revision_base"


@pytest.mark.asyncio
@pytest.mark.parametrize("body,code", [
    ("1|West\n2|Hidden", "revision_hidden"),
    ("1|West\n1|Duplicate", "revision_format"),
    ("1|West\n## Evidence\nNew source", "revision_whole"),
    ("1|West\nextra prose", "revision_syntax"),
    ('1|West\n+|Task condition: "delivery in 5 days"', "revision_syntax"),
    ("1:2|{{cell:q0123456789ab:0:2}}", "revision_point"),
    ("{{revise:art_" + "a" * 32 + "}}\n1|West", "revision_syntax"),
])
async def test_answer_label_does_not_extend_edit_permissions(body, code):
    with pytest.raises(CellBindingError) as error:
        await _edit("## Answer\n" + body)
    assert error.value.code == code
