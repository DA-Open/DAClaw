"""Independent scoring of one sealed, selected memory benchmark submission."""
import csv
from collections import defaultdict
from importlib.util import find_spec
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from tempfile import TemporaryDirectory

from . import personal_m1_inputs as m1
from .batch_memory import _decode_persona_questions, _document, _pinned

_BINARY_MAB = {"exact_match", "substring_exact_match"}
_ALWAYS_PENDING = {"longmemeval", "mempabench", "halo"}
_MAB_MODULES = ("numpy", "nltk", "tiktoken", "rouge_score", "editdistance")


def _require(condition):
    if not condition:
        raise ValueError("selected memory assessment evidence mismatch")


def _mab_assets(folder):
    _pinned(folder, "upstream/utils/eval_other_utils.py", m1.MAB_SCORE_HASH)
    _pinned(folder, "entity2id.json", m1.MAB_ENTITY_HASH)


def _score_env():
    return {key: os.environ[key] for key in ("SYSTEMROOT", "WINDIR", "PYTHONPATH", "TEMP", "TMP", "TMPDIR")
            if key in os.environ}


def _mab_python():
    python = Path(os.getenv("DARA_EVAL_MAB_PYTHON") or sys.executable)
    if not python.is_absolute() or not python.is_file():
        return None
    if python == Path(sys.executable):
        return python if all(find_spec(name) is not None for name in _MAB_MODULES) else None
    check = "import importlib.util, sys; sys.exit(not all(importlib.util.find_spec(n) for n in sys.argv[1:]))"
    try:
        result = subprocess.run([str(python), "-s", "-B", "-c", check, *_MAB_MODULES], env=_score_env(),
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=8, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return python if result.returncode == 0 else None


def memory_metric(folder, case):
    """Return the selected binary metric, if the task has one."""
    _, metric, _ = m1.mab_score_input(Path(folder).absolute(), case)
    return metric if metric in _BINARY_MAB else None


def memory_score(folder, case, evidence, dest) -> bool | None:
    folder = Path(folder).absolute()
    source, metric, gold = m1.mab_score_input(folder, case, with_answer=True)
    reply = evidence.get("output")
    _require(evidence.get("qa_pair_id") == case and evidence.get("source") == source
             and evidence.get("verified") is True and isinstance(reply, str) and reply.strip())
    if metric not in _BINARY_MAB:
        return None
    try:
        _mab_assets(folder)
    except FileNotFoundError:
        return None

    python = _mab_python()
    if python is None:
        return None
    with TemporaryDirectory(prefix="memory-score-", dir=Path(dest).absolute()) as work:
        scratch = Path(work)
        inputs, result = scratch / "inputs", scratch / "metrics.json"
        inputs.mkdir()
        filename = source.replace("*", "_star") + "_dara.json"
        record = dict(qa_pair_id=case, output=reply, answer=gold, dara_verified=True)
        (inputs / filename).write_text(json.dumps({"data": [record]}), encoding="utf-8")
        env = _score_env()
        env.update(HOME=str(scratch), USERPROFILE=str(scratch))
        subprocess.run([str(python), "-s", "-B", "-X", "utf8", "-m", __package__ + ".personal_m1_score",
                        str(folder), str(inputs), str(result)], env=env, check=True, timeout=65)
        report = json.loads(result.read_bytes())["metrics"][source]
    _require(type(report["count"]) is int and type(report["succeeded"]) is int
             and report["count"] == report["succeeded"] == 1 and report["metric"] == metric
             and report["per_question"].keys() == {case})
    value = report["per_question"][case]
    _require(type(value) in (int, float) and value in (0, 1))
    return bool(value)


def _persona_id(case):
    if not re.fullmatch(r"[0-9]{1,16}/[0-9A-Za-z_.:-]{1,160}", case):
        raise ValueError("invalid PersonaMem-v3 task ID")
    user, query = case.split("/", 1)
    if query in {".", ".."}:
        raise ValueError("invalid PersonaMem-v3 query ID")
    return user, query


def _persona_policy(row):
    task = row["task_type"]
    instance = row.get("instance_full") or row
    if not isinstance(instance, dict):
        raise ValueError("invalid PersonaMem-v3 instance metadata")
    eligible = (task == "chatbot_personalized_response"
                and instance.get("arm", "proactive") in {"proactive", "contradiction"}
                and instance.get("action") != "asked_not_to_personalize")
    _require(type(row.get("ts")) is int and row["ts"] > 0)
    return task, row["ts"], eligible


def _persona_group(folder, user, queries):
    selected = {}
    for row in _document(folder, f"backend/{user}/test.json", decode_json=_decode_persona_questions):
        query = row["query_id"]
        if query in queries:
            _require(query not in selected)
            selected[query] = _persona_policy(row)
    _require(selected.keys() == queries)
    return selected


def _persona_task(folder, case):
    user, query = _persona_id(case)
    return user, query, *_persona_group(folder, user, {query})[query]


def _persona_archive(folder):
    from .personal_m2_persona_score import CODE_SHA

    _pinned(folder, "official-code.zip", CODE_SHA)


def _persona_assets(folder, user):
    from .personal_m2_persona import CHAT_APPS, SOCIAL_APPS

    for app in (*CHAT_APPS, *SOCIAL_APPS):
        m1.restricted_file(folder, f"backend/{user}/{app}.json")
    profile = f"backend/{user}/profile.json"
    if (folder / profile).exists():
        m1.restricted_file(folder, profile)


def _saved_reply(evidence, dataset, case):
    row, = evidence["runs"]
    reply = row["reply"]["text"]
    _require(evidence.get("dataset") == dataset and evidence.get("case") == case
             and evidence.get("query_indexed") is False and evidence.get("status") == "delivered"
             and row.get("verified") is True and isinstance(reply, str) and reply.strip())
    return reply


def persona_targets(folder, case, evidence, dest) -> list[int] | None:
    from .personal_m2_persona import export_replay
    from .personal_probes import score_persona_saved

    folder = Path(folder).absolute()
    user, query, task, cutoff, eligible = _persona_task(folder, case)
    reply = _saved_reply(evidence, "personamem-v3", case)
    _require(evidence["coverage"]["task_type"] == task and evidence["coverage"].get("history_cut") == cutoff)
    if not eligible:
        return None
    try:
        _persona_archive(folder)
        _persona_assets(folder, user)
    except FileNotFoundError:
        return None
    with TemporaryDirectory(prefix="persona-score-", dir=Path(dest).absolute()) as work:
        scratch = Path(work)
        export_replay(scratch, [dict(user_id=user, query_id=query, task=task, agent_response=reply, status="ok")])
        (scratch / "result.json").write_text(json.dumps(evidence), encoding="utf-8")
        result = score_persona_saved(folder, scratch)
        _require(result["exit_code"] == 0 and result["external_judge"] == "disabled")
        path, = (scratch / "offline-official-replay").rglob("results.csv")
        with path.open(encoding="utf-8-sig", newline="") as stream:
            record, = csv.DictReader(stream)
    _require(record["status"] == "ok" and record["query_id"] == query and record["user_id"] == user
             and record["task_type"] == task and record["agent_response"] == reply)
    metrics = json.loads(record["metrics_json"])
    n, recall = metrics["num_target"], metrics["target_match_recall"]
    _require(type(n) is int and 0 <= n <= 1000 and type(recall) in (float, int) and 0 <= recall <= 1)
    if n == 0:
        _require(recall == 0)
        return None
    hits = round(recall * n)
    _require(abs(recall - hits / n) < 1e-6)
    return [hits, n]


def _v2_tasks(folder, cases):
    from . import extended_m1 as ext

    selected = set(cases)
    _require(all(re.fullmatch(r"[a-f0-9]{8}", case) for case in selected))
    questions, histories = ext._metadata(folder)
    matches = [row for row in questions if row["id"] in selected]
    _require(len(matches) == len(selected) and {row["id"] for row in matches} == selected)
    return {row["id"]: (ext._local_text_metric(row), histories[row["id"]]) for row in matches}


def longmem_v2_score(folder, case, evidence) -> bool | None:
    from . import extended_m1 as ext

    folder = Path(folder).absolute()
    reply = _saved_reply(evidence, "longmemeval-v2-small", case)
    eligible, history = _v2_tasks(folder, (case,))[case]
    if not eligible:
        return None
    coverage = evidence["coverage"]
    if coverage.get("scope") == "verified prefix diagnostic":
        return None
    _require(coverage.get("scope") == "full text haystack" and coverage.get("screenshots_included") is False
             and coverage.get("expected_history") == coverage.get("history_count") == 100
             and coverage.get("source_sha256") == ext._LME_T and coverage.get("history_ids") == history)
    try:
        outcome = ext.grade_lme(folder, [dict(question_id=case, response_raw=reply, verified=True)])["scores"][case]
    except FileNotFoundError:
        return None
    _require(outcome["status"] == "graded" and type(outcome["passed"]) is bool)
    return outcome["passed"]


def _pending_mab(folder, flags):
    selected = defaultdict(list)
    for case in flags:
        split, ordinal, raw = m1._mab_selection(case)
        selected[split].append((case, ordinal, raw))
    binary = []
    for split, tasks in selected.items():
        try:
            rows = m1.mab_partition_metadata(folder, split)
        except FileNotFoundError:
            continue
        for case, ordinal, raw in tasks:
            if ordinal >= len(rows):
                raise ValueError("unknown MemoryAgentBench context")
            _, metric = m1.mab_case_source(rows[ordinal], raw)
            if metric in _BINARY_MAB:
                binary.append(case)
    if binary:
        _mab_assets(folder)
        flags.update(dict.fromkeys(binary, _mab_python() is None))


def _pending_persona(folder, flags):
    selected = defaultdict(dict)
    for case in flags:
        user, query = _persona_id(case)
        selected[user][query] = case
    gradeable = {}
    for user, cases in selected.items():
        try:
            policies = _persona_group(folder, user, set(cases))
        except FileNotFoundError:
            continue
        eligible = [cases[query] for query, (_, _, ready) in policies.items() if ready]
        if eligible:
            gradeable[user] = eligible
    if not gradeable:
        return
    _persona_archive(folder)
    for user, eligible in gradeable.items():
        try:
            _persona_assets(folder, user)
        except FileNotFoundError:
            continue
        flags.update(dict.fromkeys(eligible, False))


def _pending_v2(folder, flags):
    from . import extended_m1 as ext

    eligible = [case for case, (ready, _) in _v2_tasks(folder, flags).items() if ready]
    if eligible:
        _pinned(folder, "source.zip", ext._LME_CODE)
        flags.update(dict.fromkeys(eligible, False))


def pending_many(suite, cases, folder=None) -> dict[str, bool]:
    """Check the selected IDs once per corpus file, for this request only."""
    flags = dict.fromkeys(cases, True)
    if not flags:
        return flags
    inspect = {"memoryagentbench": _pending_mab, "personamem-v3": _pending_persona,
               "longmemeval-v2": _pending_v2}.get(suite)
    if inspect is None:
        return dict.fromkeys(flags, suite in _ALWAYS_PENDING)
    if folder is None:
        raise ValueError("selected memory assessment needs its authorized suite directory")
    try:
        inspect(Path(folder).absolute(), flags)
    except FileNotFoundError:
        return dict.fromkeys(flags, True)
    return flags


def pending(suite, case, folder=None) -> bool:
    """Whether a local verdict is definitely unavailable at preparation time."""
    return pending_many(suite, (case,), folder)[case]
