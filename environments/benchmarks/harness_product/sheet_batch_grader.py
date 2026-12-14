"""Independent native Verified adjudication with an offline UNO network namespace."""

from contextlib import redirect_stderr, redirect_stdout
from hashlib import sha256
from importlib.util import module_from_spec, spec_from_file_location
from io import BytesIO
import json
import os
from pathlib import Path
import re
import shutil
import signal
import socket
import subprocess
import sys
from tempfile import TemporaryDirectory
from zipfile import ZipFile

from .sheet_batch import _member, _row, _verified_zip
from .sheet_batch_workbook import check_package
from .sheet_trial_grader import _COMMIT, _JUDGE, _recalculate, _source_tree

_REQUIRED_VERSION = "26.8.1.1"
_TIMEOUT = 540
_ENV_BIN = "/usr/bin:/bin:/usr/sbin:/sbin"
_DIGEST = re.compile("[0-9a-f]{64}")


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


def run(root, mode, *, out=None, partition=None, task_id=None):
    """Give only whitelisted configuration and no model credentials to the grader."""
    if not sys.platform.startswith("linux"):
        return _ungraded("native grading requires Linux or WSL and its pinned LibreOffice")
    unshare = shutil.which("unshare", path=_ENV_BIN)
    ip = shutil.which("ip", path=_ENV_BIN)
    if not unshare or not ip:
        return _ungraded("Linux unshare and ip are required to isolate native grading")
    try:
        office = _dependency(os.environ.get("DARA_EVAL_SOFFICE", ""))
        if office.name != "soffice":
            raise ValueError("expected the LibreOffice program path")
        _dependency(str(office.parent / "python"))
        library = os.environ.get("DARA_EVAL_LO_LIBRARY_PATH")
        library = str(_dependency(library, directory=True)) if library else None
    except (OSError, ValueError):
        return _ungraded("configure the absolute soffice path, bundled UNO Python and any library directory")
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


def _grade_local(root, work, mode, args):
    if mode == "grade":
        submitted, payload = _submission(Path(args[0]))
        partition, task_id = submitted["partition"], submitted["task_id"]
    else:
        partition, task_id = args
    source = _source_tree(root)
    office = Path(os.environ["DARA_EVAL_SOFFICE"])
    version = _version(office, work)
    if version != _REQUIRED_VERSION:
        return _ungraded("native grading requires LibreOffice " + _REQUIRED_VERSION)
    with _verified_zip(root) as archive:
        row = _row(archive, partition, task_id)
        original = _member(archive, partition, row["spreadsheet_path"])
        reference = _member(archive, partition, row["golden_response_path"], limit=44_000_000)
    for book in (original, reference):
        with ZipFile(BytesIO(book)) as package:
            check_package(package)
    if mode == "grade" and submitted["input_sha256"] != sha256(original).hexdigest():
        return _ungraded("submission input hash does not match the pinned task")

    raw = work / "original"
    category = raw / partition
    category.mkdir(parents=True)
    original_path, reference_path = category / "input.xlsx", category / "reference.xlsx"
    original_path.write_bytes(original)
    reference_path.write_bytes(reference)
    case = {"id": task_id, "instruction": row["instruction"], "answer_position": row["answer_position"],
            "spreadsheet_path": original_path.name, "golden_response_path": reference_path.name}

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
    failures, method = _recalculate(recalc, office, files)
    failed = set(map(Path, failures))
    recalc._record_failed(str(dataset), [str(path) for path in failed if path.parent == dataset])
    evaluation.DATA_ROOT = str(raw)
    result = {"partition": partition, "task_id": task_id, "judge": _JUDGE, "grader_commit": _COMMIT,
              "libreoffice": version, "recalc_method": method, "network_isolated": True, "leaderboard": False}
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
