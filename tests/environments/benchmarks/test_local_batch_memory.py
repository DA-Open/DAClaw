"""Catalog selection, trusted asset boundaries, and exact non-first memory generation."""
from contextlib import asynccontextmanager
from hashlib import sha256
import json
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
from zipfile import ZipFile

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from harness.runtime.models import ScriptedModelAdapter, result_step
from environments.benchmarks.harness_product import personal_m1, personal_m1_inputs as inputs


def _pin(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return sha256(data).hexdigest()


def _long(qid):
    return dict(question_id=qid, question_type="knowledge-update", question_date="2024/06/01",
                question=f"Retrieve {qid}?", answer="sealed-answer",
                haystack_dates=["2024/05/01"], haystack_sessions=[[{"role": "user", "content": f"Memory {qid}."}]])


def test_longmemeval_stream_stays_valid_across_block_boundaries(tmp_path, monkeypatch):
    path = tmp_path / "cases.json"
    rows = [_long('quoted "值" \\ , ] }'), _long("two")]
    monkeypatch.setattr(inputs, "_JSON_BLOCK", 11)
    path.write_text(json.dumps(rows, ensure_ascii=False, indent=2), encoding="utf-8")
    assert list(inputs.json_array(path)) == rows
    for invalid in ('[{"a":1},]', '[{"a":1} {}]', '[{"a":1}', '[{}] {}'):
        path.write_text(invalid, encoding="utf-8")
        with pytest.raises(ValueError):
            list(inputs.json_array(path))


def test_metadata_safe_yaml_and_bounded_reads(tmp_path, monkeypatch):
    from environments.benchmarks.harness_product import batch_memory as catalog

    _pin(tmp_path / "meta.yaml", b"!!python/object/apply:builtins.str ['not an allowed tag']")
    with pytest.raises(ValueError, match="invalid YAML"):
        catalog._document(tmp_path, "meta.yaml", yaml_document=True)
    _pin(tmp_path / "data.json", b'[{"allowed": true}]')
    monkeypatch.setattr(catalog, "_DOCUMENT_LIMIT", 5)
    with pytest.raises(ValueError, match="exceeds the allowed bound"):
        catalog._document(tmp_path, "data.json")


def test_persona_catalog_counts_declared_text_when_a_history_file_is_missing(tmp_path):
    from environments.benchmarks.harness_product import batch_memory as catalog
    from environments.benchmarks.harness_product.personal_m2_persona import CHAT_APPS, SOCIAL_APPS

    user = tmp_path / "backend/1"
    task = "chatbot_personalized_response"
    rows = [dict(query_id=key, task_type=task, ts=20, user_query="Which option would suit me?")
            for key in ("first", "second")]
    _pin(user / "test.json", json.dumps(rows).encode())
    for app in (*CHAT_APPS, *SOCIAL_APPS):
        _pin(user / f"{app}.json", b"[]")
    social = user / f"{SOCIAL_APPS[0]}.json"
    public_text = {"source_timestamp": 3, "is_dm": False,
                   "interaction_format": {"user_message": "A separately visible public reply"}}
    _pin(social, json.dumps([
        public_text | {"is_group_dm": True, "visibility": "private"},
        public_text | {"visibility": "unknown"},
        {key: value for key, value in public_text.items() if key != "is_dm"},
        {"source_timestamp": 4, "is_dm": False, "interaction_format": {"action_label": "Viewed"},
         "source_hashtags": ["malformed tag"], "content": {"caption": " "}},
    ]).encode())
    _pin(user / f"{CHAT_APPS[0]}.json", json.dumps([
        {"source_timestamp": 2, "conversation": [{"role": "user", "content": "Observed preference"}]},
        {"source_timestamp": 2, "ask_to_forget": True},
        {"source_timestamp": 10, "conversation": [{"role": "user", "content": "Eligible preference"}]},
    ]).encode())
    assert catalog.discover("personamem-v3", tmp_path).ids == ("1/first", "1/second")
    rows[0]["ts"] = 8
    _pin(user / "test.json", json.dumps(rows).encode())
    assert catalog.discover("personamem-v3", tmp_path).ids == ("1/second",)
    _pin(social, json.dumps([public_text | {"visibility": "public"}]).encode())
    assert catalog.discover("personamem-v3", tmp_path).ids == ("1/first", "1/second")
    (user / f"{SOCIAL_APPS[-1]}.json").unlink()
    index = catalog.discover("personamem-v3", tmp_path)
    assert index.ids == () and index.total == 2


def _mab(folder, monkeypatch, *, raw_id="same-qid"):
    split = "Accurate_Retrieval"
    path = folder / f"data/{split}-00000-of-00001.parquet"
    path.parent.mkdir()
    rows = []
    for number in range(2):
        rows.append(dict(context=f"Context {number}", questions=[f"Query from context {number}"],
                         answers=[["scorer-only"]], metadata=dict(source="ruler_qa1_fixture", qa_pair_ids=[raw_id])))
    pq.write_table(pa.Table.from_pylist(rows), path, row_group_size=1)
    monkeypatch.setattr(inputs, "MAB", {split: sha256(path.read_bytes()).hexdigest()})
    digest = _pin(folder / "upstream/utils/templates.py", b"def get_template(*args): return '{question}'\n")
    monkeypatch.setattr(inputs, "TEMPLATE_HASH", digest)
    return split, path


@pytest.mark.asyncio
@pytest.mark.parametrize("suite", ["longmemeval", "memoryagentbench"])
async def test_catalog_and_runner_use_non_first_selected_id(tmp_path, monkeypatch, suite):
    from environments.benchmarks.harness_product import batch_memory

    bank = tmp_path / "bank"
    folder = bank / "official" / suite
    folder.mkdir(parents=True)
    if suite == "longmemeval":
        data = json.dumps([_long("q-one"), _long("q-two")]).encode()
        monkeypatch.setattr(inputs, "LONG_HASH", _pin(folder / inputs.LONG_FILE, data))
        expected = ("q-one", "q-two")
        next_prompt = "Retrieve q-two?"
    else:
        split, path = _mab(folder, monkeypatch)
        expected = (f"{split}/0/same-qid", f"{split}/1/same-qid")
        next_prompt = "Query from context 1"
    catalog = batch_memory.discover(suite, folder)
    assert catalog.ids == expected and catalog.total == 2
    if suite == "memoryagentbench":
        assert catalog.inputs(expected[1:]) == ("upstream/utils/templates.py", path.relative_to(folder).as_posix())
    model = ScriptedModelAdapter([result_step("synthetic answer")])

    @asynccontextmanager
    async def offline(mode, cap):
        assert mode == "formal" and cap == 4
        yield model

    monkeypatch.setattr(personal_m1, "_model", offline)
    out = tmp_path / "run"
    assert await batch_memory.generate_memory(suite, bank, out, SimpleNamespace(task=expected[1], calls=4)) == (
        1, True, "hypotheses.jsonl")
    assert len(model.calls) == 1 and next_prompt in model.calls[0].goal
    row = json.loads((out / "hypotheses.jsonl").read_bytes())
    assert row.get("question_id", row.get("qa_pair_id")) == expected[1]
    assert "sealed-answer" not in str(model.calls) and "scorer-only" not in str(model.calls)
    assert not (out / "upstream-format").exists()


def test_linked_script_never_admitted(tmp_path, monkeypatch):
    from environments.benchmarks.harness_product import batch_memory

    folder = tmp_path / "input"
    folder.mkdir()
    _mab(folder, monkeypatch)
    target = folder / "upstream/utils/templates.py"
    target.rename(tmp_path / "outside.py")
    try:
        target.symlink_to(tmp_path / "outside.py")
    except OSError:
        if sys.platform != "win32":
            pytest.skip("test host cannot create symlinks")
        # Windows permits directory junctions without the symlink privilege.
        outside = tmp_path / "outside"
        outside.mkdir()
        (tmp_path / "outside.py").rename(outside / target.name)
        target.parent.rmdir()
        status = subprocess.run(
            ["cmd.exe", "/d", "/c", "mklink", "/J", str(target.parent), str(outside)],
            capture_output=True, check=False,
        )
        if status.returncode:
            pytest.skip("test host cannot create a directory junction")
    result = batch_memory.discover("memoryagentbench", folder)
    assert not result.ids and result.reason and not result.files


def test_native_catalog_accepts_only_pinned_archive_and_never_a_loose_tree(tmp_path, monkeypatch):
    from environments.benchmarks.harness_product import batch_memory

    folder = tmp_path / "input"
    folder.mkdir()
    name, rev, _ = batch_memory.NATIVE_ARCHIVES["pare"]
    prefix = "pare-" + rev
    path = folder / name
    with ZipFile(path, "w") as bundle:
        bundle.comment = rev.encode()
        bundle.writestr(prefix + "/LICENSE", "fixture")
        bundle.writestr(prefix + "/data/splits/full.txt", "task_one\ntask_two\n")
        bundle.writestr(prefix + "/pare/scenarios/benchmark/scenarios.py",
                        "register_scenario('task_one')\nregister_scenario('task_two')\n")
    assert not batch_memory.discover("pare", folder).ids
    pin = sha256(path.read_bytes()).hexdigest()
    monkeypatch.setitem(batch_memory.NATIVE_ARCHIVES, "pare", (name, rev, pin))
    catalog = batch_memory.discover("pare", folder)
    assert catalog.ids == ("task_one", "task_two") and catalog.pins == {name: pin}
    picked = batch_memory.prepare_native("pare", folder, ("task_two",))
    assert picked == folder / prefix and (picked / "LICENSE").is_file()
    with pytest.raises((ValueError, FileExistsError)):
        batch_memory.prepare_native("pare", folder, ("task_one",))


def test_catalog_never_executes_templates_and_rejects_unpinned_changes(tmp_path, monkeypatch):
    from environments.benchmarks.harness_product import batch_memory

    folder = tmp_path / "input"
    folder.mkdir()
    _mab(folder, monkeypatch)

    def unexpected(*args, **kwargs):
        pytest.fail("the catalog executed the template")

    monkeypatch.setattr(inputs.runpy, "run_path", unexpected)
    assert len(batch_memory.discover("memoryagentbench", folder).ids) == 2
    (folder / inputs.MAB_TEMPLATE).write_text("raise RuntimeError('untrusted')", encoding="utf8")
    assert not batch_memory.discover("memoryagentbench", folder).ids


def test_halo_materializes_only_selected_scenario_and_runtime(tmp_path, monkeypatch):
    from environments.benchmarks.harness_product import batch_memory

    name, revision, _ = batch_memory.NATIVE_ARCHIVES["halo"]
    prefix = "HALO-" + revision
    archive = tmp_path / name
    instance = "domains/example/instances/unit"
    public = {
        "benchmark_plan.json": "{}",
        "evaluation/runner.py": "raise RuntimeError('this metadata test never executes code')",
        f"{instance}/profile.json": "{}",
        f"{instance}/data/unit.txt": "fixture data",
        f"{instance}/scenarios/delay/first.json": "{}",
        f"{instance}/scenarios/delay/second.json": "{}",
        "eval_results/scoring-only.json": "{}",
    }
    with ZipFile(archive, "w") as bundle:
        bundle.comment = revision.encode()
        for path, body in public.items():
            bundle.writestr(f"{prefix}/{path}", body)
    monkeypatch.setitem(batch_memory.NATIVE_ARCHIVES, "halo", (name, revision, sha256(archive.read_bytes()).hexdigest()))
    assert batch_memory.discover("halo", tmp_path).ids == ("example/unit/first", "example/unit/second")
    source = batch_memory.prepare_native("halo", tmp_path, ("example/unit/second",))
    assert (source / f"{instance}/scenarios/delay/second.json").is_file()
    assert (source / f"{instance}/data/unit.txt").is_file() and (source / "evaluation/runner.py").is_file()
    assert not (source / f"{instance}/scenarios/delay/first.json").exists()
    assert not (source / "eval_results").exists()


def test_even_matching_pin_does_not_allow_zip_path_traversal(tmp_path, monkeypatch):
    from environments.benchmarks.harness_product import batch_memory

    name, revision, _ = batch_memory.NATIVE_ARCHIVES["pare"]
    path = tmp_path / name
    with ZipFile(path, "w") as bundle:
        bundle.comment = revision.encode()
        bundle.writestr(f"pare-{revision}/../ignored.py", "raise RuntimeError()")
    monkeypatch.setitem(batch_memory.NATIVE_ARCHIVES, "pare", (name, revision, sha256(path.read_bytes()).hexdigest()))
    assert not batch_memory.discover("pare", tmp_path).ids
    with pytest.raises(ValueError, match="unsafe archive"):
        batch_memory.prepare_native("pare", tmp_path, ("verified-case",))
    assert not (tmp_path / "ignored.py").exists()



def test_memoryagentbench_preserves_legacy_key_and_qualifies_other_context(tmp_path, monkeypatch):
    from environments.benchmarks.harness_product import batch_memory

    split, _ = _mab(tmp_path, monkeypatch, raw_id=inputs.MAB_FIRST)
    legacy = inputs.MAB_FIRST
    later = f"{split}/1/{legacy}"
    assert batch_memory.discover("memoryagentbench", tmp_path).ids == (legacy, later)
    first, second = [inputs.selected_memory_case("memoryagentbench", tmp_path, item) for item in (legacy, later)]
    assert first.questions[0].id == legacy and second.questions[0].id == later
    assert "Context 0" in first.chunks[0] and "Context 1" in second.chunks[0]
    with pytest.raises(ValueError, match="unknown"):
        inputs.selected_memory_case("memoryagentbench", tmp_path, f"{split}/0/{legacy}")
