"""Invoke the pinned Verified grader in an isolated local scoring process."""
from contextlib import redirect_stderr, redirect_stdout
from hashlib import file_digest, sha256
import importlib.util
from io import BytesIO
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import signal
import socket
import subprocess
import sys
from tempfile import TemporaryDirectory
from xml.etree import ElementTree
from zipfile import ZipFile

from openpyxl import load_workbook
from openpyxl.cell.cell import MergedCell

from harness.tools.formula_workbook import _coordinate, _formula

from . import workbook

_COMMIT = "3f71185636520f659f1edf303bd1b4d5451bb46b"
_JUDGE = "SpreadsheetBench 2 Verified (pinned upstream evaluator)"
_SOURCE = {
    "evaluation/evaluation.py": "de58e68b630d4a30facd80e274159c9833be5afda09a13d8ad586d6e456a5c70",
    "evaluation/recalc.py": "1863f0439988a8ac6f8a4b6ba3450f8eba6d3294065dee13fbe9e023b0820d00",
    "evaluation/open_spreadsheet.py": "fabd90f3686612070d346451e165c5a319772c81267da8b6487461aab2b33403",
    "evaluation/root_failures.py": "8ad699d8115a873e77d21e77e9fb4ffb32302a50807b4366bc330a4b7d6c7ca4",
    "evaluation/datatables.py": "1e23052c4069981f77ec967a7abfc18a5bfcc97f5c0da13ce65dca9b07744b46",
    "harbor/oracle/apply_edits.py": "519011bdf7ee60977bade3195f38d93381b46cd19f4abb3284e61a0e357a65b8",
}
_OS_ENV = ("SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT", "TEMP", "TMP", "TMPDIR", "LANG", "LC_ALL")
_TIMEOUT = 150
_CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def _failure(reason):
    return {"passed": False, "graded": False, "judge": _JUDGE, "grader_commit": _COMMIT, "reason": reason}


def _run_grader(root, mode, submission=None):
    office = Path(os.environ.get("DARA_EVAL_SOFFICE", ""))
    if not office.is_absolute() or not office.is_file() or office.name.lower() not in {"soffice", "soffice.com"}:
        return _failure("set DARA_EVAL_SOFFICE to an absolute soffice or soffice.com path")
    repo = Path(__file__).resolve().parents[3]
    env = {key: os.environ[key] for key in _OS_ENV if key in os.environ}
    system = env.get("SYSTEMROOT") or env.get("WINDIR")
    os_path = str(Path(system) / "System32") if system else os.defpath
    env.update(DARA_EVAL_SOFFICE=str(office), PYTHONNOUSERSITE="1", PYTHONUTF8="1",
               PYTHONPATH=os.pathsep.join(map(str, (repo / "src", repo))),
               PATH=os.pathsep.join((str(office.parent), os_path)))
    if mode == "verified-host":
        lxml = importlib.util.find_spec("lxml")
        if not lxml or not lxml.origin:
            return _failure("lxml is required in the local grader Python environment")
        env["PYTHONPATH"] += os.pathsep + str(Path(lxml.origin).resolve().parents[1])
        env.update(PYTHONDONTWRITEBYTECODE="1", PYTHON_DOTENV_DISABLED="1")
    argv = [sys.executable, "-m", __name__, mode, str(root.resolve(strict=True))]
    if submission is not None:
        argv.append(str(submission))
    # environments imports shared tools before this module can initialize.
    with TemporaryDirectory(prefix="dara-sheet-home-", ignore_cleanup_errors=True) as home:
        env.update(HOME=home, USERPROFILE=home, TEMP=home, TMP=home, TMPDIR=home)
        if mode == "verified-host":
            env["DACLAW_HOME"] = str(Path(home) / ".daclaw")
        return _invoke(argv, repo, env, system)


def _invoke(argv, repo, env, system):
    # Under the POSIX scheduler, trial.grade already leads a dedicated session.
    # Keep the evaluator and UNO in it so a single cancellation reaches all
    # descendants. The scheduler owns the deadline for this whole session.
    managed = (os.name == "posix" and os.environ.get("DARA_EVAL_MANAGED_GRADE") == "1"
               and os.getsid(0) == os.getpid())
    with subprocess.Popen(argv, cwd=repo, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL, start_new_session=os.name != "nt" and not managed,
                          creationflags=_CREATE_NO_WINDOW) as process:
        try:
            output, _ = process.communicate(timeout=None if managed else _TIMEOUT)
        except subprocess.TimeoutExpired:
            if os.name == "nt":
                if system:
                    try:
                        subprocess.run([str(Path(system) / "System32" / "taskkill.exe"),
                                        "/PID", str(process.pid), "/T", "/F"], env=env, timeout=5,
                                       capture_output=True, creationflags=_CREATE_NO_WINDOW)
                    except (OSError, subprocess.TimeoutExpired):
                        pass
                if process.poll() is None:
                    process.kill()
            else:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            process.communicate()
            return _failure("grading timed out")
        if process.returncode != 0:
            return _failure("grading process failed")
    try:
        return json.loads(output)
    except ValueError:
        return _failure("invalid grader receipt")


def grade_submission(root: Path, out: Path) -> dict:
    submission = out.resolve(strict=True) / "submission.xlsx"
    if not submission.is_file() or submission.resolve() != submission:
        return _failure("submission.xlsx is missing or redirected")
    return _run_grader(root, "submission", submission)


def verify_controls(root: Path) -> dict:
    """Run the official oracle and two negative controls without exposing references."""
    return _run_grader(root, "controls")


def _source_tree(root):
    location = root / "sheet-grader"
    for name, expected in _SOURCE.items():
        file = location / name
        if file.resolve() != file or sha256(file.read_bytes().replace(b"\r\n", b"\n")).hexdigest() != expected:
            raise ValueError("upstream grader files do not match the pinned revision")
    return location


def _case_files(root, directory):
    category = directory / "Template"
    category.mkdir()
    with (root / "spreadsheet" / "verified.zip").open("rb") as stream:
        if file_digest(stream, "sha256").hexdigest() != workbook.ARCHIVE:
            raise ValueError("the Verified archive changed")
        with ZipFile(stream) as bundle:
            base = "spreadsheetbench-v2-verified/Template/"
            task = next(row for row in json.loads(bundle.read(base + "dataset.json")) if row["id"] == "11_02")
            for key, name in (("spreadsheet_path", "input.xlsx"), ("golden_response_path", "reference.xlsx")):
                member = PurePosixPath(task[key])
                if member.is_absolute() or ".." in member.parts:
                    raise ValueError("invalid Verified archive member")
                with bundle.open(base + member.as_posix()) as source, (category / name).open("xb") as target:
                    shutil.copyfileobj(source, target)
                task[key] = name
    if sha256((category / "input.xlsx").read_bytes()).hexdigest() != workbook.INPUT:
        raise ValueError("the Verified input changed")
    return task, category


def _validate_submission(submission, original):
    if submission.stat().st_size > 1_000_000:
        raise ValueError("submission is too large for this task")
    candidate = submission.read_bytes()
    with ZipFile(BytesIO(candidate)) as package:
        if sum(info.file_size for info in package.infolist()) > 2_000_000:
            raise ValueError("submission expands beyond the allowed size")
        for name in package.namelist():
            lower = name.lower()
            if any(part in lower for part in ("vbaproject", "externallink", "oleobject", "activex", "embedding")):
                raise ValueError("active documents and external links are not allowed")
            if lower.endswith(".rels") and any(
                rel.get("TargetMode", "").lower() == "external" for rel in ElementTree.fromstring(package.read(name))
            ):
                raise ValueError("external workbook relationships are not allowed")
    book = load_workbook(BytesIO(candidate), keep_links=False)
    if book.sheetnames != ["PPA"] or book.defined_names or book.active.defined_names:
        raise ValueError("submission includes unexpected sheets or defined names")
    sheet = load_workbook(original, keep_links=False).active
    if book.active.max_row > sheet.max_row or book.active.max_column > sheet.max_column:
        raise ValueError("submission falls outside the original worksheet bounds")
    for row in book.active.iter_rows():
        for cell in row:
            if cell.data_type == "f":
                original_cell = sheet[_coordinate(sheet, cell.coordinate)]
                if isinstance(original_cell, MergedCell) or original_cell.value is not None:
                    raise ValueError("a formula changes a protected cell")
                _formula(sheet, cell.value)


def _recalculate(recalc, office, files, *, hardened_host=False):
    if os.name == "nt":
        # The Windows UNO bridge reproduces a save failure even on a fabricated
        # workbook. Apply the upstream host conversion to all comparison files.
        profile_dir = Path(recalc._recalc_profile())
        if hardened_host:
            settings = profile_dir / "user/registrymodifications.xcu"
            tree = ElementTree.parse(settings)
            ns = "{http://openoffice.org/2001/registry}"
            item = ElementTree.SubElement(tree.getroot(), "item", {ns + "path": "/org.openoffice.Office.Common/Security/Scripting"})
            for key in ("DisableMacrosExecution", "DisableActiveContent", "BlockUntrustedRefererLinks"):
                prop = ElementTree.SubElement(item, "prop", {ns + "name": key, ns + "op": "fuse"})
                ElementTree.SubElement(prop, "value").text = "true"
            tree.write(settings, encoding="UTF-8", xml_declaration=True)
        profile = profile_dir.as_uri().removeprefix("file://")
        recalc._recalc_profile = lambda: profile
        recalc.find_soffice = lambda: str(office)
        recalc._HOST_TIMEOUT = 25

        def convert(paths):
            failed = []
            for path in paths:
                try:
                    recalc._convert_recalc_inplace([path])
                except RuntimeError:
                    failed.append(path)
            return failed

        recalc._lo_recalc_inplace = convert
        return recalc.recalc_files_inplace([str(path) for path in files]), "upstream host --convert-to"

    import open_spreadsheet as uno_engine

    uno_engine._soffice_bin = lambda: str(office)
    if not (office.parent / "python").is_file():
        raise RuntimeError("LibreOffice bundled UNO Python is required")

    def run_batch(paths):
        digests = {path: sha256(Path(path).read_bytes()).digest() for path in paths}
        try:
            if not uno_engine.start_libreoffice_service():
                return paths
            uno_engine.batch_open_files(paths)
        finally:
            uno_engine.stop_libreoffice_service()
        return [path for path, digest in digests.items()
                if sha256(Path(path).read_bytes()).digest() == digest]

    recalc._lo_recalc_inplace = run_batch
    return recalc.recalc_files_inplace([str(path) for path in files]), "upstream LibreOffice UNO"


def _grade_local(root, mode, submission, work):
    source = _source_tree(root)
    raw = work / "original"
    raw.mkdir()
    case, category = _case_files(root, raw)
    office = Path(os.environ["DARA_EVAL_SOFFICE"])
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    os.environ.update(SSB_UNO_PORT=str(port), SSB_UNO_PROFILE=(work / "lo-profile").as_uri().removeprefix("file://"))
    sys.path.insert(0, str(source / "evaluation"))
    import evaluation
    import recalc

    original, reference = (category / case[key] for key in ("spreadsheet_path", "golden_response_path"))
    if mode == "controls":
        oracle_file = work / "oracle.xlsx"
        formula_file = work / "oracle-formulas.xlsx"
        spec = importlib.util.spec_from_file_location("pinned_oracle", source / "harbor/oracle/apply_edits.py")
        oracle = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(oracle)
        oracle.main(original, reference, original, oracle_file, with_constants=True, filled_formats_only=True)
        oracle.main(original, reference, original, formula_file, filled_formats_only=True)
        from openpyxl import Workbook

        blank = Workbook()
        blank.active.title = "PPA"
        blank_file = work / "blank.xlsx"
        blank.save(blank_file)
        candidates = {"original": original, "blank": blank_file, "oracle": oracle_file, "oracle_formulas": formula_file}
    else:
        _validate_submission(submission, original)
        candidates = {"submission": submission}

    dataset = work / "dataset"
    shutil.copytree(category, dataset)
    evaluations = {}
    for kind, candidate in candidates.items():
        source_dir = work / (kind + "-source")
        source_dir.mkdir()
        basename = f"{case['id']}_output.xlsx"
        shutil.copyfile(candidate, source_dir / basename)
        comparison = work / (kind + "-recalc")
        shutil.copytree(source_dir, comparison)
        evaluations[kind] = (source_dir, comparison, comparison / basename)
    files = [dataset / original.name, dataset / reference.name, *(part[2] for part in evaluations.values())]
    failures, method = _recalculate(recalc, office, files)
    failed = set(map(Path, failures))
    recalc._record_failed(str(dataset), [str(path) for path in failed if path.parent == dataset])
    evaluation.DATA_ROOT = str(raw)

    version = subprocess.check_output(
        [str(office), "-env:UserInstallation=" + (work / "lo-version").as_uri(), "--headless", "--version"],
        text=True, timeout=5, creationflags=_CREATE_NO_WINDOW,
    )
    match = re.search(r"LibreOffice (\d+(?:\.\d+)+)", version)
    if match is None:
        raise ValueError("could not identify the LibreOffice build")
    results = {}
    for kind, (source_dir, comparison, output) in evaluations.items():
        recalc._record_failed(str(comparison), [str(output)] if output in failed else [])
        score, _ = evaluation.process_single_item(
            case, str(dataset), str(comparison), {}, "Template", emit_cells=False,
            orig_outputs_dir=str(source_dir),
        )
        graded = score.get("graded", True)
        results[kind] = {"passed": graded and score["accuracy"] == 1.0, "graded": graded, "judge": _JUDGE,
                         "grader_commit": _COMMIT, "libreoffice": match.group(1), "recalc_method": method,
                         "official_environment": False}
    if mode == "submission":
        return results["submission"]
    return {"passed": all(results[kind]["passed"] for kind in ("oracle", "oracle_formulas")) and
            all(results[kind]["graded"] and not results[kind]["passed"] for kind in ("original", "blank")),
            "judge": _JUDGE, "controls": results}


def _main():
    mode, root, *paths = sys.argv[1:]
    try:
        with TemporaryDirectory(prefix="dara-sheet-grade-", ignore_cleanup_errors=True) as directory, open(
            os.devnull, "w",
        ) as sink, redirect_stdout(sink), redirect_stderr(sink):
            os.environ.update(HOME=directory, USERPROFILE=directory, TEMP=directory, TMP=directory, TMPDIR=directory)
            submission = Path(paths[0]) if paths else None
            if mode == "verified-host":
                if os.name != "nt":
                    raise ValueError("the Verified host runner is Windows-only")
                from .sheet_batch_grader import _grade_local as grade_verified

                result = grade_verified(Path(root), Path(directory), "grade", [str(submission)], host=True)
            else:
                result = _grade_local(Path(root), mode, submission, Path(directory))
    except (Exception, SystemExit) as exc:
        result = _failure(f"grading stopped ({type(exc).__name__})")
    print(json.dumps(result))


if __name__ == "__main__":
    _main()
