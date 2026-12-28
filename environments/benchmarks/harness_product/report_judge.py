"""Optional local DAComp-DA regrade of the workbench's sealed, text-only submission.

Separate from solve and the credential-free default grader. Use the pinned
English rubric and five text comparisons, with Sol substituted for Gemini.
This produces diagnostic metrics only and never updates a workbench verdict.
"""
import argparse
import ast
from dataclasses import dataclass, field
from hashlib import sha256
import json
from pathlib import Path
import re

from harness.research_benchmarks import SAMPLES
from harness.research_evaluation_formal import (
    _ARTIFACT_LIMIT, _JSON_LIMIT, _document, _read, _sample_artifact, _sample_receipt, _trial_digest,
)

from .analysis_archive import read_archive
from .batch_data import _archive
from .data_suites import prepare, questions
from .personal_m1_inputs import verified
from .product import formal_config

SUITE = "dacomp-da"
CASE = SAMPLES[SUITE].task
REVISION = "027ccaf20f0d3743d9291fd575d9bc785a5fe3db"
PINS = (
    "8519b7a2bcf4ca789e94174ded31eebcc15844add37f993e5f9cd52a25822423",
    "b72f83972a8b2e08ed5da0d9fa33826002dcf6dd11e5e47b8f739b823d31043f",
    "171aee81abc1e9a7a6f5c0fd321dbc04bb58fdca165834904a1170b89508963e",
    "b481f5a6d76ae66a96d1d10015bd5060d70f95dfbc29e7093347bd0ff4f09487",
    "e5e44aa0703db37f94a94e55ce3d4501bb47b7e70c62996a166436a0a6294180",
    "242509de6ddfae75d129ce9571b4d74768c1383146eb29d22d8d9ab390edd8ab",
    "65f6a9377c7f0f846f12482e535731286ec413071f407d00e78512d16501c8b4",
    "885152630bfa086425eb54dadc27783c0d85f1ae8d184f5aad4914122662cfb9",
    "6631f4ba0e8221001ecf91d1fa39bc93dbe2f9498b8951afb661aad5275967ce",
)


def submission(trial, case=CASE):
    info = _document(_read(trial / "sample.json", _JSON_LIMIT))
    path = _sample_artifact(SUITE)
    raw = _read(trial / "sample" / path, _ARTIFACT_LIMIT)
    if (info["suite"] != SUITE or info["task"] != case or info["verified"] is not True
            or info["evidence"] != path or sha256(raw).hexdigest() != info["submission_sha256"]):
        raise ValueError("unbound report")
    text = raw.decode("utf-8").strip()
    if not text or "![" in text or "<img" in text.lower():
        raise ValueError("only text-only reports are supported")
    return text, info["submission_sha256"]


def _bound_report(bank, trial):
    info = _document(_read(trial / "sample.json", _JSON_LIMIT))
    case = info.get("task")
    if not isinstance(case, str) or not re.fullmatch(r"dacomp-[0-9]{3}", case):
        raise ValueError("invalid DAComp task")
    answer, digest = submission(trial, case)
    if (case == CASE and "run_sha256" not in info
            and not any((trial / name).exists() for name in ("run.json", "sample/run.json"))):
        return case, answer, digest  # Original fixed sample predates selected-task receipts.
    if bank.name != SUITE:
        raise ValueError("expected DAComp-DA bank")
    result = {k: info[k] for k in ("suite", "task", "model", "reasoning_effort")}
    _sample_receipt(trial, SUITE, result, case)
    run = _document(_read(trial / "sample/run.json", _ARTIFACT_LIMIT))
    task = prepare(bank.parent, SUITE, questions(bank.parent, SUITE)[case])
    fingerprint, sources = task.fingerprint()
    if (run.get("suite") != SUITE or run.get("case") != case or run.get("status") != "delivered"
            or run.get("input_sha256") != fingerprint or run.get("sources") != sources
            or run.get("report", {}).get("sha256") != digest):
        raise ValueError("unbound product report or task inputs")
    if info.get("analysis_evidence") or run.get("receipt", {}).get("analysis_evidence"):
        read_archive(trial / "sample/product", run, sample_receipt=info, case=task)
    return case, answer, digest


def _materials(bank, case):
    if not re.fullmatch(r"dacomp-[0-9]{3}", case):
        raise ValueError("invalid DAComp task")
    # Keep all references outside the solver snapshot. Read only from the same
    # verified archive handle, without importing or extracting upstream code.
    if case != CASE or (bank / "pinned.zip").exists():
        base = f"DAComp-{REVISION}/dacomp-da/"
        src = f"evaluation_suite/src/{case}/"
        names = ["evaluation_suite/core/prompts.py", "tasks/dacomp-da.jsonl", src + "rubric.txt", src + "metadata.json"]
        names += [f"{src}gsb_ref_{i}/{case}_gsb_ref_{i}.md" for i in range(5)]
        with _archive(bank, SUITE, "pinned.zip") as archive:
            files = [archive.read(base + name) for name in names]
        if files[1] != _read(bank / "dacomp-da.jsonl", _ARTIFACT_LIMIT):
            raise ValueError("question set differs from pinned revision")
        return [raw.decode("utf8") for raw in files]
    base = bank / "evaluation_suite"
    src = base / "src" / CASE
    paths = [base / "core/prompts.py", bank / "dacomp-da.jsonl", src / "rubric.txt", src / "metadata.json"]
    paths += [src / f"gsb_ref_{i}/{CASE}_gsb_ref_{i}.md" for i in range(5)]
    return [verified(path, digest).read_text(encoding="utf8") for path, digest in zip(paths, PINS, strict=True)]


@dataclass
class _PathLimit:
    maximum: int | None
    items: dict[str, int | None] = field(default_factory=dict)


def rubric_limits(rubric, maximum, *, paths=None):
    # The English release uses "Criterion" and "Standard", with limits on
    # either the criterion heading or its alternative paths. Never infer a
    # missing cap by subtracting unrelated criteria from the published total.
    limits = {}
    heading = re.compile(r"^(?:#{2,5}|-|\d+\.\d+)\s+(?:(?:Criterion|Standard)\s+)?(\d+\.\d+)(?!\w|\.\w)", re.I)
    path = re.compile(r"^(?:#{2,6}|-|\d+\.\d+\.\d+)\s+(?:Path(?:way)?\s+)?(\d+\.\d+)\.([a-z])\b(?!\.\d)", re.I)
    item = re.compile(r"^(?:[-#*\d.]+\s*)?\*?(?:(?:sub[- ]?)?(?:criterion|standard)\s*)?"
                      r"(\d+\.\d+)\.([a-z])\.([1-9]\d*)\b", re.I)
    item_points = re.compile(r"(?<![\d.])(\d{1,2})\s*(?:points?|pts?)\b", re.I)
    points = re.compile(r"(?:[\[(]\s*|\b(?:up to|max(?:imum)?\.?|worth)\s+)(\d{1,2})\s*(?:points?|pts?)\b", re.I)
    unmatched_zero = re.compile(
        r"\bif (?:this standard path|path (\d+\.\d+)\.[a-z]) (?:does not match|is not matched),\s*"
        r"(?:do not (?:create|generate) a new path[.;]\s*)?"
        r"(?:(?:criterion|standard) (\d+\.\d+) (?:receives|gets)|(?:directly )?score) (?:0|no|zero) points?\b", re.I)
    no_credit = set()
    alternatives = {}
    current = None
    for raw in rubric.splitlines():
        line = raw.replace("**", "").strip()
        if match := item.match(line):
            key = "Criterion " + match[1]
            # Some criteria declare subcriteria directly without a Path heading.
            option = alternatives.setdefault(key, {}).setdefault(match[2].upper(), _PathLimit(None))
            if key != current or match[3] in option.items:
                raise ValueError("unbound or duplicate rubric subcriterion")
            # Some paths give only a joint maximum. Do not invent equal weights.
            label = re.split(r"[\]）】):：]", line[match.end():], maxsplit=1)[0]
            limit = item_points.search(label)
            option.items[match[3]] = int(limit[1]) if limit else None
            continue
        if match := heading.match(line):
            key = "Criterion " + match[1]
            if key in limits:
                raise ValueError("duplicate criterion")
            caps = set(points.findall(line))
            if len(caps) > 1:
                raise ValueError("ambiguous criterion limit")
            limits[key] = int(caps.pop()) if caps else 0
            current = key
        elif match := path.match(line):
            if current != "Criterion " + match[1]:
                raise ValueError("unbound rubric path")
            options = alternatives.setdefault(current, {})
            label = match[2].upper()
            if label in options:
                raise ValueError("duplicate rubric path")
            limit = points.search(line)
            options[label] = _PathLimit(int(limit[1]) if limit else None)
        else:
            continue
        if rule := unmatched_zero.search(line):
            if any(ref and ref != match[1] for ref in rule.groups()):
                raise ValueError("unbound unmatched-path rule")
            no_credit.add(current)
    for key, options in alternatives.items():
        caps = [option.maximum for option in options.values()]
        if not limits[key] and all(caps):
            limits[key] = max(caps)
        if any(cap and cap > limits[key] for cap in caps):
            raise ValueError("inconsistent path limit")
    if not limits or not all(limits.values()) or type(maximum) is not int or sum(limits.values()) != maximum:
        raise ValueError("incomplete or inconsistent DAComp rubric")
    if paths is not None:
        paths.update(alternatives)
        # Fallback limits must not participate in the maximum of declared paths.
        for key in no_credit:
            paths.setdefault(key, {})["NOTFOUND"] = _PathLimit(0)
    return limits


def requests(bank, answer, case=CASE, *, paths=None, trajectory=None):
    code, tasks, rubric, meta, *refs = _materials(bank, case)
    templates = {node.targets[0].id: ast.literal_eval(node.value) for node in ast.parse(code).body
                 if isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name)
                 and node.targets[0].id in ("RUBRIC_PROMPT_EN", "GSB_PROMPT_TEXT_EN")}
    query, = [q["instruction"] for q in map(json.loads, tasks.splitlines()) if q["instance_id"] == case]
    # Same answer fallback as EvaluationTask.rubrics_prompt when there is no exported trajectory.
    history = json.dumps([{"role": "assistant", "content": trajectory or answer}], ensure_ascii=False)
    prompts = [templates["RUBRIC_PROMPT_EN"].format(user_query=query, assistant_response=history, rubric=rubric)]
    prompts += [templates["GSB_PROMPT_TEXT_EN"].format(content1=answer, content2=ref) for ref in refs]
    return prompts, rubric_limits(rubric, json.loads(meta)["Total"], paths=paths)


def checked_score(value, minimum, maximum):
    if type(value) is not int or not minimum <= value <= maximum:
        raise ValueError("invalid score")
    return value


def rubric_score(result, limits, *, paths=None):
    total = 0
    groups = {name.split()[1].split(".")[0] for name in limits}
    if not groups or set(result) != {f"Requirement {g}" for g in groups} | {"total_score"}:
        raise ValueError("unexpected rubric requirements")
    for group in groups:
        section = result[f"Requirement {group}"]
        expected = {name for name in limits if name.startswith(f"Criterion {group}.")}
        if set(section) != expected | {"total_score"}:
            raise ValueError("unexpected criteria")
        points = 0
        for name in expected:
            entry = section[name]
            score = checked_score(entry["score"], 0, limits[name])
            options = (paths or {}).get(name, {})
            declared = options.keys() - {"NOTFOUND"}
            if declared and score and "best_path_analysis" not in entry:
                raise ValueError("missing rubric path breakdown")
            if "best_path_analysis" in entry:
                parts = entry["best_path_analysis"]
                if not isinstance(parts, dict) or not parts:
                    raise ValueError("invalid rubric path")
                tags, scores = set(), {}
                for part, detail in parts.items():
                    match = re.fullmatch(re.escape(name) + r"\.([A-Za-z]|notfound)\.([1-9]\d*)", part)
                    if not match:
                        raise ValueError("unbound rubric path")
                    tags.add(match[1].upper())
                    if match[2] in scores:
                        raise ValueError("duplicate rubric subcriterion")
                    scores[match[2]] = detail["score"]
                if len(tags) != 1:
                    raise ValueError("mutually exclusive rubric paths")
                tag = tags.pop()
                item_caps = {}
                # Independent reasoning is allowed unless the criterion explicitly rules it out.
                if tag in options:
                    option = options[tag]
                    checked_score(score, 0, option.maximum if option.maximum is not None else limits[name])
                    item_caps = option.items
                    if item_caps and scores.keys() - item_caps.keys():
                        raise ValueError("unknown rubric subcriterion")
                elif declared and tag != "NOTFOUND":
                    raise ValueError("unknown rubric path")
                subtotal = sum(checked_score(value, 0, item_caps[i] if item_caps.get(i) is not None else limits[name])
                               for i, value in scores.items())
                checked_score(score, subtotal, subtotal)
            points += score
        total += checked_score(section["total_score"], points, points)
    return checked_score(result["total_score"], total, total)


def compare_scores(comparisons):
    if len(comparisons) != 5:
        raise ValueError("all five reference reports required")
    scores = {}
    for name in ("Readability", "Analytical Depth"):
        raw = [checked_score(record[name]["score"], -10, 10) for record in comparisons]
        # Upstream core/rubric_scoring.py trans_gsb_score, including the neutral interval.
        scores[name] = dict(raw=raw, normalized=max(0, sum((v > 3) - (v < -3) for v in raw) / len(raw)))
    return scores


def grade(bank, trial, out):
    from openai import OpenAI

    bank, trial = bank.absolute(), trial.absolute()
    binding = _trial_digest(trial)
    case, answer, digest = _bound_report(bank, trial)
    paths = {}
    prompts, limits = requests(bank, answer, case, paths=paths)
    config = formal_config()
    out.mkdir(parents=True, exist_ok=False)
    results = []
    with OpenAI(api_key=config.api_key(), base_url=config.base_url, max_retries=0, timeout=95) as client:
        for i, prompt in enumerate(prompts):
            result = client.responses.create(model=config.model, reasoning={"effort": config.reasoning_effort},
                                             input=prompt, max_output_tokens=5000, store=False)
            if result.status != "completed":
                raise ValueError("incomplete judge result")
            raw = result.output_text.strip()
            record = _document(raw.removeprefix("```json").removesuffix("```").strip().encode())
            results.append(record)
            (out / f"review-{i}.json").write_text(json.dumps(dict(
                review=record, prompt_sha256=sha256(prompt.encode()).hexdigest(),
                trial_sha256=binding, submission_sha256=digest,
                usage=result.usage.model_dump() if result.usage else None), ensure_ascii=False), encoding="utf8")
            if i == 0:
                rubric_score(record, limits, paths=paths)
    if _trial_digest(trial) != binding or _bound_report(bank, trial) != (case, answer, digest):
        raise ValueError("report changed during grading")
    report = dict(suite=SUITE, case=case, trial_sha256=binding, submission_sha256=digest,
                  upstream_revision=REVISION,
                  model=config.model, effort=config.reasoning_effort, official=False, judge_calls=len(results),
                  rubric_points=rubric_score(results[0], limits, paths=paths), maximum=sum(limits.values()),
                  text_comparison=compare_scores(results[1:]), visual_evaluation="no_images")
    (out / "diagnostic.json").write_text(json.dumps(report, indent=2), encoding="utf8")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for arg in ("bank", "trial", "out"):
        parser.add_argument("--" + arg, type=Path, required=True)
    parser.add_argument("--formal-gpt", required=True, action="store_true", help="allow six independent judge calls")
    args = parser.parse_args()
    grade(args.bank, args.trial, args.out)
