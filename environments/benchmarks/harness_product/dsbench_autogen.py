"""Offline DSBench AutoGen workbook probes. Never mount labels or model credentials."""
import argparse
from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
from zipfile import ZipFile

from .native_data_inputs import DS_ARCHIVE, DS_REVIEWED_INPUTS, DS_SOURCE_SHA
from .official_data_sandbox import PYTHON, isolated

NOTEBOOK = "5d1747cefbb948e13e0a84ba0ebd032d6c2f2d09c3d3f3bce558c9629de1a1e9"
CHALLENGE = "00000034"
QUESTIONS = (1, 8, 16)
BASE = "DSBench-main/data_analysis/"
SHELL = f"""ulimit -f 32768
exec env -i PATH=/opt/harness/.venv/bin:/usr/local/bin:/usr/bin:/bin HOME=/tmp LANG=C.UTF-8 \\
    PYTHONPATH=/deps PYTHONDONTWRITEBYTECODE=1 OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1 \\
    {PYTHON} /source/probe.py"""


def digest(raw):
    return sha256(raw).hexdigest()


def stage(archive, question, folder):
    if question not in QUESTIONS or digest(archive.read_bytes()) != DS_SOURCE_SHA:
        raise ValueError("Unreviewed DSBench input")
    q = f"question{question}"
    with ZipFile(archive) as source:
        notebook = source.read(BASE + "eva_autogen_gpt.ipynb")
        if digest(notebook) != NOTEBOOK:
            raise ValueError("Unexpected AutoGen notebook")
        cells = json.loads(notebook)["cells"]
        # Only definitions from the audited notebook. Exclude output cells,
        # credentials, demos, all-task loops, labels and any grader files.
        code = "".join(cells[2]["source"]) + "\n\n" + "".join(cells[10]["source"])
        with ZipFile(BytesIO(source.read("DSBench-main/" + DS_ARCHIVE))) as sheets:
            root = "data/" + CHALLENGE + "/"
            book, = [n for n in sheets.namelist() if n.startswith(root) and n.lower().endswith(".xlsx")]
            files = {Path(n).name: sheets.read(n) for n in (book, root + "introduction.txt", root + q + ".txt")}
    name = Path(book).name
    body = files[name]
    text = files["introduction.txt"].decode().strip() + "\n\n" + files[q + ".txt"].decode().strip()
    public = dict(question=text, files=[dict(name=name, size=len(body), sha256=digest(body))])
    fingerprint = digest(json.dumps(public, sort_keys=True).encode())
    if fingerprint != DS_REVIEWED_INPUTS[CHALLENGE + "/" + q]:
        raise ValueError("Unbound workbook or public prompt")
    folder.mkdir(exist_ok=False)
    (folder / "official.py").write_bytes(code.encode())
    shutil.copyfile(Path(__file__).with_name("dsbench_autogen_runtime.py"), folder / "probe.py")
    public_dir = folder / "data" / CHALLENGE
    public_dir.mkdir(parents=True)
    for filename, raw in files.items():
        (public_dir / filename).write_bytes(raw)
    return dict(challenge=CHALLENGE, question=question, public_sha256=fingerprint,
                file=name, workbook_sha256=digest(body), notebook_sha256=NOTEBOOK,
                definitions_sha256=digest(code.encode()))


def probe(archive, dependencies, root, question):
    with TemporaryDirectory(dir=root) as tmp:
        source = Path(tmp) / "source"
        expected = stage(archive, question, source)
        raw = isolated(source, dependencies, SHELL, seconds=180)
    line, = [s for s in raw.splitlines() if s.startswith("DSBENCH_PROBE:")]
    result = json.loads(line.removeprefix("DSBENCH_PROBE:"))
    if (result["workbook_sha256"] != expected["workbook_sha256"]
            or result["notebook_workbook_sha256"] != expected["workbook_sha256"]
            or result["question"] != question or result["uid"] != 65534
            or not result["read_only_root"] or result["network_interfaces"] != ["lo"]
            or result["executor"] != "LocalCommandLineCodeExecutor" or result["cwd"] != "coding"
            or result["versions"]["autogen"] != "0.2.35"
            or result["model_requests"] or result["generated_programs"]):
        raise ValueError("Sandbox or workbook integrity failure")
    return {**expected, **result}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("archive", "dependencies", "out"):
        parser.add_argument("--" + name, type=Path, required=True)
    parser.add_argument("--question", type=int, choices=QUESTIONS, required=True)
    args = parser.parse_args()
    args.out.mkdir(parents=True, exist_ok=False)
    result = probe(args.archive, args.dependencies, args.out, args.question)
    with (args.out / "probe.json").open("x", encoding="utf8") as stream:
        json.dump(result, stream, ensure_ascii=False, indent=2)
    print("DSBench workbook probe", args.question, result["workbook_sha256"], result["shape"])


if __name__ == "__main__":
    main()
