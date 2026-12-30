from io import BytesIO
import json
from zipfile import ZipFile

import pytest

from environments.benchmarks.harness_product import dsbench_autogen as ds


def test_staging_excludes_answers_and_all_other_questions(tmp_path, monkeypatch):
    items = BytesIO()
    with ZipFile(items, "w") as z:
        for name, content in {"book.xlsx": "public", "introduction.txt": "intro",
                              "question1.txt": "task", "question8.txt": "unrelated",
                              "answer1.txt": "hidden"}.items():
            z.writestr(f"data/{ds.CHALLENGE}/{name}", content)
    cells = [{"source": ["unused"], "outputs": ["hidden"]} for _ in range(12)]
    for i in (2, 10):
        cells[i]["source"] = ["# definitions only"]
    notebook = json.dumps(dict(cells=cells)).encode()
    archive = tmp_path / "fixture.zip"
    with ZipFile(archive, "w") as z:
        z.writestr(ds.BASE + "eva_autogen_gpt.ipynb", notebook)
        z.writestr(ds.BASE + "data_old.zip", items.getvalue())
        z.writestr(ds.BASE + "data.json", "hidden")
        z.writestr(ds.BASE + "compute_answer.py", "hidden")
    monkeypatch.setattr(ds, "DS_SOURCE_SHA", ds.digest(archive.read_bytes()))
    monkeypatch.setattr(ds, "NOTEBOOK", ds.digest(notebook))
    public = dict(question="intro\n\ntask", files=[dict(name="book.xlsx", size=6, sha256=ds.digest(b"public"))])
    monkeypatch.setattr(ds, "DS_REVIEWED_INPUTS", {f"{ds.CHALLENGE}/question1":
                        ds.digest(json.dumps(public, sort_keys=True).encode())})
    folder = tmp_path / "source"
    result = ds.stage(archive, 1, folder)
    assert result["workbook_sha256"] == ds.digest(b"public")
    assert {p.name for p in folder.rglob("*") if p.is_file()} == {
        "probe.py", "official.py", "introduction.txt", "question1.txt", "book.xlsx",
    }
    assert (folder / "official.py").read_text() == "# definitions only\n\n# definitions only"
    with pytest.raises(ValueError, match="Unreviewed"):
        ds.stage(archive, 3, tmp_path / "other")
    archive.write_bytes(b"changed")
    with pytest.raises(ValueError, match="Unreviewed"):
        ds.stage(archive, 1, tmp_path / "changed")


def test_probe_rejects_unisolated_execution(tmp_path, monkeypatch):
    monkeypatch.setattr(ds, "stage", lambda *args: dict(workbook_sha256="123"))
    data = dict(workbook_sha256="123", notebook_workbook_sha256="123", question=1,
                uid=65534, network_interfaces=["lo", "eth0"], read_only_root=True)
    monkeypatch.setattr(ds, "isolated", lambda *args, **kwargs: "DSBENCH_PROBE:" + json.dumps(data))
    with pytest.raises(ValueError, match="integrity"):
        ds.probe(None, None, tmp_path, 1)
