"""Public, synthetic observations only. Exercise solver retrieval, not the grader."""
from datetime import datetime, timezone
import json

import pytest

from environments.benchmarks.harness_product.longmem_archive import ArchiveIndex, archived_summary, archived_tags
from environments.benchmarks.harness_product.official_memoryagentbench import _ordered_candidates, query_subject
from environments.benchmarks.harness_product.personal_m1 import _replay_case, _smoke_step
from environments.benchmarks.harness_product.personal_m1_inputs import EvaluationQuestion, ReplayCase
from harness.runtime.models import ScriptedModelAdapter, tool_step


def test_date_filter_and_later_correction_survive_a_long_intro():
    header = "Historical session 12, 2024/02/29 (Thu) 13:30."
    text = header + "\nUser: Orchard " + "words " * 102 + "\nAssistant: some advice\nUser: Canoe instead."
    title = archived_summary(text)
    assert title.startswith(header) and len(title) <= 280
    assert "Orchard" in title and "Canoe instead." in title and "advice" not in title
    tags = archived_tags(text + " ".join(f"item{i}" for i in range(30)))
    assert "2024-02-29" in tags and len(tags) <= 16
    assert "2023-02-29" not in archived_tags(text.replace("2024/", "2023/"))
    assert "2024-02-29" not in archived_tags("User material\n" + text)


def test_references_must_be_authorized_by_the_directory_and_ordered_by_source():
    first, second, bait = ["memory:mem_" + x * 32 + "@1" for x in "fa0"]
    positions = {first: 0, second: 3, bait: 4}

    def catalog(*rows):
        return dict(name="dialogue.search_facts", content="status: succeeded\n" + json.dumps(rows) + "\naction: xyz")

    def row(ref):
        return dict(ref=ref, kind="fact", next="read_fact_for_evidence", title=f"Recorded text {bait}")

    message = catalog(row(second), row(first), row(second), row("missing"))
    assert _ordered_candidates(message, positions) == ([first, second], False)
    assert _ordered_candidates(message | {"is_error": True}, positions) == ([], False)
    assert _ordered_candidates(catalog(row(first), dict(next="ask_user_to_choose")), positions) == ([], True)
    assert _ordered_candidates(message | {"content": "status: succeeded\n[{...truncated"}, positions) == ([], False)
    assert query_subject("Example: Peter Pan\nNow Answer the Question: Where is Jane Doe's office?\nAnswer:") == "Jane Doe"


@pytest.mark.asyncio
async def test_distinct_tag_search_respects_active_records_and_latest_matching_body():
    idx = ArchiveIndex(limit=2, retrieval="distinct_tags")
    await idx.insert({"id": "internal", "states": [
        {"accessibility_tree": value} for value in ("order 1", "order 2", "order 2", "order 2")]})
    result = await idx.query("order")
    assert [e["value"] for e in result] == [idx.bodies["3"][0], idx.bodies["0"][0]]
    now = datetime.now(timezone.utc)
    active = await idx.store.search("archive", "order", now=now)
    await idx.store.retract("archive", active[0].id, "retracted", now)
    assert (await idx.query("order"))[0]["value"] == idx.bodies["2"][0]
    assert not await idx.query("internal")
    with pytest.raises(ValueError):
        ArchiveIndex(retrieval="distinct_tags", screenshots=".")


@pytest.mark.asyncio
async def test_dated_query_reads_requested_session_not_most_recent_import(tmp_path):
    case = ReplayCase("synthetic", "timeline", (
        "Historical session 1, 2024/03/12 (Tue) 09:16.\nUser: Orchard key = alpha.",
        "Historical session 2, 2024/03/18 (Mon) 07:22.\nUser: Orchard key = beta.",
    ), (EvaluationQuestion("q", "Which orchard key did I use on 2024-03-12?", "secret-grade", "timeline"),))
    model = ScriptedModelAdapter([tool_step(("dialogue.search_facts", {"query": "orchard key"})), _smoke_step],
                                 repeat_last=True)
    rows = []
    folder = tmp_path / "session"
    folder.mkdir()
    await _replay_case(case, model, folder.resolve(), "smoke", lambda _, r, __: rows.append(r), index_history=True)
    assert rows[0]["verified"] and rows[0]["task"]["usage"]["tool_calls"] == 2
    evidence = [m["content"] for m in model.calls[-1].messages if m.get("name") == "dialogue.read_fact"]
    assert len(evidence) == 1 and "alpha" in evidence[0] and "beta" not in evidence[0]
    assert all("secret-grade" not in str(ctx.messages) for ctx in model.calls)
