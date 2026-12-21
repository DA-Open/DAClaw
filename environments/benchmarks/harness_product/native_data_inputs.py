"""Read the pinned local benchmark copies without staging evaluator material."""
from dataclasses import dataclass, field
from hashlib import file_digest
from io import BytesIO
import json
from pathlib import Path, PurePosixPath
import re
from zipfile import ZipFile

import yaml

from harness.dialogue_attachments import TABLE_LIMIT


DATASETS = ("dsbench", "dataclawbench", "dataagentbench", "spider2", "datascibench", "gaia")
DS_ARCHIVE = "data_analysis/data_old.zip"
DS_SOURCE_SHA = "06a5f91fd69bb570c0881ac5bac25c00757d4aea35227ecc136a4c78760fd174"
DS_REVIEWED_INPUTS = {
    "00000034/question5": "855a4c3948ba3aa3b97dcabd3c859db4493dc4425dc68fb407bad6cf76a432c6",
    "00000034/question1": "fe0fada986dabc74d05177f53c987e279ec268d0a4dc8d982a3113b44b9e1592",
    "00000034/question2": "b50ce1ddb1255a30cf0cd7981d0a01e8680a757d811554bc534d672ed1efb3d7",
    "00000034/question3": "b3708c7248fddef5af8843831e3b1ca84543fa5adfd9f821856ca1449312c235",
    "00000034/question4": "9034c90cc9fb0e08de47e2c42c1c80343c1fb81b7b99a27c2dc4ecc505f04721",
    "00000034/question6": "6a93752bd6436cb724c844cd7ed4277a45c632f50ccb53c60e7efd4d6a287419",
    "00000034/question7": "3eb9ded82d683e167383d46df05081f8b779c79469937795d22608ea0eee6088",
    "00000034/question8": "56cab198d6cdc9e15cb1f3c5225f6cd9d659b65127fcdfa4ea05b65700af8361",
    "00000034/question9": "5736e9d2b5bb2faf5e65ca8402829f9f1f3455872c8f1f932aa1f53d806289a2",
    "00000034/question10": "4ff4e75a01d3724f2cf1feb81dc16193aef70ba80a284498f2c0b1546ebb732f",
    "00000034/question11": "22ab41da1d8e91af7e65176f8659a3c8cf35a4e0cf0893d83829b40fed9f7628",
    "00000034/question12": "e3ee788cdf52cea449b45aea9c166b0dff8c39109e37dd82d36f5a7a8cb4f69f",
    "00000034/question13": "eaac69de7c5c4af4416ad20159439948a3390475abcb94e6b44c11594ed7ee94",
    "00000034/question14": "ca8981a49f8991b286788097dc9e53706c93c260102308538f94292ca39db5cd",
    "00000034/question15": "5adccfd063c7f2a73d5f09e2584d36f3ba9e547d65d4b448fecae7ffc0f46c15",
    "00000034/question16": "acb81991310a65fccacc4493e30ef95c507b0b3b5c4b0c781e51e41ed12cde16",
    "00000038/question1": "d5e755159ead5b569336f79e766a44c01039e903c57a56916cf444cb92f52694",
    "00000038/question2": "090ad15a2b13a1ecc1c651f608cbaa9c305f4b3f4782480ac3e7ef596f313547",
    "00000038/question3": "19c6ad6b56f1c63fc36204c54b9de535f911b7395b055037cae1d237c6634392",
    "00000038/question4": "6c09c2dcd45c3f00b5b0d2448b012410ff78daeb92eb889f8571b0c618f7a734",
    "00000038/question5": "b58d273e9091fc9b3f2aab7bcba414dfa78e2d2319f36c948f927a6cef6d32ca",
    "00000043/question6": "9f2010b65771f323f4618f5e21badb038a6a8bfe67f7e327ba69efa8f4a27e36",
    "00000029/question1": "850d50b0651af587b17109563c115d7e78f2154230ee47107b74dbefaee660ce",
}
LFS = b"version https://git-lfs.github.com/spec/v1"
DS_GRADE = "dsbench_choice_or_exact_number"
DAB_GRADE = "dataagentbench_upstream_validate"


def relpath(name):
    path = PurePosixPath(name)
    if str(path) == "." or path.is_absolute() or ".." in path.parts or "\\" in name or ":" in name:
        raise ValueError(f"invalid benchmark relative path: {name!r}")
    return path


def disk_path(root, name):
    path = root.joinpath(*relpath(name).parts).resolve()
    if not path.is_relative_to(root.resolve()):
        raise ValueError("benchmark file escapes its dataset directory")
    return path


def sha256_file(path):
    with path.open("rb") as handle:
        return file_digest(handle, "sha256").hexdigest()


def json_lines(raw):
    return [json.loads(line) for line in raw.decode("utf-8-sig").splitlines() if line.strip()]


class Archive:
    def __init__(self, handle, *, strip_root=True):
        prefix = handle.infolist()[0].filename.split("/")[0] + "/" if strip_root else ""
        self.handle = handle
        self.entries = {entry.filename[len(prefix):]: entry for entry in handle.infolist()
                        if entry.filename.startswith(prefix) and not entry.is_dir()}
        if not self.entries and strip_root:
            raise ValueError("expected a rooted upstream source archive")

    def read(self, name):
        return self.handle.read(self.entries[name])

    def text(self, name):
        return self.read(name).decode("utf-8-sig")

    def json(self, name):
        return json.loads(self.read(name))


@dataclass(frozen=True)
class InputFile:
    origin: str
    path: str
    size: int
    upload_name: str = ""
    digest: str = ""


@dataclass
class Case:
    id: str
    split: str
    prompt: str = ""
    inputs: list[InputFile] = field(default_factory=list)
    missing: list[str] = field(default_factory=list)
    product_blocks: list[str] = field(default_factory=list)
    judge_blocks: list[str] = field(default_factory=list)
    grading: str = ""
    details: dict = field(default_factory=dict)

    def check_upload(self, *, upload_limit=TABLE_LIMIT):
        if len(self.inputs) > 12:
            self.product_blocks.append("Project messages accept at most 12 source attachments.")
        if len({item.upload_name.casefold() for item in self.inputs}) != len(self.inputs):
            self.product_blocks.append("Project uploads require distinct source names.")
        for item in self.inputs:
            if not item.upload_name:
                self.product_blocks.append(f"No native project upload for {item.path}.")
            elif not 0 < item.size <= upload_limit:
                self.product_blocks.append(f"{item.path} exceeds the native snapshot limit or is empty.")
        if len(self.prompt) > 8000:
            self.product_blocks.append("The upstream prompt exceeds the daily message limit.")

    @property
    def ready(self):
        return bool(self.prompt and self.inputs and self.grading and not (self.missing or self.product_blocks
                                                                         or self.judge_blocks))

    def inventory(self):
        return {"id": self.id, "split": self.split, "question_available": bool(self.prompt),
                "inputs_checked": [vars(item) for item in self.inputs], "missing": self.missing,
                "product_blocks": self.product_blocks, "judge_blocks": self.judge_blocks,
                "grading": self.grading or None, "runner_candidate": self.ready, **self.details}


def _disk_input(root, name, upload_name=""):
    path = disk_path(root, name)
    if path.is_file() and path.stat().st_size:
        with path.open("rb") as handle:
            if not handle.read(len(LFS)).startswith(LFS):
                return InputFile("disk", name, path.stat().st_size, upload_name)
    return None


class SourceFiles:
    def __init__(self, root, archive):
        self.root = root
        self.archive = archive
        self.cache = {}

    def get(self, name, upload_name):
        key = name, upload_name
        if key not in self.cache:
            item, reason = self._get(*key)
            if item and upload_name.endswith(".pgdump") and item.size <= TABLE_LIMIT:
                from harness.tools.postgres_snapshot import read_snapshot

                try:
                    if item.origin == "disk":
                        with disk_path(self.root, item.path).open("rb") as source:
                            read_snapshot(source.read(TABLE_LIMIT + 1))
                    else:
                        read_snapshot(self.archive.read(item.path))
                except ValueError:
                    item, reason = None, f"{name}: unsupported PostgreSQL text snapshot"
            self.cache[key] = item, reason
        return self.cache[key]

    def _get(self, name, upload_name):
        relpath(name)
        entry = self.archive.entries.get(name)
        if entry is None:
            return None, f"{name}: absent from source manifest"
        if entry.file_size == 0:
            return None, f"{name}: empty source member"
        if entry.file_size <= 1024:
            raw = self.archive.read(name)
            if raw.startswith(LFS):
                digest = re.search(rb"(?m)^oid sha256:([0-9a-f]{64})\r?$", raw)[1].decode()
                size = int(re.search(rb"(?m)^size (\d+)\r?$", raw)[1])
                local = disk_path(self.root, "lfs/" + name)
                if not local.is_file():
                    reason = "missing Git LFS payload"
                elif local.stat().st_size != size:
                    reason = "size differs from Git LFS pointer"
                elif sha256_file(local) != digest:
                    reason = "SHA-256 differs from Git LFS pointer"
                else:
                    return InputFile("disk", "lfs/" + name, size, upload_name, digest), ""
                return None, f"{name}: {reason} (expected {size} bytes, sha256 {digest})"
        return InputFile("archive", name, entry.file_size, upload_name), ""


def _add(case, result):
    item, missing = result
    if item:
        case.inputs.append(item)
    else:
        case.missing.append(missing)


def _dsbench(root, archive):
    revised = _disk_input(root, "data_analysis/data.zip")
    with ZipFile(disk_path(root, revised.path) if revised else BytesIO(archive.read(DS_ARCHIVE))) as handle:
        data = Archive(handle, strip_root=False)
        for row in json_lines(archive.read("data_analysis/data.json")):
            base = f"data/{relpath(row['id'])}/"
            intro_name = base + "introduction.txt"
            siblings = sorted(name for name in data.entries if name.startswith(base) and
                              not name.rsplit("/", 1)[-1].startswith("."))
            attachments = [name for name in siblings
                           if PurePosixPath(name).suffix.lower() not in {".txt", ".ipynb", ".py"}]
            excluded = [name for name in siblings if PurePosixPath(name).suffix.lower() in {".ipynb", ".py"}]
            for question in row["questions"]:
                qfile = base + str(relpath(question)) + ".txt"
                case = Case(f"{row['id']}/{question}", "analysis", grading=DS_GRADE,
                            details={"challenge": row["name"], "benchmark_url": row["url"],
                                     "attachment_archive": revised.path if revised else DS_ARCHIVE,
                                     "excluded_companion_code": excluded,
                                     "requires_input_review": True})
                if qfile in data.entries and intro_name in data.entries:
                    case.prompt = data.text(intro_name).strip() + "\n\n" + data.text(qfile).strip()
                else:
                    case.missing.extend(name for name in (intro_name, qfile) if name not in data.entries)
                for name in attachments:
                    suffix = PurePosixPath(name).suffix.lower()
                    upload = PurePosixPath(name).name if suffix in {".xlsx", ".csv", ".tsv"} else ""
                    origin = "dsbench_release" if revised else "dsbench_archive"
                    case.inputs.append(InputFile(origin, name, data.entries[name].file_size, upload))
                if not attachments:
                    case.missing.append("No workbook/data attachment in this copy; text-only completeness is unconfirmed.")
                if excluded or len(attachments) != 1 or not attachments[0].lower().endswith(".xlsx"):
                    case.product_blocks.append("Mixed or incomplete legacy inputs require review of exact per-question dependencies.")
                if not revised:
                    case.details["legacy_input_archive"] = True
                case.check_upload()
                yield case
    for row in json_lines(archive.read("data_modeling/data.json")):
        name = str(relpath(row["name"]))
        release = _disk_input(root, "data_modeling/data.zip")
        yield Case(name, "modeling", missing=["Competition prompt, train/test assets and evaluator inputs have not been materialized."],
                   product_blocks=["Competition training and submission execution not wired to the daily product."],
                   judge_blocks=["Competition-specific evaluator inputs and isolated execution needed."],
                   details={"benchmark_url": row["url"], "declared_size": row["size"],
                            "judge_script_present": f"data_modeling/evaluation/{name}_eval.py" in archive.entries,
                            "modeling_archive_present": bool(release)})


def _dataclawbench(root, archive):
    files = SourceFiles(root, archive)
    for name in sorted(archive.entries):
        if not re.fullmatch(r"tasks/task_.*\.md", name):
            continue
        _, frontmatter, body = re.split(r"^---\s*$", archive.text(name), maxsplit=2, flags=re.MULTILINE)
        meta = yaml.safe_load(frontmatter)
        prompt = re.search(r"^## Prompt\s*\n(.*?)(?=^## |\Z)", body, re.MULTILINE | re.DOTALL)
        case = Case(meta["id"], meta["category"], prompt[1].strip() if prompt else "",
                    product_blocks=["Official relative workspace and mixed file contract are not staged by daily uploads."],
                    judge_blocks=["Official rubric requires a separate LLM judge."],
                    details={"upstream_grading_type": meta["grading_type"]})
        for file in meta["workspace_files"]:
            _add(case, files.get("assets/" + file["source"], ""))
        if "assets/" + meta["gold_file"] not in archive.entries:
            case.judge_blocks.append("Gold reference file absent from source archive.")
        if not case.prompt:
            case.missing.append(f"{name}: missing Prompt section")
        case.details["workspace_destinations"] = [str(relpath(file["dest"])) for file in meta["workspace_files"]]
        yield case


def database_source(client):
    kind = client["db_type"]
    if kind == "postgres":
        path, suffix = relpath(client["sql_file"]), ".pgdump"
    elif kind in ("sqlite", "duckdb"):
        path, suffix = relpath(client["db_path"]), "." + kind
    else:
        raise ValueError("unsupported database source")
    return str(path), path.stem + suffix


def _dataagentbench(root, archive):
    files = SourceFiles(root, archive)
    listed = {(row["dataset"].casefold(), row["queryId"]) for row in archive.json("docs/data/queries.json")}
    seen = set()
    for name in sorted(archive.entries):
        match = re.fullmatch(r"(query_([^/]+))/(query\d+)/query.json", name)
        if not match:
            continue
        base, dataset, query = match.groups()
        key = dataset.casefold(), query
        seen.add(key)
        prompt = archive.json(name)
        case = Case(f"{base}/{query}", "website" if key in listed else "repository_only", grading=DAB_GRADE)
        if isinstance(prompt, str) and prompt.strip():
            case.prompt = prompt.strip()
            description = base + "/db_description.txt"
            if description in archive.entries:
                case.prompt += "\n\n" + archive.text(description).strip()
        else:
            case.missing.append(f"{name}: expected a nonempty question string")
        clients = yaml.safe_load(archive.text(base + "/db_config.yaml"))["db_clients"]
        for client in clients.values():
            kind = client["db_type"]
            if kind in {"sqlite", "duckdb", "postgres"}:
                path, upload_name = database_source(client)
                _add(case, files.get(base + "/" + path, upload_name))
            elif kind == "mongo":
                prefix = base + "/" + client["dump_folder"].rstrip("/") + "/"
                members = [member for member in archive.entries if member.startswith(prefix) and member.endswith(".bson")]
                if not members:
                    case.missing.append(f"{prefix}: no BSON dump in source manifest")
                for member in members:
                    _add(case, files.get(member, ""))
            else:
                case.product_blocks.append(f"Unknown upstream database type {kind}.")
        for suffix in ("validate.py", "ground_truth.csv"):
            if f"{case.id}/{suffix}" not in archive.entries:
                case.judge_blocks.append(f"Missing upstream evaluator input {suffix}.")
        case.details["db_types"] = sorted({client["db_type"] for client in clients.values()})
        case.details["uses_upstream_hints"] = False
        case.check_upload()
        yield case
    if listed - seen:
        raise ValueError("website query IDs are absent from the repository copy")


def _spider2(root):
    path = disk_path(root, "spider2-lite.jsonl")
    for row in json_lines(path.read_bytes()):
        case_id = row["instance_id"]
        local = case_id.startswith("local")
        dbid = row["db"]
        case = Case(case_id, "sqlite" if local else "cloud", row["question"],
                    product_blocks=["Daily DuckDB snapshot queries do not establish Spider dialect/result parity."],
                    judge_blocks=["Spider Lite execution/result evaluator is not wired."],
                    details={"database": dbid, "external_knowledge": row.get("external_knowledge"),
                             "temporal": row.get("temporal")})
        if local:
            relative = f"spider2-lite/resource/databases/{dbid}/{dbid}.sqlite"
            _add(case, (_disk_input(root, relative, f"{dbid}.sqlite"), f"{relative}: local SQLite not staged"))
        else:
            case.missing.append(f"Cloud database access for {dbid} has not been configured.")
        if knowledge := row.get("external_knowledge"):
            relative = f"spider2-lite/resource/documents/{knowledge}"
            _add(case, (_disk_input(root, relative), f"{relative}: external knowledge not staged"))
        yield case


def _datascibench(root, archive):
    hub = json.loads(disk_path(root, "hf.json").read_bytes())
    hub_names = [row["rfilename"] for row in hub["siblings"]]
    for name in sorted(archive.entries):
        if not (match := re.fullmatch(r"data/([^/]+)/prompt.json", name)):
            continue
        case_id = match[1]
        row = archive.json(name)
        kind = row["data_source_type"]
        case = Case(case_id, kind, row["prompt"],
                    product_blocks=["Task needs executable code, generated files or model training under task-specific isolation."],
                    judge_blocks=["DataSciBench metrics require an isolated execution-scoring runner."],
                    details={"metric_available": f"metric/{case_id}/metric.yaml" in archive.entries})
        prefix = f"DataSciBench-data/{case_id}/"
        listed = [member for member in hub_names if member.startswith(prefix) and
                  not member.endswith((".DS_Store", "/prompt.json"))]
        for member in listed:
            relative = "hf/" + member
            _add(case, (_disk_input(root, relative), f"{relative}: listed payload not staged"))
        if not listed and not kind.startswith("1"):
            case.missing.append("Dependent task has no input manifest in the available Hub tree; resolve the prompt's external inputs.")
        if not case.details["metric_available"]:
            case.judge_blocks.append("Task-local metric YAML absent from source archive.")
        if not kind.startswith("1") and _disk_input(root, "hf/DataSciBench_GroundTruth_Data.zip") is None:
            case.judge_blocks.append("Authorized ground-truth data archive not staged.")
        yield case


def _gaia(root):
    hub = json.loads(disk_path(root, "metadata.json").read_bytes())
    names = [row["rfilename"] for row in hub["siblings"] if row["rfilename"].startswith("2023/")]
    for split in ("validation", "test"):
        canonical = f"2023/{split}/metadata.parquet"
        metadata = _disk_input(root, canonical)
        if metadata is None:
            for name in names:
                if name.startswith(f"2023/{split}/"):
                    yield Case(name, split, missing=[f"{canonical}: gated task rows not staged"],
                               judge_blocks=["Authorized task rows and attachments are required."],
                               details={"record_kind": "hub_manifest_file", "gated": hub.get("gated"),
                                        "manifest_file_present": bool(_disk_input(root, name))})
            continue
        import pyarrow.parquet as pq

        rows = pq.read_table(disk_path(root, canonical), columns=["task_id", "Question", "Level", "file_name"])
        for row in rows.to_pylist():
            case = Case(str(row["task_id"]), split, row["Question"],
                        product_blocks=["GAIA attachment and multi-hop web execution have not been integrated."],
                        judge_blocks=["GAIA official answer normalization/submission is not wired."],
                        details={"record_kind": "task", "level": row["Level"]})
            if filename := row["file_name"]:
                relative = f"2023/{split}/{filename}"
                _add(case, (_disk_input(root, relative), f"{relative}: required attachment not staged"))
            yield case


def inspect_cases(dataset, root):
    if dataset == "spider2":
        cases = list(_spider2(root))
    elif dataset == "gaia":
        cases = list(_gaia(root))
    else:
        loaders = {"dsbench": _dsbench, "dataclawbench": _dataclawbench,
                   "dataagentbench": _dataagentbench, "datascibench": _datascibench}
        with ZipFile(root / "source.zip") as handle:
            cases = list(loaders[dataset](root, Archive(handle)))
    if not cases or len({case.id for case in cases}) != len(cases):
        raise ValueError(f"{dataset} produced zero records or duplicate case IDs")
    return cases
