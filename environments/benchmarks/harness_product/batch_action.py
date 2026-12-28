"""Read-only action suite discovery for a single operator-approved folder."""

from hashlib import file_digest, sha256
import json
import os
from pathlib import Path, PurePosixPath
import re
from shutil import copyfileobj
import stat
from tempfile import TemporaryDirectory
from zipfile import BadZipFile, ZipFile

from .batch_index import TaskIndex
from .gaia2_native_data import verify_hash


_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,99}")
_MIU_CASE = re.compile(r"miu-life-bench-lite-main/cases/([0-9]{2})-[a-z0-9-]+/index\.ts")
_SPLITS = {"agentabstain": "paired Notes", "appworld": "dev", "gaia": "validation",
           "gaia2-cli": "ambiguity", "miulife": "lite", "tau2": "retail/en"}
_FAILURES = {
    "agentabstain": "缺少完整且校验通过的笔记配对材料。",
    "appworld": "缺少可读的 AppWorld 开发集索引或模拟数据。",
    "gaia": "需选择已获授权且可读的 GAIA 验证集。",
    "gaia2-cli": "缺少可读且校验通过的 Gaia2-CLI 所选分区数据。",
    "miulife": "缺少可读且校验通过的 MiuLifeBench Lite 源包。",
    "tau2": "缺少可读且校验通过的 tau2 英语零售源包。",
}


def _input(folder, name, *, directory=False):
    path = folder / name
    if path.resolve() != path or not (path.is_dir() if directory else path.is_file()):
        raise OSError("missing input or linked path")
    return path


def _ids(values):
    result = tuple(values)
    if (any(not isinstance(value, str) or not _ID.fullmatch(value) for value in result)
            or len(result) != len(set(result))):
        raise ValueError("invalid or duplicate case ID")
    return result


def _tau2(folder):
    from .extended_tau2 import ARCHIVE_SHA

    name = "source.zip"
    archive = _input(folder, name)
    verify_hash(archive, ARCHIVE_SHA)
    prefix = "tau2-bench-main/data/tau2/"
    with ZipFile(archive) as source:
        frame = json.loads(source.read(prefix + "benchmarks/text.json"))
        if not any(row["domain"] == "retail" and row["language"] == "en" for row in frame["cells"]):
            raise ValueError("English retail missing")
        subset = frame["task_subsets"]["retail"]
        if subset["name"] != "retail_50":
            raise ValueError("unexpected retail subset")
        raw = source.read(prefix + "task_subsets/retail_50.json")
        if sha256(raw).hexdigest() != subset["sha256"]:
            raise ValueError("retail subset digest mismatch")
    ids = _ids(json.loads(raw)["task_ids"])
    return TaskIndex(_SPLITS["tau2"], ids, len(ids), (name,), pins={name: ARCHIVE_SHA})


def prepare_tau2(root: Path) -> None:
    """Install upstream code only from the verified ZIP in this private snapshot."""
    from .extended_tau2 import ARCHIVE_SHA

    folder = _input(root.resolve(strict=True), "official/tau2", directory=True)
    destination = folder / "upstream-text"
    if destination.exists() or destination.is_symlink():
        raise FileExistsError("tau2 requires a fresh upstream-text directory")
    with _input(folder, "source.zip").open("rb") as stream:
        if file_digest(stream, "sha256").hexdigest() != ARCHIVE_SHA:
            raise ValueError("unexpected tau2 source SHA256")
        stream.seek(0)
        with ZipFile(stream) as source, TemporaryDirectory(prefix=".tau2-", dir=folder) as temp:
            stage = Path(temp) / "upstream-text"
            for member in source.infolist():
                path = PurePosixPath(member.filename)
                if path.parts[:1] != ("tau2-bench-main",):
                    raise ValueError("unexpected upstream ZIP layout")
                relative = path.parts[1:]
                if not relative or relative[0] not in {"src", "data"}:
                    continue
                _unpack_member(source, member, stage, relative)
            _input(stage, "src/tau2/__init__.py")
            _input(stage, "data/tau2/benchmarks/text.json")
            stage.rename(destination)


def _unpack_member(source, member, stage, relative):
    file_type = stat.S_IFMT(member.external_attr >> 16)
    if (".." in relative or "\\" in member.filename or ":" in member.filename
            or file_type not in {0, stat.S_IFDIR if member.is_dir() else stat.S_IFREG}):
        raise ValueError("unsafe upstream ZIP entry")
    if not member.is_dir():
        target = stage.joinpath(*relative)
        target.parent.mkdir(parents=True, exist_ok=True)
        with source.open(member) as incoming, target.open("xb") as outgoing:
            copyfileobj(incoming, outgoing)


def prepare_gaia2(root: Path) -> None:
    """Materialize only the authorized, pinned CLI source in a private bank."""
    from .gaia2_native_data import SOURCE_COMMIT, _CODE, _SOURCE_SHA, source_path

    archive = Path(os.environ.get("DARA_EVAL_GAIA2_ARCHIVE", ""))
    if not archive.is_absolute() or not archive.is_file():
        raise ValueError("Gaia2 needs an administrator-specified archive path")
    root = root.resolve(strict=True)
    destinations = (root / "gaia2.zip", root / "gaia2")
    if any(path.exists() or path.is_symlink() for path in destinations):
        raise FileExistsError("Gaia2 needs a fresh private source snapshot")
    stem = f"meta-agents-research-environments-{SOURCE_COMMIT}"
    prefix = stem + "/gaia2-cli/"
    with TemporaryDirectory(prefix=".gaia2-", dir=root) as temporary:
        stage = Path(temporary)
        copied = stage / "gaia2.zip"
        with archive.open("rb") as source, copied.open("xb") as output:
            copyfileobj(source, output)
        verify_hash(copied, _SOURCE_SHA)
        with ZipFile(copied) as bundle:
            for entry in bundle.infolist():
                relative = entry.filename.removeprefix(prefix)
                if entry.filename.startswith(prefix) and relative.startswith(_CODE):
                    _unpack_member(bundle, entry, stage / "gaia2" / prefix, PurePosixPath(relative).parts)
        source_path(stage)
        for destination in destinations:
            (stage / destination.name).rename(destination)


def _agentabstain(folder):
    from .extended_m1 import _AGENT_STATES, _AGENT_TASKS, _AGENT_VARIANTS, _agent_state_paths

    name = "hf/tasks.jsonl"
    manifest = _input(folder, name)
    verify_hash(manifest, _AGENT_TASKS)
    pairs = {}
    with manifest.open(encoding="utf-8") as stream:
        for line in stream:
            if line.strip():
                row = json.loads(line)
                pairs.setdefault(row["pair_id"], []).append(row["task_type"])
    by_task = {}
    pins = {name: _AGENT_TASKS}
    for case, pin in _AGENT_STATES.items():
        if sorted(pairs.get(case, ())) != sorted(_AGENT_VARIANTS):
            continue
        states = _agent_state_paths(case)
        try:
            for state in states:
                verify_hash(_input(folder, state), pin)
        except (OSError, ValueError):
            continue
        by_task[case] = states
        pins.update(dict.fromkeys(states, pin))
    if not by_task:
        return TaskIndex(_SPLITS["agentabstain"], (), len(pairs), reason=_FAILURES["agentabstain"])
    return TaskIndex(_SPLITS["agentabstain"], tuple(by_task), len(pairs), (name,), by_task, pins,
                     reason="仅支持已绑定的笔记组件配对，待接原生 MCP 判分。")


def _gaia2(folder, partition):
    from .gaia2_native_assets import REVISION
    from .gaia2_native_data import PARTITIONS, public_ids

    name = f"hf/data/{partition}-test-00000-of-00001.parquet"
    path = _input(folder, name)
    pin = PARTITIONS[partition]
    verify_hash(path, pin)
    ids = _ids(public_ids(path))
    if partition != "ambiguity":
        ids = tuple(f"{partition}/{value}" for value in ids)
    assets = f"filesystem-{REVISION}"
    files = (name,)
    if (folder / assets).is_dir():
        _input(folder, assets, directory=True)
        files += (assets,)
    return TaskIndex(partition, ids, len(ids), files, pins={name: pin},
                     reason="需已校验的 Gaia2-CLI 源包、Linux 环境及场景时钟；文件场景还需同版本素材。")


def _miulife(folder):
    from .miulife import ARCHIVE

    name = "source.zip"
    path = _input(folder, name)
    verify_hash(path, ARCHIVE)
    with ZipFile(path) as archive:
        members = set(archive.namelist())
        cases = []
        for member in members:
            match = _MIU_CASE.fullmatch(member)
            if match is None or not 1 <= int(match[1]) <= 23:
                continue
            prefix = member.removesuffix("index.ts")
            if all(prefix + leaf in members for leaf in ("rubric.ts", "task.md")):
                cases.append(int(match[1]))
    ids = _ids(str(number) for number in sorted(cases))
    return TaskIndex(_SPLITS["miulife"], ids, len(ids), (name,), pins={name: ARCHIVE},
                     reason="运行需 Node 和获授权的模拟用户，原生评分另需独立裁判。")


def _appworld(folder):
    from .local_appworld import supported_apps

    manifest = "data/datasets/dev.txt"
    ids = _ids(_input(folder, manifest).read_text(encoding="utf-8").split())
    common = (manifest, "data/version.txt", "data/api_docs", "data/base_dbs")
    try:
        _input(folder, common[1])
        for name in common[2:]:
            _input(folder, name, directory=True)
    except OSError:
        return TaskIndex(_SPLITS["appworld"], (), len(ids), reason=_FAILURES["appworld"])
    by_task = {}
    for task in ids:
        prefix = f"data/tasks/{task}"
        specs, dbs = f"{prefix}/specs.json", f"{prefix}/dbs"
        try:
            _input(folder, specs)
            _input(folder, dbs, directory=True)
            required = _input(folder, f"{prefix}/ground_truth/required_apps.json")
            apps = json.loads(required.read_bytes())
        except (KeyError, OSError, TypeError, ValueError):
            continue
        if supported_apps(apps):
            by_task[task] = (specs, dbs)
    return TaskIndex(_SPLITS["appworld"], tuple(by_task), len(ids), common, by_task,
                     reason="按开发集应用目录列出候选题，具体动作与独立判分仍由运行回执核验。")


def _gaia(folder):
    from pyarrow.parquet import ParquetFile

    name = "2023/validation/metadata.parquet"
    table = ParquetFile(_input(folder, name)).read(columns=["task_id", "Level", "file_name"])
    eligible = _ids(task for task, level, attachment in zip(
        table["task_id"].to_pylist(), table["Level"].to_pylist(), table["file_name"].to_pylist(), strict=True
    ) if str(level) == "1" and not attachment)
    ids = tuple(sorted(eligible))
    return TaskIndex(_SPLITS["gaia"], ids, table.num_rows, (name,),
                     reason="仅列已获授权的无附件 Level 1 文本题，独立判分待接。"
                     if ids else "已读验证集，当前没有符合入口条件的无附件文本题。")


_DISCOVER = {"agentabstain": _agentabstain, "appworld": _appworld, "gaia": _gaia,
             "gaia2-cli": _gaia2, "miulife": _miulife, "tau2": _tau2}


def discover(suite: str, folder: Path, *, partition=None) -> TaskIndex:
    """Return static IDs and snapshot inputs, without starting a runner."""
    from .gaia2_native_data import PARTITIONS

    if partition is not None and (suite != "gaia2-cli" or partition not in PARTITIONS):
        raise ValueError("unsupported benchmark partition")
    reader = _DISCOVER.get(suite)
    if reader is None:
        return TaskIndex("", (), 0, reason="当前套件没有跨应用批量索引。")
    try:
        folder = folder.resolve(strict=True)
        if suite == "gaia2-cli":
            return reader(folder, partition or _SPLITS[suite])
        return reader(folder)
    except (BadZipFile, ImportError, KeyError, OSError, RuntimeError, TypeError, ValueError):
        return TaskIndex(partition or _SPLITS[suite], (), 0, reason=_FAILURES[suite])
