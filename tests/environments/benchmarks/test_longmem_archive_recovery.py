"""Text-only memory ablations. All fixtures are synthetic, with no reader or answer key."""
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from environments.benchmarks.harness_product.longmem_archive import ArchiveIndex
from environments.benchmarks.harness_product.longmem_official import installed


def trajectory(*trees):
    return dict(id="private-id", goal="canary", outcome="canary", states=[
        dict(accessibility_tree=body, thought="canary", url="canary", action="canary") for body in trees])


@pytest.mark.asyncio
async def test_rare_word_beyond_tag_cap_and_number_only_query():
    filler = " ".join(f"common{j} " * 3 for j in range(24))
    source = trajectory(filler + "unicorn 54")
    baseline, candidate = ArchiveIndex(), ArchiveIndex(retrieval="body_bm25")
    for idx in (baseline, candidate):
        await idx.insert(source)
    for question in ("unicorn", "54"):
        assert await baseline.query(question) == []
        result = await candidate.query(question)
        assert [item["value"] for item in result] == [candidate.bodies["0"][0]]
    assert not await candidate.query("canary private-id")
    assert not await candidate.query("Browser session step")
    assert not await candidate.query("what when")


@pytest.mark.asyncio
async def test_repeated_snapshots_do_not_consume_all_positions_or_hide_distinct_values():
    source = trajectory("inventory 42", *(["inventory 43"] * 6))
    baseline = ArchiveIndex(limit=2)
    candidate = ArchiveIndex(limit=2, retrieval="body_bm25")
    for idx in (baseline, candidate):
        await idx.insert(source)
    assert [r["value"].splitlines()[-1] for r in await baseline.query("inventory")] == ["inventory 43"] * 2
    expected = ["inventory 43", "inventory 42"]
    assert [r["value"].splitlines()[-1] for r in await candidate.query("inventory")] == expected


@pytest.mark.asyncio
async def test_rare_token_and_retraction_use_only_active_records():
    idx = ArchiveIndex(limit=1, retrieval="body_bm25")
    await idx.insert(trajectory("inventory quartz", "inventory regular", "inventory regular regular"))
    assert "quartz" in (await idx.query("inventory quartz"))[0]["value"]
    now = datetime.now(timezone.utc)
    row, = await idx.store.search("archive", "quartz", now=now)
    await idx.store.retract("archive", row.id, "retracted", now)
    assert not await idx.query("quartz")
    assert idx.bodies[row.content_ref][0].endswith("quartz")


@pytest.mark.asyncio
async def test_phrases_prioritize_visible_labels_without_ranking_the_answer_template():
    idx = ArchiveIndex(limit=2, retrieval="phrase_bm25")
    await idx.insert(trajectory("Quartz booth\nCobalt plan", "Cobalt plan moved to the Quartz booth",
                                "Cobalt booth " * 14 + "Quartz plan " * 15, "final answer boxed"))
    query = 'Find "Quartz booth" and "Cobalt plan".'
    rows = await idx.query(query)
    assert len(rows) == 2 and all("Quartz booth" in r["value"] and "Cobalt plan" in r["value"] for r in rows)
    assert rows == await idx.query(query + r" Mark your final answer in \boxed{}.")
    assert not await idx.query(r"Missingitem? Your final answer should be wrapped in \boxed{}.")
    assert not await idx.query('"Browser session" "private-id" canary')
    with pytest.raises(ValueError):
        ArchiveIndex(retrieval="phrase_bm25", screenshots=".")


@pytest.mark.asyncio
async def test_phrase_ranking_cannot_recover_retracted_text_or_merge_distinct_steps():
    idx = ArchiveIndex(retrieval="phrase_bm25")
    await idx.insert(trajectory("glacier chart", "glacier", "chart"))
    assert "glacier chart" in (await idx.query('"glacier chart"'))[0]["value"]
    now = datetime.now(timezone.utc)
    old = next(r for r in await idx.store.list("archive", now=now) if r.content_ref == "0")
    await idx.store.retract("archive", old.id, "retracted", now)
    rows = await idx.query('"glacier chart"')
    assert len(rows) == 2 and all("glacier chart" not in r["value"] for r in rows)


def test_plugin_preserves_original_default_and_isolates_optional_strategy():
    methods = SimpleNamespace(METHODS=set(), build_memory_config=lambda args, root: None)
    registry = {}
    memory = SimpleNamespace(MEMORY_TYPES=registry, Memory=object,
                             register_memory=lambda cls: registry.setdefault(cls.memory_type, cls))
    args = SimpleNamespace(method="dara_archive")
    for opts, expected in (({}, {"limit": 5}),
                           ({"retrieval": "body_bm25"}, {"limit": 5, "retrieval": "body_bm25"}),
                           ({"retrieval": "phrase_bm25"}, {"limit": 5, "retrieval": "phrase_bm25"}),
                           ({}, {"limit": 5})):
        with installed(methods, memory, [], **opts):
            assert methods.build_memory_config(args, None)["memory_params"] == expected
        assert not registry and not methods.METHODS
    with pytest.raises(ValueError):
        ArchiveIndex(retrieval="unknown")
    with pytest.raises(ValueError):
        ArchiveIndex(retrieval="body_bm25", screenshots=".")
