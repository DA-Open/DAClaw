from hashlib import sha256
import json
from zipfile import ZipFile

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from environments.benchmarks.harness_product import batch_action, extended_m1, extended_tau2
from environments.benchmarks.harness_product import gaia2_native_data, miulife


def write(path, contents=b""):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(contents)
    return path


def parquet(path, columns):
    path.parent.mkdir(parents=True, exist_ok=True)
    pq.write_table(pa.table(columns), path)


def test_tau2_ignores_untrusted_extracted_tree_and_lists_multiple_bound_ids(tmp_path, monkeypatch):
    raw = json.dumps({"task_ids": ["3", "17"]}).encode()
    frame = {
        "cells": [{"domain": "retail", "language": "en"}],
        "task_subsets": {"retail": {"name": "retail_50", "sha256": sha256(raw).hexdigest()}},
    }
    archive = tmp_path / "source.zip"
    with ZipFile(archive, "w") as bundle:
        bundle.writestr("tau2-bench-main/data/tau2/benchmarks/text.json", json.dumps(frame))
        bundle.writestr("tau2-bench-main/data/tau2/task_subsets/retail_50.json", raw)
    pin = sha256(archive.read_bytes()).hexdigest()
    monkeypatch.setattr(extended_tau2, "ARCHIVE_SHA", pin)
    write(tmp_path / "upstream-text/src/tau2/__init__.py", b"raise RuntimeError")

    index = batch_action.discover("tau2", tmp_path)
    assert (index.split, index.ids, index.total) == ("retail/en", ("3", "17"), 2)
    assert index.inputs(index.ids) == ("source.zip",)
    assert index.pins == {"source.zip": pin}

    with archive.open("ab") as handle:
        handle.write(b"altered archive")
    assert batch_action.discover("tau2", tmp_path).ids == ()


@pytest.mark.parametrize("traversal", [False, True])
def test_prepare_tau2_verifies_zip_before_extracting_code(tmp_path, monkeypatch, traversal):
    archive = tmp_path / "official/tau2/source.zip"
    archive.parent.mkdir(parents=True)
    with ZipFile(archive, "w") as bundle:
        bundle.writestr("tau2-bench-main/src/tau2/__init__.py", "raise RuntimeError('never import at prepare')")
        bundle.writestr("tau2-bench-main/data/tau2/benchmarks/text.json", "{}")
        if traversal:
            bundle.writestr("tau2-bench-main/src/../../escape.py", "")
    monkeypatch.setattr(extended_tau2, "ARCHIVE_SHA", sha256(archive.read_bytes()).hexdigest())
    destination = archive.parent / "upstream-text"
    if traversal:
        with pytest.raises(ValueError, match="unsafe"):
            batch_action.prepare_tau2(tmp_path)
        assert not destination.exists()
    else:
        batch_action.prepare_tau2(tmp_path)
        assert (destination / "src/tau2/__init__.py").is_file()
        with pytest.raises(FileExistsError):
            batch_action.prepare_tau2(tmp_path)


def test_gaia2_projects_ids_from_pinned_ambiguity_only(tmp_path, monkeypatch):
    rel = "hf/data/ambiguity-test-00000-of-00001.parquet"
    data = tmp_path / rel
    parquet(data, {"scenario_id": ["sample-two", "sample-one"], "scenario": ["other", "secret"]})
    pin = sha256(data.read_bytes()).hexdigest()
    monkeypatch.setitem(gaia2_native_data.PARTITIONS, "ambiguity", pin)
    parquet(data.with_name("search-test-00000-of-00001.parquet"), {"scenario_id": ["search-only"]})
    index = batch_action.discover("gaia2-cli", tmp_path)
    assert index.ids == ("sample-two", "sample-one")
    assert index.inputs(index.ids) == (rel,)
    assert index.pins == {rel: pin}
    assert batch_action.discover("gaia2-cli", data.parent).ids == ()


def test_prepare_gaia2_copies_only_pinned_source_packages(tmp_path, monkeypatch):
    root = tmp_path / "snapshot"
    root.mkdir()
    archive = tmp_path / "authorized.zip"
    prefix = f"meta-agents-research-environments-{gaia2_native_data.SOURCE_COMMIT}/gaia2-cli/"
    with ZipFile(archive, "w") as bundle:
        bundle.writestr(prefix + "cli/gaia2_cli/__init__.py", "raise AssertionError('prepare does not execute')")
        bundle.writestr(prefix + "core/gaia2_core/__init__.py", "")
        bundle.writestr(prefix + "other/unrelated.py", "")
    monkeypatch.setenv("DARA_EVAL_GAIA2_ARCHIVE", str(archive))
    monkeypatch.setattr(gaia2_native_data, "_SOURCE_SHA", "0" * 64)
    with pytest.raises(ValueError, match="SHA256"):
        batch_action.prepare_gaia2(root)
    assert not list(root.iterdir())
    monkeypatch.setattr(gaia2_native_data, "_SOURCE_SHA", sha256(archive.read_bytes()).hexdigest())
    batch_action.prepare_gaia2(root)
    source = gaia2_native_data.source_path(root)
    assert (source / "cli/gaia2_cli/__init__.py").is_file()
    assert (source / "core/gaia2_core/__init__.py").is_file()
    assert not (source / "other").exists()


def test_gaia_manifest_is_not_a_task_and_only_eligible_text_ids_are_exposed(tmp_path):
    write(tmp_path / "metadata.json", b'{"gated":"auto","siblings":[{"rfilename":"2023/validation/f.txt"}]}')
    missing = batch_action.discover("gaia", tmp_path)
    assert missing.ids == () and missing.total == 0 and "授权" in missing.reason

    parquet(tmp_path / "2023/validation/metadata.parquet", {
        "task_id": ["b", "c", "a", "e"],
        "Question": ["private synthetic text"] * 4,
        "Level": [1, 2, 1, 1],
        "file_name": ["", "", "", "attachment.txt"],
    })
    index = batch_action.discover("gaia", tmp_path)
    assert (index.ids, index.total) == (("a", "b"), 4)
    assert index.inputs(index.ids) == ("2023/validation/metadata.parquet",)
    assert "判分" in index.reason


def test_miulife_reads_case_numbers_from_archive_inventory(tmp_path, monkeypatch):
    archive = tmp_path / "source.zip"
    with ZipFile(archive, "w") as bundle:
        for case in ("02-second", "07-seventh"):
            for leaf in ("index.ts", "rubric.ts", "task.md"):
                bundle.writestr(f"miu-life-bench-lite-main/cases/{case}/{leaf}", "synthetic")
        bundle.writestr("miu-life-bench-lite-main/cases/08-incomplete/task.md", "synthetic")
    pin = sha256(archive.read_bytes()).hexdigest()
    monkeypatch.setattr(miulife, "ARCHIVE", pin)
    index = batch_action.discover("miulife", tmp_path)
    assert index.ids == ("2", "7") and index.total == 2
    assert index.pins == {"source.zip": pin}


def test_agentabstain_exposes_only_the_pinned_complete_pair(tmp_path, monkeypatch):
    case = extended_m1._CASE
    rows = [{"pair_id": pair, "task_type": variant} for pair in (case, "catalog-only")
            for variant in ("act", "abstain")]
    manifest = write(tmp_path / "hf/tasks.jsonl", b"\n".join(json.dumps(row).encode() for row in rows))
    monkeypatch.setattr(extended_m1, "_AGENT_TASKS", sha256(manifest.read_bytes()).hexdigest())
    data = b'{"notes":[]}'
    monkeypatch.setitem(extended_m1._AGENT_STATES, case, sha256(data).hexdigest())
    states = tuple(f"hf/tasks/{case}/{variant}/initial_states/notes_and_reference.json"
                   for variant in ("act", "abstain"))
    write(tmp_path / states[0], data)
    assert batch_action.discover("agentabstain", tmp_path).ids == ()
    write(tmp_path / states[1], data)
    index = batch_action.discover("agentabstain", tmp_path)
    assert (index.ids, index.total) == ((case,), 2)
    assert index.inputs(index.ids) == ("hf/tasks.jsonl", *states)
    assert tuple(index.pins) == index.inputs(index.ids)


def test_appworld_only_lists_dev_entries_with_local_data_and_supported_apps(tmp_path):
    write(tmp_path / "data/datasets/dev.txt", b"abcd123_1\nabcd123_2\naaaa111_1\n")
    write(tmp_path / "data/datasets/test_normal.txt", b"abcd123_3\n")
    write(tmp_path / "data/version.txt")
    (tmp_path / "data/api_docs").mkdir()
    (tmp_path / "data/base_dbs").mkdir()
    for task, apps in (("abcd123_1", ["spotify"]), ("abcd123_2", ["file_system", "simple_note"]),
                       ("abcd123_3", ["spotify"]), ("aaaa111_1", ["venmo"])):
        write(tmp_path / f"data/tasks/{task}/specs.json", json.dumps({
            "instruction": "A synthetic instruction of a different shape for every task " + task
        }).encode())
        (tmp_path / f"data/tasks/{task}/dbs").mkdir()
        write(tmp_path / f"data/tasks/{task}/ground_truth/required_apps.json", json.dumps(apps).encode())
    index = batch_action.discover("appworld", tmp_path)
    assert (index.split, index.ids, index.total) == ("dev", ("abcd123_1", "abcd123_2"), 3)
    assert all("ground_truth" not in name for name in index.inputs(index.ids))
    assert "判分" in index.reason


def test_appworld_rejects_task_ids_with_path_segments(tmp_path):
    write(tmp_path / "data/datasets/dev.txt", b"../../elsewhere\n")
    index = batch_action.discover("appworld", tmp_path)
    assert index.ids == () and index.inputs(()) == ()
    assert "elsewhere" not in index.reason


def test_gaia2_desktop_partition_changes_invalidate_index_and_pin_only_selected_input(tmp_path, monkeypatch):
    from harness.contracts import Actor
    from harness.research_benchmarks import GAIA2_PARTITIONS, gaia2_case
    from scripts.harness.desktop_evaluations import DesktopEvaluations

    lab = DesktopEvaluations(Actor(scope_id="test", actor_id="demo"), tmp_path / "state", None, features=None)
    folder = tmp_path / "dataset"
    folder.mkdir()
    ref = lab.grant("dataset", str(folder))["ref"]
    monkeypatch.setattr(lab, "_dependencies", lambda suite: ({}, None))
    assert set(GAIA2_PARTITIONS) == set(gaia2_native_data.PARTITIONS)
    seen = set()
    for part in GAIA2_PARTITIONS:
        relative = f"hf/data/{part}-test-00000-of-00001.parquet"
        file = folder / relative
        parquet(file, {"scenario_id": ["same-id"], "scenario": [part]})
        monkeypatch.setitem(gaia2_native_data.PARTITIONS, part, sha256(file.read_bytes()).hexdigest())
        inspection = lab._inspect("gaia2-cli", ref, part)
        assert inspection["split"] == part and inspection["available"] == 1
        plan = lab._prepare("gaia2-cli", ref, None, 0, 1, "environment", "binding", part)
        assert plan.public["split"] == part and set(plan.inputs.files) == {relative}
        task, = plan.inputs.ids
        assert gaia2_case(task) == (part, "same-id") and task not in seen
        seen.add(task)
    default = lab._prepare("gaia2-cli", ref, None, 0, 1, "environment", "binding")
    assert default.public["split"] == "ambiguity" and default.inputs.ids == ("same-id",)
    with pytest.raises(ValueError):
        lab._inspect("gaia2-cli", ref, "../other")
    with pytest.raises(ValueError):
        batch_action.discover("gaia", folder, partition="search")
    (folder / relative).write_bytes(b"tampered")
    broken = batch_action.discover("gaia2-cli", folder, partition=part)
    assert broken.split == part and not broken.ids


@pytest.mark.asyncio
async def test_gaia2_generation_binds_selected_partition_and_grade(tmp_path, monkeypatch):
    from harness.research_benchmarks import selected_sample
    from environments.benchmarks.harness_product import gaia2_native_product, sample_run, sample_grade

    monkeypatch.setenv("DARA_EVAL_GAIA2_CLOCK", "clock")
    monkeypatch.setenv("DARA_EVAL_GAIA2_PYTHON", "/native-python")
    spec = selected_sample("gaia2-cli", "time/shared-id")
    native = dict(status="graded", graded=True, passed=True, native_verdict=True, soft_checks_without_model=0)
    report = dict(scenario_id="shared-id", partition="time", model_calls=1, status="submitted", native=native)

    async def solve(bank, out, partition, scenario, *args, **kwargs):
        assert (partition, scenario) == ("time", "shared-id")
        (out / "run.json").write_text(json.dumps(report))

    monkeypatch.setattr(gaia2_native_product, "solve", solve)
    result = await sample_run.generate("gaia2-cli", tmp_path, tmp_path, spec)
    assert result == (1, True, "run.json")
    assert sample_grade._native("gaia2-cli", spec.task, report) is True
    report["partition"] = "search"
    assert (await sample_run.generate("gaia2-cli", tmp_path, tmp_path, spec))[1] is False
    with pytest.raises(ValueError):
        sample_grade._native("gaia2-cli", spec.task, report)
    for malformed in ("unknown/id", "time/other/id", "time/../id", "/id", "time/"):
        with pytest.raises(ValueError):
            selected_sample("gaia2-cli", malformed)
