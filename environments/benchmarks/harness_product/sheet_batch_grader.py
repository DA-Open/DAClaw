"""Independent native Verified adjudication with an offline UNO network namespace."""

from contextlib import redirect_stderr, redirect_stdout
from hashlib import sha256
from importlib.util import module_from_spec, spec_from_file_location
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
from zipfile import ZipFile

from .sheet_batch import _MAX_REPLY, _command, _member, _row, _verified_zip
from .sheet_batch_workbook import _MAIN, _formula, _sheet_parts, _xml, WorkbookView, check_package
from .sheet_trial_grader import _COMMIT, _JUDGE, _recalculate, _run_grader, _source_tree

_REQUIRED_VERSION = "26.8.1.1"
_HOST_VERSION = "26.2.1.2"
_TIMEOUT = 540
_ENV_BIN = "/usr/bin:/bin:/usr/sbin:/sbin"
_DIGEST = re.compile("[0-9a-f]{64}")
_HOST_PARTS = re.compile(
    r"\[Content_Types\]\.xml|_rels/\.rels|docProps/(?:app|core)\.xml"
    r"|xl/(?:workbook|styles|sharedStrings|calcChain)\.xml|xl/_rels/workbook\.xml\.rels"
    r"|xl/theme/theme[0-9]+\.xml|xl/worksheets/sheet[0-9]+\.xml"
)
_HOST_METHOD = "upstream host --convert-to"
_UNO_METHOD = "upstream LibreOffice UNO"


def _ungraded(reason):
    return {"graded": False, "passed": False, "denominator": 0, "leaderboard": False,
            "judge": _JUDGE, "reason": reason}


def _dependency(value, *, directory=False):
    path = Path(value)
    if not path.is_absolute():
        raise ValueError("LibreOffice dependency paths must be absolute")
    path = path.resolve(strict=True)
    if not (path.is_dir() if directory else path.is_file() and os.access(path, os.X_OK)):
        raise ValueError("LibreOffice dependency is unavailable")
    return path


def runtime_status(environ=None):
    environ = os.environ if environ is None else environ
    if os.name == "nt":
        office = Path(environ.get("DARA_EVAL_SOFFICE", ""))
        if (office.is_absolute() and not office.drive.startswith("\\\\") and office.name.lower() == "soffice.com"
                and office.is_file()):
            return {"ready": True, "method": _HOST_METHOD, "required_version": _HOST_VERSION}
        return {"ready": False, "reason": "configure DARA_EVAL_SOFFICE with an absolute soffice.com path"}
    if not sys.platform.startswith("linux"):
        return {"ready": False, "reason": "macOS native grading is unavailable; use isolated Linux/WSL UNO"}
    _, reason = _uno_dependencies(environ)
    return ({"ready": False, "reason": reason} if reason else
            {"ready": True, "method": _UNO_METHOD, "required_version": _REQUIRED_VERSION})


def _uno_dependencies(environ=None):
    environ = os.environ if environ is None else environ
    unshare = shutil.which("unshare", path=_ENV_BIN)
    ip = shutil.which("ip", path=_ENV_BIN)
    if not unshare or not ip:
        return None, "Linux unshare and ip are required to isolate native grading"
    try:
        office = _dependency(environ.get("DARA_EVAL_SOFFICE", ""))
        if office.name != "soffice":
            raise ValueError("expected the LibreOffice program path")
        _dependency(str(office.parent / "python"))
        library = environ.get("DARA_EVAL_LO_LIBRARY_PATH")
        library = str(_dependency(library, directory=True)) if library else None
    except (OSError, ValueError):
        return None, "configure the absolute soffice path, bundled UNO Python and any library directory"
    return (unshare, ip, office, library), None


def run(root, mode, *, out=None, partition=None, task_id=None):
    """Give only whitelisted configuration and no model credentials to the grader."""
    if os.name == "nt" and mode == "grade":
        status = runtime_status()
        if not status["ready"]:
            return _ungraded(status["reason"])
        return _run_grader(root, "verified-host", out.resolve(strict=True))
    if not sys.platform.startswith("linux"):
        return _ungraded("these controls require isolated Linux/WSL UNO" if os.name == "nt"
                         else runtime_status()["reason"])
    deps, reason = _uno_dependencies()
    if reason:
        return _ungraded(reason)
    unshare, ip, office, library = deps
    repo = Path(__file__).resolve().parents[3]
    args = [str(out.resolve())] if mode == "grade" else [partition, task_id]
    with TemporaryDirectory(prefix="dara-sheet-batch-", ignore_cleanup_errors=True) as name:
        home = Path(name)
        env = {
            "PATH": str(office.parent) + ":" + _ENV_BIN, "LANG": "C.UTF-8",
            "PYTHONPATH": os.pathsep.join((str(repo / "src"), str(repo))),
            "PYTHONDONTWRITEBYTECODE": "1", "PYTHONNOUSERSITE": "1", "PYTHON_DOTENV_DISABLED": "1",
            "HOME": name, "USERPROFILE": name, "TMPDIR": name, "TMP": name, "TEMP": name,
            "DACLAW_HOME": str(home / ".daclaw"),
            "DARA_EVAL_SOFFICE": str(office),
        }
        if library:
            env["LD_LIBRARY_PATH"] = library
        argv = [unshare, "--user", "--map-root-user", "--net", "--",
                sys.executable, "-m", __spec__.name, ip, name, str(root.resolve()), mode, *args]
        process = None
        try:
            process = subprocess.Popen(argv, cwd=home, env=env, start_new_session=True,
                                       stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
            stdout, _ = process.communicate(timeout=_TIMEOUT)
            if process.returncode != 0:
                return _ungraded("isolated native grading process failed to start or finish")
            return json.loads(stdout)
        except subprocess.TimeoutExpired:
            return _ungraded("native grading timed out")
        except (OSError, ValueError):
            return _ungraded("invalid native grading process result")
        finally:
            if process is not None:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                process.wait()


def _submission(out):
    receipt, candidate = out / "submission.json", out / "submission.xlsx"
    if any(path.is_symlink() or not path.is_file() for path in (receipt, candidate)):
        raise ValueError("invalid submission files")
    if receipt.stat().st_size > 1024 or candidate.stat().st_size > 28_000_000:
        raise ValueError("submission exceeds its size limit")
    manifest = json.loads(receipt.read_bytes())
    if set(manifest) != {"partition", "task_id", "calls", "input_sha256", "submission_sha256"}:
        raise ValueError("invalid submission receipt")
    if type(manifest["calls"]) is not int or not 1 <= manifest["calls"] <= 24:
        raise ValueError("invalid model call count")
    for key in ("input_sha256", "submission_sha256"):
        if not isinstance(manifest[key], str) or _DIGEST.fullmatch(manifest[key]) is None:
            raise ValueError("invalid submission hash")
    payload = candidate.read_bytes()
    if manifest["submission_sha256"] != sha256(payload).hexdigest():
        raise ValueError("submission changed after it was sealed")
    with ZipFile(BytesIO(payload)) as archive:
        check_package(archive)
    return manifest, payload


def _version(office, work):
    outcome = subprocess.check_output(
        [str(office), "-env:UserInstallation=" + (work / "lo-version").as_uri(), "--headless", "--version"],
        text=True, timeout=12,
    )
    match = re.search(r"LibreOffice (\d+(?:\.\d+)+)", outcome)
    return match.group(1) if match else None


def _host_workbook(raw):
    """Admit plain XLSX packages to Windows conversion. Other files are left ungraded here."""
    if not 0 < len(raw) <= 1_000_000:
        raise ValueError("host workbook exceeds the reviewed size limit")
    with ZipFile(BytesIO(raw)) as package:
        check_package(package)
        if sum(item.file_size for item in package.infolist()) > 2_000_000:
            raise ValueError("host workbook exceeds the reviewed size limit")
        sheets = {sheet.casefold() for sheet in _sheet_parts(package)}
        members = set(package.namelist())
        for name in members:
            if not _HOST_PARTS.fullmatch(name):
                raise ValueError("package part requires isolated UNO")
            for node in _xml(package.read(name)).iter():
                if not isinstance(node.tag, str):
                    continue
                tag = node.tag.rsplit("}", 1)[-1].casefold()
                if tag == "relationship":
                    target = node.get("Target", "")
                    path = PurePosixPath(target.lstrip("/"))
                    base = "xl/" if name == "xl/_rels/workbook.xml.rels" and not target.startswith("/") else ""
                    if (node.get("TargetMode", "").casefold() not in {"", "internal"}
                            or target.startswith("//") or ".." in path.parts or base + path.as_posix() not in members):
                        raise ValueError("host grading permits relationships only to existing package parts")
                if tag in {"definedname", "hyperlink"} or "formula" in tag:
                    raise ValueError("expression requires isolated UNO")
                if tag == "f":
                    kind = node.get("t")
                    if (node.tag != _MAIN + "f" or kind not in {None, "normal", "shared", "array"}
                            or (not node.text and kind != "shared")):
                        raise ValueError("host grading requires ordinary internal formulas")
                    if node.text:
                        _formula("=" + node.text, sheets)


def _host_replay(out, original, candidate):
    from .batch_data import _path
    from .local_sheet import _EDIT_RECORD

    with _path(out, _EDIT_RECORD).open("rb") as stream:
        edit = _command(stream.read(4 * _MAX_REPLY + 1).decode("utf-8"))
    if set(edit) != {"action", "edits"} or edit["action"] != "edit":
        raise ValueError("host grading requires a recorded cell edit")
    view = WorkbookView(original)
    try:
        if view.patched(edit["edits"]) != candidate:
            raise ValueError("host submission differs from the validated edits")
    finally:
        view.close()


def _task_books(root, partition, task_id):
    with _verified_zip(root) as archive:
        row = _row(archive, partition, task_id)
        original = _member(archive, partition, row["spreadsheet_path"])
        reference = _member(archive, partition, row["golden_response_path"], limit=44_000_000)
    return row, original, reference


def _grade_local(root, work, mode, args, *, host=False):
    if mode == "grade":
        submitted, payload = _submission(Path(args[0]))
        partition, task_id = submitted["partition"], submitted["task_id"]
    else:
        partition, task_id = args
    if host:
        from .local_sheet import _grader_sources, _task

        _task(root, partition + "/" + task_id)
        _grader_sources(root / "sheet-grader", staged=True)
    source = _source_tree(root)
    row, original, reference = _task_books(root, partition, task_id)
    for book in (original, reference):
        with ZipFile(BytesIO(book)) as package:
            check_package(package)
    if mode == "grade" and submitted["input_sha256"] != sha256(original).hexdigest():
        return _ungraded("submission input hash does not match the pinned task")

    if host:
        for book in (original, reference, payload):
            try:
                _host_workbook(book)
            except ValueError:
                return _ungraded("workbook is outside the Windows host subset; use isolated Linux/WSL UNO")
        try:
            _host_replay(Path(args[0]), original, payload)
        except (OSError, ValueError):
            return _ungraded("Windows grading requires a submission reproduced by its validated cell edits")
    office = Path(os.environ["DARA_EVAL_SOFFICE"])
    version = _version(office, work)
    required = _HOST_VERSION if host else _REQUIRED_VERSION
    if version != required:
        return {**_ungraded("grading requires LibreOffice " + required), "libreoffice": version}

    raw = work / "original"
    category = raw / partition
    category.mkdir(parents=True)
    original_path, reference_path = category / "input.xlsx", category / "reference.xlsx"
    original_path.write_bytes(original)
    reference_path.write_bytes(reference)
    case = {"id": task_id, "instruction": row["instruction"], "answer_position": row["answer_position"],
            "spreadsheet_path": original_path.name, "golden_response_path": reference_path.name}

    if not host:
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            port = listener.getsockname()[1]
        os.environ.update(SSB_UNO_PORT=str(port), SSB_UNO_PROFILE=(work / "lo-profile").as_uri().removeprefix("file://"))
    sys.path.insert(0, str(source / "evaluation"))
    import evaluation
    import recalc

    if mode == "grade":
        candidates = {"submission": payload}
    else:
        spec = spec_from_file_location("pinned_oracle", source / "harbor/oracle/apply_edits.py")
        oracle = module_from_spec(spec)
        spec.loader.exec_module(oracle)
        output = work / "oracle.xlsx"
        oracle.main(original_path, reference_path, original_path, output, with_constants=True,
                    filled_formats_only=partition in ("Financial_Model", "Template"))
        candidates = {"original": original, "upstream_oracle": output.read_bytes()}

    dataset = work / "comparison"
    shutil.copytree(category, dataset)
    result_dirs = {}
    basename = f"{task_id}_output.xlsx"
    for name, workbook in candidates.items():
        candidate_dir = work / (name + "-candidate")
        candidate_dir.mkdir()
        (candidate_dir / basename).write_bytes(workbook)
        comparison_dir = work / (name + "-recalc")
        shutil.copytree(candidate_dir, comparison_dir)
        result_dirs[name] = candidate_dir, comparison_dir

    files = [dataset / original_path.name, dataset / reference_path.name]
    files.extend(comparison / basename for _, comparison in result_dirs.values())
    failures, method = _recalculate(recalc, office, files, hardened_host=host)
    if host and failures:
        return _ungraded("Windows host conversion did not recalculate all three workbooks")
    failed = set(map(Path, failures))
    recalc._record_failed(str(dataset), [str(path) for path in failed if path.parent == dataset])
    evaluation.DATA_ROOT = str(raw)
    result = {"partition": partition, "task_id": task_id, "judge": _JUDGE, "grader_commit": _COMMIT,
              "libreoffice": version, "recalc_method": method, "network_isolated": not host, "leaderboard": False,
              "official_environment": False}
    results = {}
    for name, (candidate_dir, comparison_dir) in result_dirs.items():
        output = comparison_dir / basename
        recalc._record_failed(str(comparison_dir), [str(output)] if output in failed else [])
        calls = {task_id: submitted["calls"]} if mode == "grade" else {}
        score, _ = evaluation.process_single_item(case, str(dataset), str(comparison_dir), calls, partition,
                                                  emit_cells=False, orig_outputs_dir=str(candidate_dir))
        graded = score.get("graded", True)
        results[name] = {"graded": graded, "passed": graded and score["accuracy"] == 1.0,
                         "recalc_failed": bool(score.get("recalc_failed"))}
    if mode == "grade":
        return {**result, **results["submission"], "denominator": int(results["submission"]["graded"]),
                "submission_sha256": submitted["submission_sha256"]}
    return {**result, "controls": results,
            "controls_valid": all(item["graded"] and not item["recalc_failed"] for item in results.values())
            and not results["original"]["passed"] and results["upstream_oracle"]["passed"]}


def _main():
    ip, work, root, mode, *args = sys.argv[1:]
    try:
        with open(os.devnull, "w") as sink, redirect_stdout(sink), redirect_stderr(sink):
            subprocess.run([ip, "link", "set", "lo", "up"], stdout=sink, stderr=sink, check=True, timeout=5)
            result = _grade_local(Path(root), Path(work), mode, args)
    except (Exception, SystemExit) as exc:
        result = _ungraded(f"native grading stopped ({type(exc).__name__})")
    print(json.dumps(result))


if __name__ == "__main__":
    _main()
