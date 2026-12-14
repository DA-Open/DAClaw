"""Optional local DAComp-DA regrade of the workbench's sealed, text-only submission.

Separate from solve and the credential-free default grader. Use the pinned
English rubric and five text comparisons, with Sol substituted for Gemini.
This produces diagnostic metrics only and never updates a workbench verdict.
"""
import argparse
import ast
from hashlib import sha256
import json
from pathlib import Path
import re

from harness.research_benchmarks import SAMPLES
from harness.research_evaluation_formal import _sample_artifact, _trial_digest

from .personal_m1_inputs import verified
from .product import formal_config

SUITE = "dacomp-da"
CASE = SAMPLES[SUITE].task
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


def submission(trial):
    info = json.loads((trial / "sample.json").read_bytes())
    path = _sample_artifact(SUITE)
    raw = (trial / "sample" / path).read_bytes()
    if (info["suite"] != SUITE or info["task"] != CASE or info["verified"] is not True
            or info["evidence"] != path or sha256(raw).hexdigest() != info["submission_sha256"]):
        raise ValueError("unbound report")
    text = raw.decode("utf-8").strip()
    if not text or "![" in text or "<img" in text.lower():
        raise ValueError("only text-only reports are supported")
    return text, info["submission_sha256"]


def requests(bank, answer):
    base = bank / "evaluation_suite"
    src = base / "src" / CASE
    paths = [base / "core/prompts.py", bank / "dacomp-da.jsonl", src / "rubric.txt", src / "metadata.json"]
    paths += [src / f"gsb_ref_{i}/{CASE}_gsb_ref_{i}.md" for i in range(5)]
    code, questions, rubric, meta, *refs = [
        verified(path, digest).read_text(encoding="utf8") for path, digest in zip(paths, PINS, strict=True)]
    templates = {node.targets[0].id: ast.literal_eval(node.value) for node in ast.parse(code).body
                 if isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name)
                 and node.targets[0].id in ("RUBRIC_PROMPT_EN", "GSB_PROMPT_TEXT_EN")}
    query, = [q["instruction"] for q in map(json.loads, questions.splitlines()) if q["instance_id"] == CASE]
    # Same answer fallback as EvaluationTask.rubrics_prompt when there is no exported trajectory.
    history = json.dumps([{"role": "assistant", "content": answer}], ensure_ascii=False)
    prompts = [templates["RUBRIC_PROMPT_EN"].format(user_query=query, assistant_response=history, rubric=rubric)]
    prompts += [templates["GSB_PROMPT_TEXT_EN"].format(content1=answer, content2=ref) for ref in refs]
    caps = dict(re.findall(r"^### (Criterion [0-9.]+) \[Up to (\d+) points?\]", rubric, re.M))
    limits = {key: int(value) for key, value in caps.items()}
    if sum(limits.values()) != json.loads(meta)["Total"]:
        raise ValueError("incomplete rubric")
    return prompts, limits


def checked_score(value, minimum, maximum):
    if type(value) is not int or not minimum <= value <= maximum:
        raise ValueError("invalid score")
    return value


def rubric_score(result, limits):
    total = 0
    for group in {name.split()[1].split(".")[0] for name in limits}:
        section = result[f"Requirement {group}"]
        expected = {name for name in limits if name.startswith(f"Criterion {group}.")}
        if set(section) != expected | {"total_score"}:
            raise ValueError("unexpected criteria")
        points = sum(checked_score(section[name]["score"], 0, limits[name]) for name in expected)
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

    binding = _trial_digest(trial)
    answer, digest = submission(trial)
    prompts, limits = requests(bank, answer)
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
            record = json.loads(raw.removeprefix("```json").removesuffix("```").strip())
            results.append(record)
            (out / f"review-{i}.json").write_text(json.dumps(dict(
                review=record, prompt_sha256=sha256(prompt.encode()).hexdigest(),
                trial_sha256=binding, submission_sha256=digest,
                usage=result.usage.model_dump() if result.usage else None), ensure_ascii=False), encoding="utf8")
            if i == 0:
                rubric_score(record, limits)
    if _trial_digest(trial) != binding or submission(trial)[1] != digest:
        raise ValueError("report changed during grading")
    report = dict(suite=SUITE, case=CASE, trial_sha256=binding, submission_sha256=digest,
                  model=config.model, effort=config.reasoning_effort, official=False, judge_calls=len(results),
                  rubric_points=rubric_score(results[0], limits), maximum=sum(limits.values()),
                  text_comparison=compare_scores(results[1:]), visual_evaluation="no_images")
    (out / "diagnostic.json").write_text(json.dumps(report, indent=2), encoding="utf8")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for arg in ("bank", "trial", "out"):
        parser.add_argument("--" + arg, type=Path, required=True)
    parser.add_argument("--formal-gpt", required=True, action="store_true", help="allow six independent judge calls")
    args = parser.parse_args()
    grade(args.bank, args.trial, args.out)
