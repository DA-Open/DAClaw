"""Provision one pinned Verified input and exercise a copy, without a judge or labels."""
from hashlib import sha256
from io import BytesIO
import json
import math
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from zipfile import ZipFile

from .inputs import Unsupported

ARCHIVE = "217f73179be93137f0c56e33c926e2ac9501398b6db506d2f14c017912d06d1c"
INPUT = "d733e6844325021a6e50ffababd375b87b7ee61d24a3e638be2512c823abbce5"
SAMPLE = "Template/11_02"


def provision(root):
    directory = root / "spreadsheet"
    archive = directory / "verified.zip"
    if sha256(archive.read_bytes()).hexdigest() != ARCHIVE:
        raise ValueError("unexpected Verified archive")
    with ZipFile(archive) as bundle:
        base = "spreadsheetbench-v2-verified/Template/"
        rows = json.loads(bundle.read(base + "dataset.json"))
        sample = next(item for item in rows if item["id"] == "11_02")
        data = bundle.read(base + sample["spreadsheet_path"])
    if sha256(data).hexdigest() != INPUT:
        raise ValueError("unexpected workbook")
    for name in ("input.xlsx", "case.json"):
        if (directory / name).exists():
            raise FileExistsError(name)
    with (directory / "input.xlsx").open("xb") as target:
        target.write(data)
    with (directory / "case.json").open("x", encoding="utf-8") as target:
        json.dump(dict(id=SAMPLE, instruction=sample["instruction"], sha256=INPUT), target)


def original(root):
    directory = root / "spreadsheet"
    for name in ("case.json", "input.xlsx"):
        path = directory / name
        if not path.is_file() or path.resolve() != path or path.stat().st_size > 8_000_000:
            raise Unsupported("missing trusted sample")
    descriptor = json.loads((directory / "case.json").read_text(encoding="utf-8-sig"))
    raw = (directory / "input.xlsx").read_bytes()
    if descriptor.get("id") != SAMPLE or descriptor.get("sha256") != INPUT or sha256(raw).hexdigest() != INPUT:
        raise ValueError("sample changed")
    return raw


def _numeric_cells(source):
    return [cell for row in source for cell in row if type(cell.value) in (float, int)][:3]


def probe(raw):
    from openpyxl import load_workbook
    from openpyxl.utils import quote_sheetname

    book = load_workbook(BytesIO(raw))
    source = book.active
    cells = _numeric_cells(source)
    if len(cells) < 2:
        raise ValueError("no numeric inputs")
    refs = ",".join(f"{quote_sheetname(source.title)}!{cell.coordinate}" for cell in cells)
    return book, f"=SUM({refs})", math.fsum(cell.value for cell in cells)


def analysis_input(raw):
    """Tabular view of input cells only. The PPA template has no header row."""
    from openpyxl import Workbook

    source, _, _ = probe(raw)
    cells = _numeric_cells(source.active)
    book = Workbook()
    book.active.title = "first"
    for sheet, part in ((book.active, cells[:1]), (book.create_sheet("rest"), cells[1:])):
        sheet.append(["cell", "amount"])
        for cell in part:
            sheet.append([cell.coordinate, cell.value])
    stream = BytesIO()
    book.save(stream)
    return stream.getvalue()


def check(out):
    from openpyxl import load_workbook

    raw = (out / "source.xlsx").read_bytes()
    if sha256(raw).hexdigest() != INPUT:
        return False
    before, formula, expected = probe(raw)
    after = load_workbook(out / "edited.xlsx")
    if after.sheetnames != [*before.sheetnames, "DaraCheck"] or after["DaraCheck"]["A1"].value != formula:
        return False
    for sheet in before:
        if list(sheet.values) != list(after[sheet.title].values):
            return False
    cached = load_workbook(out / "recalculated.xlsx", data_only=True)["DaraCheck"]["A1"].value
    return type(cached) in (int, float) and math.isclose(cached, expected, abs_tol=1e-9)


def exercise(root, out):
    binary = Path(os.environ.get("DARA_EVAL_SOFFICE", ""))
    if not binary.is_absolute() or not binary.is_file() or binary.name.lower() not in {"soffice.com", "soffice"}:
        raise Unsupported("missing office binary")
    raw = original(root)
    book, formula, _ = probe(raw)
    (out / "source.xlsx").write_bytes(raw)
    book.create_sheet("DaraCheck")["A1"] = formula
    book.save(out / "edited.xlsx")
    with TemporaryDirectory(dir=out, ignore_cleanup_errors=True) as tmp:
        work = Path(tmp)
        subprocess.run([str(binary), "-env:UserInstallation=" + (work / "profile").as_uri(),
                        "--headless", "--nologo", "--nodefault", "--norestore",
                        "--convert-to", "xlsx", "--outdir", str(work), str(out / "edited.xlsx")],
                       cwd=work, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                       check=True, timeout=45, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        (work / "edited.xlsx").rename(out / "recalculated.xlsx")
    if original(root) != raw:
        raise ValueError("original file changed")
    return {"sample": SAMPLE, "input_sha256": INPUT, "probe_formula": formula}
