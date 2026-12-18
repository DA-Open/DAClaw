import csv
from hashlib import sha256
import json
from pathlib import Path
from zipfile import ZipFile

import pytest

from environments.benchmarks.harness_product import batch_memory_grade as grade
from environments.benchmarks.harness_product import extended_m1 as ext
from environments.benchmarks.harness_product import personal_m1_inputs as m1
from harness.research_benchmarks import SAMPLES


def put(root, name, data):
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data if isinstance(data, bytes) else json.dumps(data).encode())
    return sha256(path.read_bytes()).hexdigest()


def test_mab_grades_selected_context_with_its_own_metric(tmp_path, monkeypatch):
    import pyarrow as pa
    import pyarrow.parquet as pq
    from environments.benchmarks.harness_product import personal_m1_score as upstream

    bank, dest = tmp_path / "bank", tmp_path / "out"
    dest.mkdir()
    first = SAMPLES["memoryagentbench"].task
    second = f"Accurate_Retrieval/1/{first}"
    sources = ["ruler_qa1", "icl_synthetic"]
    partition = bank / m1.mab_partition("Accurate_Retrieval")

    def publish_partition():
        partition.parent.mkdir(parents=True, exist_ok=True)
        pq.write_table(pa.Table.from_pylist([
            {"metadata": {"source": source, "qa_pair_ids": [first]}, "answers": [[answer]]}
            for source, answer in zip(sources, ("alpha", "beta"), strict=True)
        ]), partition, row_group_size=1)
        monkeypatch.setattr(m1, "MAB", {"Accurate_Retrieval": sha256(partition.read_bytes()).hexdigest()})

    publish_partition()
    code = b"""def post_process(reply, answer, config):
    exact = config['sub_dataset'].startswith('icl_')
    key = 'exact_match' if exact else 'substring_exact_match'
    text = reply['output']
    return {key: text == answer[0] if exact else answer[0] in text}, {}
"""
    scorer = put(bank, "upstream/utils/eval_other_utils.py", code)
    entity = put(bank, "entity2id.json", {})
    for module in (m1, upstream):
        monkeypatch.setattr(module, "MAB_SCORE_HASH", scorer)
        monkeypatch.setattr(module, "MAB_ENTITY_HASH", entity)
    monkeypatch.delenv("DARA_EVAL_MAB_PYTHON", raising=False)
    monkeypatch.setattr(grade, "find_spec", lambda name: object())
    monkeypatch.setenv("OPENAI_API_KEY", "synthetic-key-should-stay-outside-child")
    calls = []

    def run(command, *, env, check, timeout):
        folder, inputs, output = map(Path, command[-3:])
        assert check and timeout == 65 and folder == bank
        assert "OPENAI_API_KEY" not in env and Path(env["USERPROFILE"]).is_relative_to(dest)
        calls.append(inputs)
        output.write_text(json.dumps(upstream.score(folder, inputs)), encoding="utf-8")

    monkeypatch.setattr(grade.subprocess, "run", run)
    old = dict(qa_pair_id=first, source=sources[0], output="I found alpha.", verified=True)
    new = dict(qa_pair_id=second, source=sources[1], output="I found beta.", verified=True)
    assert grade.memory_score(bank, first, old, dest) is True
    assert grade.memory_metric(bank, first) == "substring_exact_match"
    assert grade.memory_score(bank, second, new, dest) is False
    assert grade.memory_score(bank, second, dict(new, output="beta"), dest) is True
    assert grade.memory_metric(bank, second) == "exact_match"
    assert grade.pending("memoryagentbench", second, bank) is False
    with monkeypatch.context() as counted:
        visits = []
        original = m1.verified

        def verify(path, digest):
            visits.append(path)
            return original(path, digest)

        counted.setattr(m1, "verified", verify)
        assert grade.pending_many("memoryagentbench", (first, second), bank) == {first: False, second: False}
        assert visits.count(partition) == 1 and len(visits) == 3
        with pytest.raises(ValueError):
            grade.pending_many("memoryagentbench", (first, "../0/bad"), bank)
    with monkeypatch.context() as missing:
        missing.setattr(grade, "find_spec", lambda name: None if name == "nltk" else object())
        assert grade.pending("memoryagentbench", second, bank)
        assert grade.memory_score(bank, second, new, dest) is None
    with pytest.raises(ValueError):
        grade.memory_score(bank, second, old, dest)
    for source in ("infbench_text", "recsys_redial", "ruler_niah_multivalue"):
        sources[1] = source
        publish_partition()
        assert grade.pending("memoryagentbench", second, bank)
        assert grade.memory_score(bank, second, dict(new, source=source), dest) is None
    assert len(calls) == 3 and list(dest.iterdir()) == []
    with pytest.raises(ValueError):
        grade.pending("memoryagentbench", "../0/any", bank)
    put(bank, "upstream/utils/eval_other_utils.py", b"untrusted replacement")
    with pytest.raises(ValueError, match="SHA256 mismatch"):
        grade.memory_score(bank, first, old, dest)
    assert len(calls) == 3


def saved(dataset, case, coverage):
    return dict(dataset=dataset, case=case, coverage=coverage, query_indexed=False, status="delivered",
                runs=[dict(verified=True, reply={"text": "synthetic answer"})])


def test_persona_replay_binds_query_task_and_denominator(tmp_path, monkeypatch):
    from environments.benchmarks.harness_product import personal_m2_persona as persona
    from environments.benchmarks.harness_product import personal_m2_persona_score as scorer
    from environments.benchmarks.harness_product import personal_probes

    bank, dest = tmp_path / "bank", tmp_path / "out"
    dest.mkdir()
    first = SAMPLES["personamem-v3"].task
    second = "1/1:0001:fixture"
    task = "chatbot_personalized_response"
    rows = [dict(query_id=case.split("/")[1], task_type=task, ts=timestamp, instance_full={"arm": "proactive"})
            for case, timestamp in ((first, 100), (second, 200))]
    put(bank, "backend/1/test.json", rows)
    for app in persona.CHAT_APPS + persona.SOCIAL_APPS:
        put(bank, f"backend/1/{app}.json", [])
    monkeypatch.setattr(scorer, "CODE_SHA", put(bank, "official-code.zip", b"synthetic pin"))
    reports = iter(({"num_target": 4, "target_match_recall": 0.5},
                    {"num_target": 2, "target_match_recall": 1},
                    {"num_target": 0, "target_match_recall": 0}))

    def score(folder, run):
        assert folder == bank and run.is_relative_to(dest)
        sealed = json.loads((run / "result.json").read_bytes())
        with (run / "upstream-replay/1/results.csv").open(encoding="utf-8", newline="") as stream:
            item, = csv.DictReader(stream)
        assert item["query_id"] == sealed["case"].split("/")[1]
        assert item["agent_response"] == sealed["runs"][0]["reply"]["text"]
        item["metrics_json"] = json.dumps(next(reports))
        output = run / "offline-official-replay/results.csv"
        output.parent.mkdir()
        with output.open("w", encoding="utf-8", newline="") as stream:
            writer = csv.DictWriter(stream, fieldnames=list(item))
            writer.writeheader()
            writer.writerow(item)
        return {"exit_code": 0, "external_judge": "disabled"}

    monkeypatch.setattr(personal_probes, "score_persona_saved", score)
    old = saved("personamem-v3", first, {"task_type": task, "history_cut": 100})
    new = saved("personamem-v3", second, {"task_type": task, "history_cut": 200})
    assert grade.persona_targets(bank, first, old, dest) == [2, 4]
    assert grade.persona_targets(bank, second, new, dest) == [2, 2]
    assert grade.persona_targets(bank, second, new, dest) is None
    assert grade.pending("personamem-v3", second, bank) is False
    with monkeypatch.context() as counted:
        reads = []
        original = grade._document

        def load(folder, path, **kwargs):
            reads.append(path)
            return original(folder, path, **kwargs)

        counted.setattr(grade, "_document", load)
        assert grade.pending_many("personamem-v3", (first, second), bank) == {first: False, second: False}
        assert reads == ["backend/1/test.json"]
        with pytest.raises(ValueError):
            grade.pending_many("personamem-v3", (first, "1/.."), bank)
    with pytest.raises(ValueError):
        grade.persona_targets(bank, second, old, dest)
    with pytest.raises(ValueError):
        grade.persona_targets(bank, second, dict(new, coverage={"task_type": task, "history_cut": 100}), dest)
    for unscored in ("personal_qa_hallucination", "new_suggestions_chatbot"):
        rows[1]["task_type"] = unscored
        put(bank, "backend/1/test.json", rows)
        assert grade.pending("personamem-v3", second, bank)
        assert grade.pending_many("personamem-v3", (first, second), bank) == {first: False, second: True}
        switched = dict(new, coverage={"task_type": unscored, "history_cut": 200})
        assert grade.persona_targets(bank, second, switched, dest) is None
    with pytest.raises(ValueError):
        grade.persona_targets(bank, "../one", new, dest)
    assert list(dest.iterdir()) == []


def test_persona_preflight_json_preserves_strict_read_and_legacy_encodings(tmp_path):
    from environments.benchmarks.harness_product import batch_memory as catalog

    path = "backend/1/test.json"
    text = '[{"query_id":"old","query_id":"new","ts":123,"instance_full":{"arm":"主动"}}]'
    for encoding in ("utf-8", "utf-8-sig", "utf-16", "utf-32"):
        data = text.encode(encoding)
        put(tmp_path, path, data)
        assert catalog._document(tmp_path, path, decode_json=catalog._decode_persona_questions) == json.loads(data)
    put(tmp_path, path, text[:-1].encode())
    with pytest.raises(ValueError):
        catalog._document(tmp_path, path, decode_json=catalog._decode_persona_questions)


def test_persona_preflight_reports_malformed_instance_as_value_error(tmp_path):
    case = "1/first"
    put(tmp_path, "backend/1/test.json", [
        {"query_id": "first", "ts": 10, "task_type": "chatbot_personalized_response", "instance_full": "malformed"},
    ])
    with pytest.raises(ValueError, match="invalid PersonaMem-v3 instance metadata"):
        grade.pending_many("personamem-v3", (case,), tmp_path)


def test_v2_grades_only_the_selected_full_text_history(tmp_path, monkeypatch):
    first = SAMPLES["longmemeval-v2"].task
    second = "01307e07"
    questions = [dict(id=case, answer=answer, image=False, eval_function="norm_phrase_set_match")
                 for case, answer in ((first, "synthetic answer"), (second, "a different answer"))]
    histories = {case: [f"{case}-{n}" for n in range(100)] for case in (first, second)}
    with ZipFile(tmp_path / "source.zip", "w") as bundle:
        bundle.writestr("upstream/evaluation/qa_eval_metrics.py", """def extract_boxed_answer(text): return text
def is_unknown(value): return False
def eval_from_spec(spec, prediction, answer): return prediction == answer
def score_to_bool(value): return value
""")
    monkeypatch.setattr(ext, "_LME_CODE", sha256((tmp_path / "source.zip").read_bytes()).hexdigest())
    monkeypatch.setattr(ext, "_LME_H", put(tmp_path, "hf/haystacks/lme_v2_small.json", histories))

    def publish_questions():
        data = "\n".join(map(json.dumps, questions)).encode()
        monkeypatch.setattr(ext, "_LME_Q", put(tmp_path, "hf/questions.jsonl", data))

    publish_questions()

    def proof(case):
        return saved("longmemeval-v2-small", case,
                     dict(scope="full text haystack", screenshots_included=False, expected_history=100,
                          history_count=100, history_ids=histories[case], source_sha256=ext._LME_T))

    assert grade.longmem_v2_score(tmp_path, first, proof(first)) is True
    assert grade.longmem_v2_score(tmp_path, second, proof(second)) is False
    assert grade.pending("longmemeval-v2", second, tmp_path) is False
    with monkeypatch.context() as counted:
        reads = []
        original = ext._metadata

        def metadata(folder):
            reads.append(folder)
            return original(folder)

        counted.setattr(ext, "_metadata", metadata)
        assert grade.pending_many("longmemeval-v2", (first, second), tmp_path) == {first: False, second: False}
        assert reads == [tmp_path]
    wrong = proof(second)
    wrong["coverage"]["history_ids"] = histories[first]
    with pytest.raises(ValueError):
        grade.longmem_v2_score(tmp_path, second, wrong)
    prefix = proof(second)
    prefix["coverage"]["scope"] = "verified prefix diagnostic"
    assert grade.longmem_v2_score(tmp_path, second, prefix) is None
    questions[1]["eval_function"] = "llm_external"
    publish_questions()
    assert grade.pending("longmemeval-v2", second, tmp_path)
    assert grade.longmem_v2_score(tmp_path, second, proof(second)) is None


@pytest.mark.parametrize("suite,other", [
    ("pare", "add_missing_group_contacts"),
    ("halo", "community_and_civic_life/community_and_civic_life_01/blockage_1"),
])
@pytest.mark.asyncio
async def test_native_runner_binds_worker_to_both_selected_ids(tmp_path, monkeypatch, suite, other):
    from dataclasses import replace
    from environments.benchmarks.harness_product import interactive_generate, sample_run

    spec = SAMPLES[suite]
    monkeypatch.setenv("DARA_EVAL_" + spec.runtime, str(tmp_path / "isolated-worker"))
    calls = []

    async def execute(args):
        calls.append(args.case)
        put(args.out, "audit.json", dict(dataset=args.dataset, case=args.case if len(calls) <= 2 else spec.task,
                                         model=sample_run.FORMAL_MODEL, product_worker=True, calls={"decision": [{}]}))
        return True

    monkeypatch.setattr(interactive_generate, "execute", execute)
    assert await sample_run._interactive(suite, tmp_path, tmp_path / "old", spec) == (1, True, "native/run.json")
    selected = replace(spec, task=other)
    assert await sample_run._interactive(suite, tmp_path, tmp_path / "new", selected) == (1, True, "native/run.json")
    with pytest.raises(ValueError, match="wrong simulator receipt"):
        await sample_run._interactive(suite, tmp_path, tmp_path / "wrong", selected)
    assert calls == [spec.task, other, other]
    assert grade.pending(suite, other) is (suite == "halo")
