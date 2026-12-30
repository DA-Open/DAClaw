import json
from hashlib import sha256

import pytest

from environments.benchmarks.harness_product import report_judge as judge


def test_report_must_match_verified_trial(tmp_path):
    report = tmp_path / "sample" / "product" / "report.md"
    report.parent.mkdir(parents=True)
    report.write_bytes(b"evaluated report")
    sample = dict(suite=judge.SUITE, task=judge.CASE, verified=True, evidence="product/report.md",
                  submission_sha256=sha256(report.read_bytes()).hexdigest())
    (tmp_path / "sample.json").write_text(json.dumps(sample))
    assert judge.submission(tmp_path) == ("evaluated report", sample["submission_sha256"])
    report.write_bytes(b"changed report")
    with pytest.raises(ValueError, match="unbound"):
        judge.submission(tmp_path)


def test_rubric_reconciles_section_totals_and_caps():
    limits = {"Criterion 1.1": 4, "Criterion 1.2": 2}
    section = {"Criterion 1.1": {"score": 3}, "Criterion 1.2": {"score": 1}, "total_score": 4}
    result = {"Requirement 1": section, "total_score": 4}
    assert judge.rubric_score(result, limits) == 4
    for scores in [(1, 3), (4, 1), (3, True)]:
        section["Criterion 1.1"]["score"], section["Criterion 1.2"]["score"] = scores
        with pytest.raises(ValueError):
            judge.rubric_score(result, limits)


def test_comparison_requires_every_reference_and_bounded_scores():
    comparisons = [{"Readability": {"score": score}, "Analytical Depth": {"score": -9}}
                   for score in [-4, -3, 3, 4, 8]]
    scores = judge.compare_scores(comparisons)
    assert scores["Readability"]["normalized"] == 0.2
    assert scores["Analytical Depth"]["normalized"] == 0
    with pytest.raises(ValueError):
        judge.compare_scores(comparisons[1:])
    comparisons[0]["Readability"]["score"] = 11
    with pytest.raises(ValueError):
        judge.compare_scores(comparisons)


def test_rubric_accepts_alternative_paths_and_rejects_inconsistent_totals():
    rubric = """## Requirement 1
### Standard 1.1: coverage
#### Path 1.1.A [2 Points | exact]
#### Path 1.1.B [1 pt | partial]
### Criterion 1.2 (Max 3 pts)
#### Path 1.2.A [1 pt]
"""
    assert judge.rubric_limits(rubric, 5) == {"Criterion 1.1": 2, "Criterion 1.2": 3}
    for malformed in (rubric + "### Standard 1.1 [3 pts]", rubric + "### Criterion 1.3: unknown",
                      rubric.replace("1.1.A", "1.2.A"), rubric.replace("3 pts", "4 pts")):
        with pytest.raises(ValueError):
            judge.rubric_limits(malformed, 5)


def test_no_score_for_inconsistent_path_or_unexpected_group():
    part = {"score": 1}
    entry = {"score": 1, "best_path_analysis": {"Criterion 1.1.A.1": part}}
    result = {"Requirement 1": {"Criterion 1.1": entry, "total_score": 1}, "total_score": 1}
    caps = {"Criterion 1.1": 2}
    assert judge.rubric_score(result, caps) == 1
    with pytest.raises(ValueError):
        judge.rubric_score({**result, "Requirement 2": {}}, caps)
    part["score"] = 2
    with pytest.raises(ValueError):
        judge.rubric_score(result, caps)


@pytest.mark.parametrize(("part", "points", "valid"), [
    ("A.1", 1, True), ("A.3", 2, True), ("A.1", 4, False), ("A.999", 4, False),
    ("B.1", 2, False), ("notfound.1", 3, True),
])
def test_subcriterion_must_belong_to_the_selected_path_and_fit_its_cap(part, points, valid):
    rubric = """### Criterion 1.1 [Up to 4 points]
#### Path 1.1.A [4 points]
- Sub-criterion 1.1.A.1 [1 point | Completeness]
- Sub-standard 1.1.A.2 [Precision | 1 point]
- 1.1.A.3（2 points｜Accuracy）
#### Path 1.1.B [2 points]
- Criterion 1.1.B.1 [1 point]
- Criterion 1.1.B.2 [1 point]"""
    paths = {}
    caps = judge.rubric_limits(rubric, 4, paths=paths)
    entry = {"score": points, "best_path_analysis": {f"Criterion 1.1.{part}": {"score": points}}}
    result = {"Requirement 1": {"Criterion 1.1": entry, "total_score": points}, "total_score": points}
    if valid:
        assert judge.rubric_score(result, caps, paths=paths) == points
    else:
        with pytest.raises(ValueError):
            judge.rubric_score(result, caps, paths=paths)


@pytest.mark.parametrize("rule", [
    "\n#### Path 1.1.A [3 points] (If Path 1.1.A is not matched, Standard 1.1 receives no points)",
    "\n#### Path 1.1.A [3 points] (If Path 1.1.A is not matched, do not create a new path. "
    "Criterion 1.1 gets 0 points directly.)",
    " (If this standard path does not match, do not generate a new path; directly score 0 points)",
])
def test_explicit_unmatched_zero_only_applies_to_that_criterion(rule):
    paths = {}
    limits = judge.rubric_limits(f"""### Standard 1.1 [3 points]{rule}
### Criterion 1.2 [2 points]
#### Path 1.2.A [2 points]""", 5, paths=paths)

    def score(tag, points):
        first = {"score": points}
        if tag:
            first["best_path_analysis"] = {f"Criterion 1.1.{tag}.1": {"score": points}}
        second = {"score": 2, "best_path_analysis": {"Criterion 1.2.notfound.1": {"score": 2}}}
        group = {"Criterion 1.1": first, "Criterion 1.2": second, "total_score": points + 2}
        return judge.rubric_score({"Requirement 1": group, "total_score": points + 2}, limits, paths=paths)

    assert score("notfound", 0) == 2
    assert score("A" if "Path 1.1.A" in rule else None, 3) == 5
    with pytest.raises(ValueError, match="invalid score"):
        score("notfound", 3)


def test_direct_subcriteria_and_zero_point_paths():
    paths = {}
    caps = judge.rubric_limits("""### Criterion 1.1 [2 points]
- Sub-standard 1.1.A.1 [1 point]
- Sub-standard 1.1.A.2 [1 point]
#### Pathway 1.1.B [0 points]""", 2, paths=paths)
    for tag in ("A", "B"):
        entry = {"score": 2, "best_path_analysis": {f"Criterion 1.1.{tag}.1": {"score": 2}}}
        with pytest.raises(ValueError):
            judge.rubric_score({"Requirement 1": {"Criterion 1.1": entry, "total_score": 2},
                                "total_score": 2}, caps, paths=paths)


def test_only_one_declared_path_can_contribute_to_a_score():
    options = {}
    rubric = """### Criterion 1.1: 2 points of view (up to 4 points)
#### Path 1.1.A [4 points]
#### Path 1.1.B [1 point]"""
    limits = judge.rubric_limits(rubric, 4, paths=options)
    entry = {"score": 2}
    result = {"Requirement 1": {"Criterion 1.1": entry, "total_score": 2}, "total_score": 2}
    with pytest.raises(ValueError, match="missing"):
        judge.rubric_score(result, limits, paths=options)
    for first, second in [("A", "B"), ("B", "B"), ("Z", "Z")]:
        entry["best_path_analysis"] = {f"Criterion 1.1.{first}.1": {"score": 1},
                                       f"Criterion 1.1.{second}.2": {"score": 1}}
        with pytest.raises(ValueError):
            judge.rubric_score(result, limits, paths=options)
    entry["best_path_analysis"] = {"Criterion 1.1.A.1": {"score": 2}}
    assert judge.rubric_score(result, limits, paths=options) == 2


def test_selected_report_requires_same_task_inputs_run_and_reference_bank(tmp_path, monkeypatch):
    from contextlib import closing
    import sqlite3
    from zipfile import ZipFile

    from environments.benchmarks.harness_product import batch_data

    case = "dacomp-031"
    bank = tmp_path / judge.SUITE
    trial = tmp_path / "trial"
    (bank / case).mkdir(parents=True)
    (trial / "sample/product").mkdir(parents=True)
    instructions = json.dumps({"instance_id": case, "instruction": "Find the quarterly value."}).encode()
    (bank / "dacomp-da.jsonl").write_bytes(instructions)
    database = bank / case / (case + ".sqlite")
    with closing(sqlite3.connect(database)) as connection:
        connection.executescript("CREATE TABLE totals (amount INT); INSERT INTO totals VALUES (12);")
    task = judge.prepare(tmp_path, judge.SUITE, judge.questions(tmp_path, judge.SUITE)[case])
    identity, sources = task.fingerprint()
    answer = b"Independent text report."
    digest = sha256(answer).hexdigest()
    (trial / "sample/product/report.md").write_bytes(answer)
    product = dict(suite=judge.SUITE, case=case, status="delivered", input_sha256=identity,
                   sources=sources, report={"sha256": digest})
    (trial / "sample/run.json").write_text(json.dumps(product))
    fields = dict(suite=judge.SUITE, task=case, model="solver", reasoning_effort="low")
    run = json.dumps(dict(fields, max_calls=12)).encode()
    (trial / "run.json").write_bytes(run)
    sample = dict(fields, denominator=1, verified=True, model_calls=1, elapsed_seconds=1.5,
                  evidence="product/report.md", submission_sha256=digest, run_sha256=sha256(run).hexdigest())
    (trial / "sample.json").write_text(json.dumps(sample))
    assert judge._bound_report(bank, trial) == (case, answer.decode(), digest)

    prefix = f"DAComp-{judge.REVISION}/dacomp-da/"
    src = prefix + f"evaluation_suite/src/{case}/"
    archive = bank / "pinned.zip"
    with ZipFile(archive, "w") as z:
        z.writestr(prefix + "tasks/dacomp-da.jsonl", instructions)
        z.writestr(prefix + "evaluation_suite/core/prompts.py",
                   "RUBRIC_PROMPT_EN = '{user_query} {assistant_response} {rubric}'\n"
                   "GSB_PROMPT_TEXT_EN = '{content1} {content2}'")
        z.writestr(src + "rubric.txt", "### Criterion 1.1 [Up to 3 points]")
        z.writestr(src + "metadata.json", '{"Total": 3}')
        for i in range(5):
            z.writestr(src + f"gsb_ref_{i}/{case}_gsb_ref_{i}.md", f"reference {i}")
    with pytest.raises(ValueError, match="snapshot"):
        judge.requests(bank, answer.decode(), case)
    monkeypatch.setitem(batch_data._PINS[judge.SUITE], "pinned.zip", sha256(archive.read_bytes()).hexdigest())
    prompts, caps = judge.requests(bank, answer.decode(), case)
    assert caps == {"Criterion 1.1": 3} and len(prompts) == 6
    assert "quarterly" in prompts[0] and prompts[-1].endswith("reference 4")
    (bank / "dacomp-da.jsonl").write_bytes(instructions + b" ")
    with pytest.raises(ValueError, match="question set"):
        judge.requests(bank, answer.decode(), case)
    with closing(sqlite3.connect(database)) as connection:
        connection.executescript("UPDATE totals SET amount = 91;")
    with pytest.raises(ValueError, match="unbound product"):
        judge._bound_report(bank, trial)
    (trial / "run.json").write_bytes(run + b" ")
    with pytest.raises(ValueError, match="different run"):
        judge._bound_report(bank, trial)
    with pytest.raises(ValueError):
        judge.requests(bank, answer.decode(), "../unrelated")
