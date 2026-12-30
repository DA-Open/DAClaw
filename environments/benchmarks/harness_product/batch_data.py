"""Discover locally runnable data tasks without staging or evaluating a dataset."""

from contextlib import contextmanager
from hashlib import file_digest
import json
import ntpath
import os
from pathlib import Path, PurePosixPath, PureWindowsPath
import re
import stat
from zipfile import BadZipFile, ZipFile

from .batch_index import TaskIndex
from .inputs import DATA_SUFFIXES, MAX_INPUT, identifier, required_text
from .native_data_inputs import DS_REVIEWED_INPUTS, DS_SOURCE_SHA, database_source


_DEV = "hf/data/tasks/dev.jsonl"
_DAB_SCORER = "space-d4431c2/dabstep_benchmark/evaluation/scorer.py"
_DAB_CONTEXT = ("payments.csv", "acquirer_countries.csv", "merchant_category_codes.csv", "fees.json",
                "merchant_data.json", "manual.md", "payments-readme.md")
_METADATA_LIMIT = 16 * 1024 * 1024
_HEX = re.compile(r"[0-9a-f]{64}")
_ID = re.compile(r"[A-Za-z0-9_-]{1,120}")
_LFS = b"version https://git-lfs.github.com/spec/v1"
_reserved_name = getattr(ntpath, "isreserved", lambda name: PureWindowsPath(name).is_reserved())

_PINS = {
    "dacomp-da": {"pinned.zip": "9a14e695d6b9b531f50b7b16e1ced09449abae4dcfbb86f50299b8b4db0f6ebb"},
    "sheet": {"verified.zip": "217f73179be93137f0c56e33c926e2ac9501398b6db506d2f14c017912d06d1c"},
    "dabstep": {
        _DEV: "c1da755a6fe9cb538fc84719f51e1db0bff0190a1d6905767ac18c755e66a07b",
        "hf.json": "f12513f9736a2e4d938223010819b59f7c20728e19488a58d2f26e1d7994d5b5",
        _DAB_SCORER: "229c04ecaa249ccc5b555dee11c85fe93d073d41eee61b6c3584065ae33c9df3",
    },
    "agenticdatabench": {"source.zip": "06a894dd9014ea7447c4873230c0ad969a2b859ff9fb92de9488d35eb347e17b"},
    "dataagentbench": {"source.zip": "7402f4b72ce46f370ab28db35351a53428bcb98e6403f1d0757cd5ceed6d4c5f"},
    "dsbench": {"source.zip": DS_SOURCE_SHA},
    "dataclawbench": {"source.zip": "fd31fea188f444456378aefb932a6eabe0cefc188bfe87bfaf0f29b166243d9e"},
    "datascibench": {"source.zip": "226ea902817ecacc675ff27e14b7b32466d1ce1e85e532320ac2177794a9072e"},
    "dv-world": {
        "hf.json": "9dba80f5b7a83b4053ce0a1947156553334586d011ea811d3cddc49ce7d9cc44",
        "source.zip": "98485f095d27d57edc375efa593b12b0ae4a7f02983c9a7b5861b6beb4661cec",
        "hf/DV-Evol/gold/dv-evol-001/gold.csv": "0929b3fb72a3c1761bfa71339758ee5ca26498e4427b89fe64cd5126f97329bc",
    },
    "bird-interact": {
        "hf.json": "c168a7f972a5f414b4d2680e8f0cf477771d357f91b6d6194d626f065d6485ec",
        "hf/bird_interact_data.jsonl": "d155fa0855bc1885f77df2fcc357d3056e10426cd6093c0042aa99d79067af08",
    },
    "spider2": {
        "spider2-lite.jsonl": "4ba48916576fbd60311a2478c6d4550b5d8cf3fcbc512457ea493b5941ca009d",
        "source.zip.part": "3ceb082135cca4c2a5257f04c6c9cd39b880e040c44f9a9a1341b3d1451105bc",
    },
}


def _relative(name):
    if (not isinstance(name, str) or not name or len(name) > 2048
            or re.search(r'[\\:"<>|?*\x00-\x1f]', name)
            or any(not part or part.rstrip(" .") != part or _reserved_name(part)
                   for part in name.split("/"))):
        raise ValueError("invalid input name")
    return PurePosixPath(name)


def _kind(path, is_dir):
    info = path.lstat()
    if (stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400
            or not (stat.S_ISDIR(info.st_mode) if is_dir else stat.S_ISREG(info.st_mode))):
        raise ValueError("invalid input type")
    return info


def _path(root, name, *, directory=False):
    parts = _relative(name).parts
    path = root
    for i, part in enumerate(parts):
        path /= part
        _kind(path, directory or i < len(parts) - 1)
    if not path.resolve().is_relative_to(root):
        raise ValueError("input escapes the dataset")
    return path


def _bytes(root, name):
    with _path(root, name).open("rb") as stream:
        raw = stream.read(_METADATA_LIMIT + 1)
    if len(raw) > _METADATA_LIMIT:
        raise ValueError("dataset metadata exceeds limit")
    return raw


def _json(root, name):
    return json.loads(_bytes(root, name))


def _lines(body):
    return [json.loads(line) for line in body.decode("utf-8-sig").splitlines() if line.strip()]


def _verify(root, pins):
    for name, expected in pins.items():
        with _path(root, name).open("rb") as stream:
            if file_digest(stream, "sha256").hexdigest() != expected:
                raise ValueError("input differs from the approved snapshot")


@contextmanager
def _archive(root, suite, name="source.zip"):
    with _path(root, name).open("rb") as stream:
        if file_digest(stream, "sha256").hexdigest() != _PINS[suite][name]:
            raise ValueError("archive differs from the approved snapshot")
        stream.seek(0)
        with ZipFile(stream) as archive:
            yield archive


def _member(archive, name, limit=_METADATA_LIMIT):
    info = archive.getinfo(_relative(name).as_posix())
    if info.is_dir() or not 0 < info.file_size <= limit or stat.S_ISLNK(info.external_attr >> 16):
        raise ValueError("invalid archive member")
    return info


def _rooted(archive):
    return archive.infolist()[0].filename.split("/", 1)[0] + "/"


def _index(suite, ids, total, files=(), by_task=None, pins=None, *, reason="当前材料没有可执行的题目。"):
    ids = tuple(ids)
    if len(ids) != len(set(ids)) or len(ids) > total:
        raise ValueError("inconsistent task inventory")
    return TaskIndex(_SPLITS[suite], ids, total, files, by_task or {}, pins or {}, "" if ids else reason)


def _dabstep(root):
    pins = dict(_PINS["dabstep"])
    _verify(root, {_DEV: pins[_DEV]})
    rows = _lines(_bytes(root, _DEV))
    ids = [row["task_id"] for row in rows if re.fullmatch(r"[0-9]+", row["task_id"])
           and row.get("question") and row.get("guidelines") and row.get("answer")]
    files = list(pins)
    try:
        _verify(root, {name: pins[name] for name in pins if name != _DEV})
        for name in _DAB_CONTEXT:
            relative = f"hf/data/context/{name}"
            receipt = relative + ".receipt.json"
            meta = _json(root, receipt)
            digest = meta["sha256"]
            if (not _HEX.fullmatch(digest)
                    or _path(root, relative).stat().st_size != meta["size"] or meta["size"] <= 0):
                raise ValueError("context receipt mismatch")
            files.extend((relative, receipt))
            pins[relative] = digest
    except _UNAVAILABLE:
        return _index("dabstep", (), len(rows), reason="开发集上下文或官方评分器未通过校验。")
    return _index("dabstep", ids, len(rows), tuple(files), pins=pins)


def _dacomp(root):
    name = "dacomp-da.jsonl"
    rows = _lines(_bytes(root, name))
    _check_ids(rows, "instance_id")
    tasks = {}
    for row in rows:
        uid = row["instance_id"]
        if not re.fullmatch(r"dacomp-[0-9]{3}", uid):
            continue
        relative = f"{uid}/{uid}.sqlite"
        try:
            required_text(row["instruction"], "question")
            path = _path(root, relative)
            if not 16 <= path.stat().st_size <= MAX_INPUT:
                continue
            with path.open("rb") as stream:
                admitted = stream.read(16) == b"SQLite format 3\x00"
        except _UNAVAILABLE:
            continue
        if admitted:
            _add_task(tasks, uid, (relative,))
    return _index("dacomp-da", tasks, len(rows), (name,), tasks)


def _add_task(tasks, uid, files):
    if uid in tasks:
        raise ValueError("duplicate task ID")
    tasks[uid] = tuple(dict.fromkeys(files))


def _check_ids(rows, field):
    if len({identifier(row[field]) for row in rows}) != len(rows):
        raise ValueError("duplicate question ID")


def _agentic_inputs(root, row, hub, basename_matches, *, snapshots=None):
    domain = _relative(row["domain"])
    base = PurePosixPath("hf/datasets") / domain
    names = row.get("data_sources")
    uses_hub = not names
    notes = ()
    if uses_hub and domain.name == row["id"]:
        prefix = f"datasets/{domain}/"
        names = [entry["rfilename"][len(prefix):] for entry in hub if entry["rfilename"].startswith(prefix)]
    elif uses_hub and "data_sources" not in row:
        # Only an explicit public database declaration can select a shared-domain input.
        declared = re.match(r"^Based on the ([\w.-]+\.sqlite) database\b", row["question"], re.I)
        if declared and sum(e["rfilename"] == f"datasets/{domain}/{declared[1]}" for e in hub) == 1:
            names = [declared[1]]
            docs = re.findall(r"[\w.-]+\.md\b", row["question"], re.I)
            if docs:
                if len(docs) != 1 or sum(e["rfilename"] == f"datasets/{domain}/{docs[0]}" for e in hub) != 1:
                    raise ValueError("unresolved dataset documentation")
                notes = ((base / _relative(docs[0])).as_posix(),)
    if not isinstance(names, list) or not names or len(names) > 12:
        raise ValueError("incomplete file manifest")
    paths = []
    for name in names:
        source = _relative(name)
        if name.startswith("datasets/"):
            path = PurePosixPath("hf") / source
        elif source.is_relative_to(domain):
            path = PurePosixPath("hf/datasets") / source
        else:
            path = base / source
        if not path.is_relative_to(base):
            raise ValueError("input escapes its domain")
        try:
            _path(root, path.as_posix())
        except FileNotFoundError:
            if uses_hub or "/" in name:
                raise
            if base not in basename_matches:
                basename_matches[base] = _basenames(root, base.as_posix())
            matches = basename_matches[base].get(name, ())
            if not matches:
                raise FileNotFoundError(name)
            if len(matches) != 1:
                raise ValueError("ambiguous input basename")
            path = matches[0]
        paths.append(path)
    files = [_path(root, path.as_posix()) for path in paths]
    sizes = [file.stat().st_size for file in files]
    if (len({p.name.casefold() for p in paths}) != len(paths)
            or any(p.suffix.lower() not in DATA_SUFFIXES or not re.fullmatch(r"[\w-][\w. -]{0,127}", p.name)
                   for p in paths)
            or not all(sizes) or sum(sizes) > MAX_INPUT):
        raise ValueError("unsupported input set")
    for file, size in zip(files, sizes):
        if size <= 1024:
            with file.open("rb") as stream:
                header = stream.read(1024)
            if (header.startswith((_LFS + b"\n", _LFS + b"\r\n"))
                    and re.search(rb"(?m)^oid sha256:[0-9a-f]{64}\r?$", header)
                    and re.search(rb"(?m)^size [0-9]+\r?$", header)):
                raise ValueError("unresolved Git LFS input")
    if snapshots is not None:
        from harness.tools.sqlite_snapshot import read_tables

        # The product rejects mixed-type SQLite snapshots even when their headers are valid.
        for path in paths:
            if path.suffix.lower() in {".sqlite", ".sqlite3"}:
                if path not in snapshots:
                    try:
                        read_tables(_path(root, path.as_posix()))
                    except ValueError:
                        snapshots[path] = False
                    else:
                        snapshots[path] = True
                if not snapshots[path]:
                    raise ValueError("unsupported SQLite snapshot")
    return (("hf.json",) if uses_hub else ()) + notes + tuple(p.as_posix() for p in paths)


def _basenames(root, relative):
    directory = _path(root, relative, directory=True)
    names = {}
    for current, dirs, files in os.walk(directory, followlinks=False):
        parent = Path(current)
        dirs[:] = [name for name in dirs if _safe_entry(parent / name, directory=True)]
        for name in files:
            if _safe_entry(parent / name, directory=False):
                path = (parent / name).relative_to(root).as_posix()
                names.setdefault(name, []).append(PurePosixPath(path))
    return names


def _safe_entry(path, *, directory):
    try:
        _kind(path, directory)
    except (OSError, ValueError):
        return False
    return True


def agentic_checks(root):
    checks = {}
    _agentic(root.resolve(strict=True), checks=checks)
    return checks


def _agentic(root, *, checks=None):
    from .data_suites import csv_metrics, export_question

    suite = "agenticdatabench"
    try:
        hub = _json(root, "hf.json")["siblings"]
    except FileNotFoundError:
        hub = []
    with _archive(root, suite) as archive:
        base = _rooted(archive) + "testbed/"
        rows = _lines(archive.read(_member(archive, base + "tasks/dev.jsonl")))
        _check_ids(rows, "id")
        _member(archive, base + "da_agent/evaluators/metrics/table.py")
        tasks, basenames, snapshots = {}, {}, {}
        for row in rows:
            uid = row["id"]
            if checks is not None:
                checks[uid] = "unsupported_id"
            if not _ID.fullmatch(uid):
                continue
            try:
                stage = "unsupported_output_or_metric"
                metrics = csv_metrics(row)
                stage = "unavailable_reference"
                for _, gold, _ in metrics:
                    for name in gold if isinstance(gold, list) else [gold]:
                        _member(archive, base + f"gold/{uid}/{name}")
                stage = "unavailable_input"
                paths = _agentic_inputs(root, row, hub, basenames, snapshots=snapshots)
                export_question(row, [_path(root, p) for p in paths if p != "hf.json"])
            except _UNAVAILABLE:
                if checks is not None:
                    checks[uid] = stage
                continue
            _add_task(tasks, uid, paths)
            if checks is not None:
                checks[uid] = "input_admitted"
    return _index(suite, tasks, len(rows), ("source.zip",), tasks, _PINS[suite])


def _lfs_source(root, archive, prefix, name):
    info = _member(archive, prefix + name, limit=1 << 40)
    if info.file_size <= 1024:
        raw = archive.read(info)
        if raw.startswith(_LFS):
            expected = int(re.search(rb"(?m)^size ([0-9]+)\r?$", raw)[1])
            digest = re.search(rb"(?m)^oid sha256:([0-9a-f]{64})\r?$", raw)[1].decode()
            relative = "lfs/" + name
            if _path(root, relative).stat().st_size != expected or expected <= 0:
                raise ValueError("incomplete LFS payload")
            return relative, expected, digest
    return None, info.file_size, None


def _dataagent(root):
    import yaml

    suite = "dataagentbench"
    with _archive(root, suite) as archive:
        prefix = _rooted(archive)
        public = json.loads(archive.read(_member(archive, prefix + "docs/data/queries.json")))
        tasks, pins, available, descriptions = {}, dict(_PINS[suite]), {}, {}
        keys = [(row["dataset"], row["queryId"]) for row in public]
        if len({(dataset.casefold(), query) for dataset, query in keys}) != len(keys):
            raise ValueError("duplicate public queries")
        directories = {}
        for item in archive.namelist():
            if match := re.fullmatch(re.escape(prefix) + r"(query_([A-Za-z0-9_]+))/db_config\.yaml", item):
                directory, dataset = match.groups()
                directories[dataset.casefold()] = directory
        for dataset, query in keys:
            if dataset.casefold() not in directories or not re.fullmatch(r"query[0-9]+", query):
                continue
            directory = directories[dataset.casefold()]
            if directory not in available:
                available[directory] = _dataagent_sources(root, archive, prefix, directory, yaml.safe_load)
                description = f"{prefix}{directory}/db_description.txt"
                raw = archive.read(_member(archive, description)) if description in archive.NameToInfo else b""
                descriptions[directory] = len(raw.decode("utf-8-sig").strip())
            if available[directory] is None:
                continue
            uid = f"{directory}/{query}"
            try:
                prompt = json.loads(archive.read(_member(archive, prefix + uid + "/query.json")))
                if (not isinstance(prompt, str) or not prompt.strip()
                        or len(prompt.strip()) + (2 + descriptions[directory] if descriptions[directory] else 0) > 8000):
                    continue
                for file in ("validate.py", "ground_truth.csv"):
                    _member(archive, f"{prefix}{uid}/{file}")
            except _UNAVAILABLE:
                continue
            assets = available[directory]
            _add_task(tasks, uid, assets)
            pins.update(assets)
    return _index(suite, tasks, len(public), ("source.zip",), tasks, pins)


def _dataagent_sources(root, archive, prefix, directory, yaml_reader):
    try:
        spec = yaml_reader(archive.read(_member(archive, prefix + directory + "/db_config.yaml")))["db_clients"]
        if not 0 < len(spec) <= 12:
            return None
        assets, names, dumps = {}, set(), []
        for client in spec.values():
            relative, label = database_source(client)
            name = f"{directory}/{_relative(relative)}"
            path, size, digest = _lfs_source(root, archive, prefix, name)
            if label.casefold() in names or not 0 < size <= MAX_INPUT:
                return None
            names.add(label.casefold())
            if path:
                assets[path] = digest
            if label.endswith(".pgdump"):
                dumps.append((path, prefix + name))
        # Validate once per eligible database family, before advertising its tasks.
        _verify(root, assets)
        for path, name in dumps:
            from harness.tools.postgres_snapshot import read_snapshot

            with (_path(root, path).open("rb") if path else archive.open(name)) as source:
                read_snapshot(source.read(MAX_INPUT + 1))
        return assets
    except _UNAVAILABLE:
        return None


def _sheet(root):
    from . import sheet_batch

    suite = "sheet"
    ids = []
    with _archive(root, suite, "verified.zip") as archive:
        groups = {partition: sheet_batch._rows(archive, partition)
                  for partition in ("Debugging", "Template", "Financial_Model")}
        count = sum(map(len, groups.values()))
        for partition, rows in groups.items():
            _check_ids(rows, "id")
            for row in rows:
                uid = row["id"]
                instruction = row.get("instruction")
                if not re.fullmatch(r"[0-9]{2}_[0-9]{2}", uid) or not isinstance(instruction, str) or not instruction.strip():
                    continue
                try:
                    sheet_batch.check_task_packages(archive, partition, row, max_input=8_000_000)
                except ImportError:
                    return _index(suite, (), count, reason="本机缺少工作簿安全检查依赖。")
                except _UNAVAILABLE:
                    continue
                ids.append(f"{partition}/{uid}")
    return _index(suite, ids, count, ("verified.zip",), pins=_PINS[suite])


def _reviewed_dsbench(root):
    suite = "dsbench"
    with _archive(root, suite) as archive:
        rows = _lines(archive.read(_member(archive, _rooted(archive) + "data_analysis/data.json")))
    present = {f"{row['id']}/{q}" for row in rows for q in row["questions"]}
    reviewed = tuple(uid for uid in DS_REVIEWED_INPUTS if uid in present)
    return _index(suite, reviewed, sum(len(row["questions"]) for row in rows),
                  ("source.zip",), pins=_PINS[suite])


def _datasci(root):
    from .native_data_components import DATA_SCI_CASES

    suite = "datascibench"
    with _archive(root, suite) as archive:
        prefix = _rooted(archive)
        total = sum(bool(re.fullmatch(re.escape(prefix) + r"data/[^/]+/prompt.json", name))
                    for name in archive.namelist())
        for case in DATA_SCI_CASES:
            _member(archive, prefix + f"data/{case}/prompt.json")
            _member(archive, prefix + f"metric/{case}/metric.yaml")
    return _index(suite, DATA_SCI_CASES, total, ("source.zip",), pins=_PINS[suite])


def _dataclaw(root):
    import yaml

    suite = "dataclawbench"
    uid = "task_079_enterprise_industry_analysis_easy_easy009"
    with _archive(root, suite) as archive:
        prefix = _rooted(archive)
        total = sum(bool(re.fullmatch(re.escape(prefix) + r"tasks/task_.*\.md", name))
                    for name in archive.namelist())
        metadata = archive.read(_member(archive, prefix + f"tasks/{uid}.md")).decode("utf-8-sig")
        frontmatter = re.split(r"^---\s*$", metadata, maxsplit=2, flags=re.MULTILINE)[1]
        sources = yaml.safe_load(frontmatter)["workspace_files"]
        assets = {}
        for item in sources:
            source = _relative(item["source"]).as_posix()
            relative, _, digest = _lfs_source(root, archive, prefix, "assets/" + source)
            if relative:
                assets[relative] = digest
    return _index(suite, (uid,), total, ("source.zip",), {uid: tuple(assets)}, _PINS[suite] | assets)


def _dv(root):
    suite = "dv-world"
    _verify(root, _PINS[suite])
    hub = _json(root, "hf.json")
    prefix = "hf/DV-Evol/tasks/dv-evol-001/"
    task_inputs = (prefix + "task.md", prefix + "data_new.csv")
    for path in task_inputs:
        if not 0 < _path(root, path).stat().st_size <= MAX_INPUT:
            raise ValueError("DV-World case input is empty or oversized")
    total = {m[1] for x in hub["siblings"] if (m := re.match(r"DV-Evol/tasks/([^/]+)/", x["rfilename"]))}
    gold, = (name for name in _PINS[suite] if name.endswith("/gold.csv"))
    return _index(suite, ("dv-evol-001",), len(total), ("hf.json", "source.zip"),
                  {"dv-evol-001": (*task_inputs, gold)}, _PINS[suite])


def _bird(root):
    suite = "bird-interact"
    files = tuple(_PINS[suite])
    _verify(root, _PINS[suite])
    rows = [row for row in _lines(_bytes(root, "hf/bird_interact_data.jsonl")) if row["category"] == "Query"]
    tasks, schema_lengths = {}, {}
    for row in rows:
        db, uid = row["selected_database"], row["instance_id"]
        if not _ID.fullmatch(db) or not _ID.fullmatch(uid):
            continue
        schema = f"hf/{db}/{db}_schema.txt"
        if db not in schema_lengths:
            try:
                text = _bytes(root, schema).decode("utf-8-sig")
            except _UNAVAILABLE:
                schema_lengths[db] = None
            else:
                ddl = re.findall(r"(?im)^CREATE TABLE\b[\s\S]*?^\);", text)
                valid = ddl and len(ddl) == len(re.findall(r"(?im)^CREATE TABLE\b", text))
                schema_lengths[db] = len("\n\n".join(ddl)) if valid else None
        if schema_lengths[db] is None:
            continue
        note = (f"\n\nOnly the documented schema for {db} is attached. The database cannot be queried in this turn. "
                "Ask any focused clarification that is necessary before deciding on the query.\n\n")
        if len(row["amb_user_query"].strip()) + len(note) + schema_lengths[db] <= 8000:
            _add_task(tasks, uid, (schema,))
    return _index(suite, tasks, len(rows), files, tasks, _PINS[suite])


def _spider(root):
    from .sql_benchmark_replay import SPIDER_EVALUATOR_SHA, SPIDER_REPLAYS, SPIDER_STANDARD_SHA

    suite = "spider2"
    pins = dict(_PINS[suite])
    files = ("spider2-lite.jsonl", "source.zip.part")
    _verify(root, pins)
    dbs = {r["instance_id"]: r["db"] for r in _lines(_bytes(root, files[0])) if r["instance_id"].startswith("local")}
    tasks = {}
    for case, (prefix, database, db_hash, manifest_hash) in SPIDER_REPLAYS.items():
        manifest = f"{prefix}/gold-sha256.json"
        if database != f"{dbs.get(case)}.sqlite" or not (root / manifest).is_file():
            continue
        package = {manifest: manifest_hash, f"{prefix}/{database}": db_hash,
                   f"{prefix}/evaluate.py": SPIDER_EVALUATOR_SHA, f"{prefix}/gold/spider2lite_eval.jsonl": SPIDER_STANDARD_SHA}
        try:
            _verify(root, package)
            gold = _json(root, manifest)["cases"][case]
            references = {f"{prefix}/gold/exec_result/{name}": digest for name, digest in gold.items()}
            _verify(root, references)
        except (OSError, ValueError):
            continue
        pins.update(package | references)
        tasks[case] = (*package, *references)
    return _index(suite, tasks, len(dbs), files, tasks, pins, reason="缺少完整且核验通过的 SQLite 回放材料。")


_UNAVAILABLE = (OSError, ValueError, KeyError, IndexError, TypeError, SyntaxError, BadZipFile)
_SPLITS = {
    "sheet": "Verified", "agenticdatabench": "公开开发集", "dacomp-da": "分析任务",
    "dabstep": "公开开发集", "dsbench": "分析题", "dataagentbench": "网站题",
    "dataclawbench": "公开任务", "datascibench": "上游任务",
    "dv-world": "DV-Evol 表格组件", "bird-interact": "Lite 首轮澄清", "spider2": "Lite SQLite",
}
_DISCOVER = {
    "sheet": _sheet, "agenticdatabench": _agentic, "dacomp-da": _dacomp, "dabstep": _dabstep,
    "dsbench": _reviewed_dsbench, "dataagentbench": _dataagent, "dataclawbench": _dataclaw,
    "datascibench": _datasci, "dv-world": _dv, "bird-interact": _bird, "spider2": _spider,
}


def discover(suite: str, folder: Path) -> TaskIndex:
    """Inspect the selected suite folder only. Do not run an evaluator or model."""
    if suite == "spreadsheet":
        suite = "sheet"
    if suite not in _DISCOVER:
        return TaskIndex("未接入", (), 0, reason="该套件尚无本机题目目录。")
    try:
        _kind(folder, True)
        return _DISCOVER[suite](folder.resolve(strict=True))
    except _UNAVAILABLE:
        return _index(suite, (), 0, reason="本地题库材料不齐全、格式有误或未通过版本校验。")
