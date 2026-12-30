"""Synthetic tests for private/public separation, source-only indexing and version gates."""
import json
from hashlib import sha256

import pytest

from environments.benchmarks.harness_product import official_bird as bird, official_gaia as gaia
from environments.benchmarks.harness_product.longmem_archive import ArchiveIndex, archived_summary


def test_authorized_gaia_export_reads_only_prompts(tmp_path, monkeypatch):
    pa = pytest.importorskip("pyarrow")
    pq = pytest.importorskip("pyarrow.parquet")
    path = tmp_path / gaia.META
    path.parent.mkdir(parents=True)
    rows = [{"task_id": key, "Question": "source " + key, "Level": level, "file_name": attach,
             "Final answer": "answer", "Annotator Metadata": "hidden"} for key, level, attach in
            [("c", "1", ""), ("b", "1", None), ("a", "1", ""), ("d", "1", ""), ("x", "2", ""), ("y", "1", "f")]]
    pq.write_table(pa.Table.from_pylist(rows), path)
    assert gaia.sample(tmp_path) == {k: "source " + k for k in "abc"}
    predictions = tmp_path / "private.jsonl"
    monkeypatch.setattr(gaia, "scorer", lambda _: lambda a, b: a == b)
    def predict(keys):
        predictions.write_text("".join(json.dumps({"task_id": k, "model_answer": "answer"}) + "\n" for k in keys))
    for keys in ("ab", "abcx", "abb"):
        predict(keys)
        with pytest.raises(ValueError):
            gaia.grade(tmp_path, predictions, None)
    predict("abc")
    assert all(gaia.grade(tmp_path, predictions, None).values())
    for key in "abc":
        receipt = tmp_path / key / "product-evidence.json"
        receipt.parent.mkdir()
        row = dict(task_id=key, question_sha256=sha256(("source " + key).encode()).hexdigest(), verified=True,
                   model_calls=[{}], reply_status="succeeded", preview_truncated=False, answer="answer")
        receipt.write_text(json.dumps(row))
    assert all(gaia.grade(tmp_path, tmp_path, None).values())
    for change in [{"preview_truncated": True}, {"verified": False}, {"question_sha256": "changed"}]:
        receipt.write_text(json.dumps(row | change))
        with pytest.raises(ValueError):
            gaia.grade(tmp_path, tmp_path, None)


def test_bird_rejects_unaligned_or_empty_hidden_tests(tmp_path):
    public = {"case": {"follow_up": {"query": "next"}}}
    hidden = {"sol_sql": ["synthetic"], "test_cases": ["synthetic"]}
    for wrong in ({}, {"case": hidden}, {"case": dict(hidden, follow_up={"test_cases": []})}):
        with pytest.raises(ValueError):
            bird.verify_tests(public, wrong)
    bird.verify_tests(public, {"case": dict(hidden, follow_up=hidden)})
    query = {"case": {"sol_sql": "synthetic", "test_cases": []}}
    bird.verify_tests({"case": {"category": "Query"}}, query)
    with pytest.raises(ValueError):
        bird.verify_tests({"case": {"category": "Management"}}, query)
    path = tmp_path / "rows.jsonl"
    path.write_text('{"instance_id":"x"}\n' * 2)
    with pytest.raises(ValueError, match="duplicate"):
        bird.records(path)


def test_dates_are_visible_without_private_question_metadata():
    a = archived_summary("Historical session 3, 2023/12/31.\nUser: hello")
    b = archived_summary("Historical session 4, 2024/01/02.\nUser: hello")
    assert a != b and "2023/12/31" in a and "2024/01/02" in b and "hello" in a


@pytest.mark.asyncio
async def test_archive_queries_only_public_evidence(tmp_path):
    trajectory = {"id": "private-trajectory", "outcome": "private-result",
                  "states": [{"thought": "private-thought", "accessibility_tree": "Orchard hours"}]}
    memory = ArchiveIndex()
    await memory.insert(trajectory)
    result = await memory.query("What are the orchard hours?")
    assert result and "Orchard" in result[0]["value"] and "private" not in str(result)
    assert await ArchiveIndex().query("orchard") == []
    with pytest.raises(ValueError):
        await memory.insert(trajectory)
    root = tmp_path / "screens"
    root.mkdir()
    (tmp_path / "outside.png").write_bytes(b"x")
    trajectory["states"][0]["screenshot"] = "../outside.png"
    with pytest.raises(ValueError):
        await ArchiveIndex(screenshots=root).insert(trajectory)
