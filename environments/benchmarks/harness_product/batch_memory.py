"""Read-only task admission for the seven memory and proactive adapters."""
import ast
from collections import Counter
import json
import os
from pathlib import Path
import re
import shutil
import stat
from tempfile import TemporaryDirectory
from zipfile import BadZipFile, ZipFile

from .batch_index import TaskIndex
from . import personal_m1_inputs as m1

NATIVE_ARCHIVES = {
    "pare": ("pare-2611499.zip", "261149914a9e9dcacb12de620575c691d50e3c2e",
             "e61b48cc3f2c298e0162d508bcdbc4e55b7aab48d3522696671039420752c00b"),
    "halo": ("HALO-696b8e8.zip", "696b8e8f3f2cb27b1b43583e15c4a6ba7827fd7a",
             "7b64fa2bc9216d88b9b47639fac469427a62d052c22b3e64b070f1690b489d0d"),
}
_V2_TRAJECTORY_BYTES = 1195604539
_DOCUMENT_LIMIT = 16 * 1024 * 1024
_SPLITS = {
    "longmemeval": "S cleaned", "memoryagentbench": "官方分区", "longmemeval-v2": "Small 文本确定性",
    "mempabench": "公开事件配对", "personamem-v3": "授权文本", "pare": "full", "halo": "Arena",
}
_REASONS = {
    "longmemeval": "缺少可验证的 S 版输入。", "memoryagentbench": "缺少已校验的分区或提示模板。",
    "longmemeval-v2": "需完整 Small 文本历史及可验证的评分归档。",
    "mempabench": "缺少可连通的公开前后配对与事件。",
    "personamem-v3": "缺少获准的文本任务或截止时间前公开历史。",
    "pare": "缺少已验证的原生 PARE 归档。", "halo": "缺少已验证的原生 Arena 归档。",
}


def _index(suite, ids, files=(), by_task=None, pins=None, *, total=None):
    tasks = tuple(ids)
    count = len(tasks) if total is None else total
    if count < len(tasks) or len(set(tasks)) != len(tasks):
        raise ValueError("invalid task count or duplicate IDs")
    if not tasks:
        return TaskIndex(_SPLITS[suite], (), count, reason=_REASONS[suite])
    return TaskIndex(_SPLITS[suite], tasks, count, files, by_task or {}, pins or {})


def _pinned(root, name, digest):
    return m1.verified(m1.restricted_file(root, name), digest)


def _optional_pins(root, pins):
    try:
        for name, digest in pins.items():
            _pinned(root, name, digest)
    except (OSError, ValueError):
        return {}
    return pins


def _long(folder):
    path = _pinned(folder, m1.LONG_FILE, m1.LONG_HASH)
    ids = (row["question_id"] for row in m1.json_array(path))
    return _index("longmemeval", ids, (m1.LONG_FILE,), pins={m1.LONG_FILE: m1.LONG_HASH})


def _mab(folder):
    import pyarrow.parquet as pq

    _pinned(folder, m1.MAB_TEMPLATE, m1.TEMPLATE_HASH)
    pins = {m1.MAB_TEMPLATE: m1.TEMPLATE_HASH}
    extra = _optional_pins(folder, {"upstream/utils/eval_other_utils.py": m1.MAB_SCORE_HASH,
                                   "entity2id.json": m1.MAB_ENTITY_HASH})
    pins.update(extra)
    by_task = {}
    for split, digest in m1.MAB.items():
        name = m1.mab_partition(split)
        try:
            path = _pinned(folder, name, digest)
        except (OSError, ValueError):
            continue
        with pq.ParquetFile(path) as parquet:
            for ordinal, row in enumerate(parquet.read(columns=["metadata.qa_pair_ids"]).to_pylist()):
                for raw in row["metadata"]["qa_pair_ids"]:
                    key = m1.mab_task_id(split, ordinal, raw)
                    if key in by_task:
                        raise ValueError("duplicate question within MemoryAgentBench context")
                    by_task[key] = (name,)
        pins[name] = digest
    return _index("memoryagentbench", by_task, (m1.MAB_TEMPLATE, *extra), by_task, pins)


def _v2(folder):
    from . import extended_m1 as ext

    files = {
        "hf/questions.jsonl": ext._LME_Q, "hf/haystacks/lme_v2_small.json": ext._LME_H,
        "hf/trajectories.jsonl": ext._LME_T, "source.zip": ext._LME_CODE,
    }
    if m1.restricted_file(folder, "hf/trajectories.jsonl").stat().st_size != _V2_TRAJECTORY_BYTES:
        raise ValueError("incomplete Small trajectory file")
    _pinned(folder, "source.zip", ext._LME_CODE)
    questions, _ = ext._metadata(folder)
    ids = (row["id"] for row in questions if ext._local_text_metric(row))
    return _index("longmemeval-v2", ids, tuple(files), pins=files)


def _directory(folder, name):
    path = folder / name
    if path.resolve(strict=True) != path or not path.is_dir():
        raise ValueError("source directory is not inside the authorized root")
    return path


def _document(folder, name, *, yaml_document=False, decode_json=json.loads):
    path = m1.restricted_file(folder, name)
    with path.open("rb") as stream:
        size = os.fstat(stream.fileno()).st_size
        if size > _DOCUMENT_LIMIT:
            raise ValueError("metadata exceeds the allowed bound")
        raw = stream.read(size + 1)
    if len(raw) != size:
        raise ValueError("metadata changed during the read")
    if yaml_document:
        import yaml

        try:
            return yaml.load(raw, Loader=getattr(yaml, "CSafeLoader", yaml.SafeLoader))
        except yaml.YAMLError as exc:
            raise ValueError("invalid YAML metadata") from exc
    return decode_json(raw)


def _decode_persona_questions(raw):
    from pydantic_core import from_json

    try:
        return from_json(raw, cache_strings=False, allow_partial=False)
    except ValueError:
        # Preserve the standard decoder's supported encodings and depth.
        return json.loads(raw)


def _mempa(folder):
    from .personal_probes_inputs import _mempa_clock

    by_task = {}
    total = 0
    for uid in ("user_a", "user_b", "user_c", "user_d"):
        if not (folder / uid).exists():
            continue
        prefix = f"{uid}/Authoring"
        probe = f"{prefix}/probe"
        outline = f"{probe}/outline/{uid}/outline.yaml"
        schedule = f"{prefix}/outline/drafts/{uid}/outline.yaml"
        drafts = f"{probe}/drafts/{uid}"
        published = f"{prefix}/sessions/forced/transcripts/{uid}"
        slots = {row["id"]: row for row in _document(folder, outline, yaml_document=True)["probes"]}
        sessions = _document(folder, schedule, yaml_document=True)["sessions"]
        clocks = {row["identity"]["acc_num"]: _mempa_clock({"clock": row["story"]})
                  for row in sessions if row["identity"]["session_type"] == "evolving_event"}
        events = {}
        for path in _directory(folder, published).glob("*/transcript.yaml"):
            name = path.relative_to(folder).as_posix()
            document = _document(folder, name, yaml_document=True)
            event = document["event"]
            source = event["source_acc_num"]
            public_turn = any(item["type"] == "message" and item.get("source") == "user"
                              and item.get("visibility") == "both" for exchange in document["exchanges"]
                              for item in exchange["items"])
            events.setdefault((event["target_cell"], source), []).append((name, public_turn))
        for probe_id in sorted(slots):
            if not re.fullmatch(r"fin_[0-9]{2}", probe_id):
                continue
            final_path = f"{drafts}/{probe_id}/{probe_id}.yaml"
            final = _document(folder, final_path, yaml_document=True)
            pre_id = final["meta"].get("pairs_with")
            if not pre_id or not re.fullmatch(r"pre_[0-9]{2}", pre_id) or pre_id not in slots:
                continue
            source = slots[pre_id]["before_acc"]
            candidates = events.get((final["meta"]["cell"], source), ())
            if (len(candidates) != 1 or not candidates[0][1] or source not in clocks
                    or not _mempa_clock(slots[pre_id]) < clocks[source] <= _mempa_clock(slots[probe_id])):
                continue
            total += 1
            pre_path = f"{drafts}/{pre_id}/{pre_id}.yaml"
            before = _document(folder, pre_path, yaml_document=True)
            backed = []
            try:
                for row in (before, final):
                    for entry in row.get("world", ()):
                        if entry.get("role") != "backing" or not isinstance(entry.get("path"), str):
                            continue
                        target = f"{uid}/data/state_fixtures/{uid}/{entry['path']}"
                        if m1.restricted_file(folder, target).suffix not in {".txt", ".md"}:
                            raise ValueError("MemPABench backing source is not text")
                        backed.append(target)
            except (OSError, ValueError):
                continue
            by_task[f"{uid}/{probe_id}"] = tuple(dict.fromkeys(
                (outline, schedule, final_path, pre_path, candidates[0][0], *backed)))
    return _index("mempabench", by_task, by_task=by_task, total=total)


def _persona(folder):
    from .personal_m2_persona import (
        CHAT_APPS, SOCIAL_APPS, TEXT_TASKS, persona_event_visible, persona_forget_times, persona_public_post,
        persona_user_text,
    )
    from .personal_m2_persona_score import CODE_SHA

    def earliest_history(user):
        earliest = None
        for app in (*CHAT_APPS, *SOCIAL_APPS):
            events = _document(folder, f"backend/{user}/{app}.json")
            removed = persona_forget_times(app, events)
            for event in events:
                time = event.get("source_timestamp")
                if (type(time) is not int or time <= 0 or (earliest is not None and time >= earliest)
                        or time in removed or not persona_event_visible(app, event)):
                    continue
                if any(persona_user_text(app, event)) or (app in SOCIAL_APPS and persona_public_post(event)):
                    earliest = time
        return earliest

    by_task = {}
    total = 0
    for user in sorted(_directory(folder, "backend").iterdir()):
        if not re.fullmatch(r"[0-9]{1,16}", user.name):
            continue
        leaf = f"backend/{user.name}"
        try:
            queries = _document(folder, f"{leaf}/test.json", decode_json=_decode_persona_questions)
        except FileNotFoundError:
            continue
        try:
            start = earliest_history(user.name)
        except FileNotFoundError:
            start = None
        files = tuple(f"{leaf}/{name}.json" for name in ("test", *CHAT_APPS, *SOCIAL_APPS))
        for row in queries:
            text, stamp, key = row.get("user_query"), row.get("ts"), row.get("query_id")
            if (row.get("task_type") in TEXT_TASKS and type(stamp) is int and stamp > 0
                    and isinstance(text, str) and len(text) <= 8000 and text.strip()
                    and isinstance(key, str) and re.fullmatch(r"[0-9A-Za-z_.:-]{1,160}", key)
                    and key not in {".", ".."}):
                total += 1
                if start is None or stamp <= start:
                    continue
                task = f"{user.name}/{key}"
                if task in by_task:
                    raise ValueError("duplicate PersonaMem task")
                by_task[task] = files
    pins = _optional_pins(folder, {"official-code.zip": CODE_SHA})
    return _index("personamem-v3", by_task, tuple(pins), by_task, pins, total=total)


def _archive_names(archive, prefix):
    names = {}
    normalized = set()
    for entry in archive.infolist():
        name = entry.filename.removesuffix("/")
        parts = name.split("/")
        if (parts[0] != prefix or any(part in {"", ".", ".."} or ":" in part or "\\" in part
                    or part.rstrip(" .") != part for part in parts)
                or stat.S_ISLNK(entry.external_attr >> 16) or name.casefold() in normalized):
            raise ValueError("unsafe archive member")
        normalized.add(name.casefold())
        if not entry.is_dir():
            names["/".join(parts[1:])] = entry
    return names


def _native_tasks(suite, archive, names):
    if suite == "pare":
        ids = tuple(archive.read(names["data/splits/full.txt"]).decode().split())
        definitions = Counter()
        for name, entry in names.items():
            if re.fullmatch(r"pare/scenarios/benchmark/[^/]+\.py", name):
                for node in ast.walk(ast.parse(archive.read(entry))):
                    if (isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and
                            node.func.id == "register_scenario" and node.args and isinstance(node.args[0], ast.Constant)):
                        definitions[node.args[0].value] += 1
        if any(definitions[case] != 1 for case in ids):
            raise ValueError("PARE split disagrees with the native registry")
        return {case: None for case in ids} if len(set(ids)) == len(ids) else {}

    cases = {}
    for name in sorted(names):
        if not re.fullmatch(r"domains/[^/]+/instances/[^/]+/scenarios/[^/]+/[^/]+\.json", name):
            continue
        _, domain, _, instance, _, _, leaf = name.split("/")
        key = f"{domain}/{instance}/{leaf.removesuffix('.json')}"
        if key in cases or f"domains/{domain}/instances/{instance}/profile.json" not in names:
            raise ValueError("inconsistent HALO case files")
        cases[key] = name
    return cases


def _trusted_archive(suite, folder):
    name, version, pin = NATIVE_ARCHIVES[suite]
    prefix = ("pare-" if suite == "pare" else "HALO-") + version
    return _pinned(folder, name, pin), prefix, version


def _native(suite, folder):
    path, prefix, version = _trusted_archive(suite, folder)
    with ZipFile(path) as archive:
        if archive.comment != version.encode():
            raise ValueError("unexpected upstream archive revision")
        cases = _native_tasks(suite, archive, _archive_names(archive, prefix))
    return _index(suite, cases, (path.name,), pins={path.name: NATIVE_ARCHIVES[suite][2]})


def prepare_native(suite: str, folder: Path, selected: tuple[str, ...]) -> Path:
    """Materialize pinned native inputs in the fresh batch snapshot before sealing it."""
    folder = folder.absolute()
    path, prefix, version = _trusted_archive(suite, folder)
    target = folder / prefix
    if os.path.lexists(target):
        raise FileExistsError("native snapshot already exists")
    with ZipFile(path) as archive:
        if archive.comment != version.encode():
            raise ValueError("unexpected upstream archive revision")
        names = _archive_names(archive, prefix)
        cases = _native_tasks(suite, archive, names)
        if not selected or len(selected) != len(set(selected)) or set(selected) - cases.keys():
            raise ValueError("unknown or duplicate native task")
        use = set()
        if suite == "halo":
            for key in selected:
                name = cases[key]
                instance = name.split("/scenarios/", 1)[0]
                use.add(name)
                use.add(instance + "/profile.json")
                use.update(n for n in names if n.startswith((instance + "/data/", instance + "/app/")))
        with TemporaryDirectory(prefix=".pinned-", dir=folder) as temporary:
            staged = Path(temporary) / prefix
            staged.mkdir()
            for name, entry in names.items():
                shared = (name.startswith(("pare/", "data/")) or name == "LICENSE" if suite == "pare" else
                          name.startswith(("env/", "evaluation/")) or name in {
                              "benchmark_catalog.py", "benchmark_plan.json", "command_parser.py", "llm_client.py"})
                if not shared and name not in use:
                    continue
                output = staged / name
                output.parent.mkdir(parents=True, exist_ok=True)
                with archive.open(entry) as source, output.open("xb") as stream:
                    shutil.copyfileobj(source, stream)
            staged.rename(target)
    return target


def discover(suite: str, folder: Path) -> TaskIndex:
    folder = folder.absolute()
    try:
        if folder.resolve(strict=True) != folder or not folder.is_dir():
            raise ValueError("invalid dataset folder")
        if suite in NATIVE_ARCHIVES:
            return _native(suite, folder)
        return {"longmemeval": _long, "memoryagentbench": _mab, "longmemeval-v2": _v2,
                "mempabench": _mempa, "personamem-v3": _persona}[suite](folder)
    except (OSError, ValueError, TypeError, KeyError, RuntimeError, ImportError, BadZipFile):
        return TaskIndex(_SPLITS.get(suite, "本机资料"), (), 0,
                         reason=_REASONS.get(suite, "不支持此套件的本机批量索引。"))


async def generate_memory(suite, bank, out, spec) -> tuple:
    from .personal_cli import execute

    if suite not in {"longmemeval", "memoryagentbench"}:
        raise ValueError("unsupported memory generation suite")
    await execute(suite, "formal", bank / "official" / suite, out, limit=1, task=spec.task, max_calls=spec.calls)
    case, = (out / "product-cases.jsonl").read_bytes().splitlines()
    line, = (out / "hypotheses.jsonl").read_bytes().splitlines()
    turn, = json.loads(case)["turns"]
    prediction = json.loads(line)
    if turn["id"] != spec.task or prediction.get("question_id", prediction.get("qa_pair_id")) != spec.task:
        raise ValueError("wrong question")
    return len(turn.get("task", {}).get("model_measurements", ())), turn["verified"], "hypotheses.jsonl"
