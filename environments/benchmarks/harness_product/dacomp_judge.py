"""Private grading process. Use the upstream scripts unchanged with one explicit HTTP configuration."""
import base64
import csv
from hashlib import sha256
import json
import math
import os
from pathlib import Path
import re
import runpy
import sys
from threading import Lock


def message_digest(messages):
    return sha256(json.dumps(messages, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def visual_inputs(task, template):
    """Fingerprint the pinned English message builder. Never store private reference material."""
    if not task.need_gsb_vis or not task.answer_images:
        raise ValueError("missing candidate image")
    expected = [sha256(path.read_bytes()).hexdigest() for path in task.answer_images]
    prompts = {}
    for ref, messages in task.gsb_prompts(template, include_images=True):
        segments = messages[0]["content"]
        images = [part["image_url"]["url"] for part in segments if part["type"] == "image_url"]
        actual = [sha256(base64.b64decode(url.split(",", 1)[1], validate=True)).hexdigest() for url in images]
        references = [sha256(path.read_bytes()).hexdigest() for path in task.reference_images.get(ref, [])]
        if task.answer not in segments[0]["text"] or actual != expected + references:
            raise ValueError("visual input lost or substituted a report or image")
        prompts[ref] = message_digest(messages)
    if len(prompts) != 5:
        raise ValueError("missing visual comparison")
    return dict(candidate_sha256=expected, messages_sha256=prompts)


def connect(model, base, release, output, *, visual=None):
    import requests
    from core.config import VISION_CAPABLE_MODEL_CONFIGS, model_config

    key = os.environ.pop("DEEPSEEK_KEY").strip()
    if not key:
        raise ValueError("empty judge credential")
    target = base + "/chat/completions"
    upstream = model_config["gemini-2.5-flash"]["generate_kwargs"]
    if upstream != {"temperature": 0, "max_tokens": 16384}:
        raise ValueError("unexpected DAComp English generation settings")
    options = dict(upstream)
    if model == "deepseek-flash":
        # Reasoning shares the upstream output limit with the actual votes.
        options["reasoning_effort"] = "low"
    model_config[model] = dict(provider="http", model_name=model, api_key=key, base_url=target,
                               generate_kwargs=options)
    if visual:
        VISION_CAPABLE_MODEL_CONFIGS.add(model)
    lock = Lock()
    calls = []
    pending = list(visual["messages_sha256"].values()) if visual else []
    # The native pipeline uses separate executors for the rubric, text and visual
    # channels even at max_workers=1. Hold the account slot through settlement.
    def bounded(url, *, headers, json, timeout):
        images = [part["image_url"]["url"] for message in json["messages"]
                  if isinstance(message["content"], list) for part in message["content"]
                  if part["type"] == "image_url"]
        with lock:
            if calls and "usage" not in calls[-1]:
                raise SystemExit("previous judge request incomplete")
            if (url != target or json["model"] != model or len(calls) >= (11 if visual else 6)
                    or any(not image.startswith("data:image/") for image in images)
                    or (images and not visual) or json.get("temperature") != 0 or json.get("max_tokens") != 16384):
                raise SystemExit("unexpected judge route or request cap")
            calls.append({"index": len(calls) + 1, "images": len(images),
                          "temperature": json["temperature"], "max_tokens": json["max_tokens"]})
            item = calls[-1]
            if images:
                digest = message_digest(json["messages"])
                if digest not in pending:
                    raise SystemExit("unexpected visual input")
                pending.remove(digest)
                item["messages_sha256"] = digest
            try:
                with requests.Session() as client:
                    client.trust_env = False
                    response = client.post(url, headers=headers, json=json, timeout=timeout, allow_redirects=False)
                    answer = response.json()
                    usage = answer.get("usage")
                    if (response.status_code != 200 or answer.get("model") not in (model, release)
                            or answer["choices"][0]["finish_reason"] != "stop"
                            or not answer["choices"][0]["message"]["content"]
                            or not isinstance(usage, dict) or not usage.get("total_tokens")):
                        raise SystemExit("incomplete judge response")
                    item.update(model=answer["model"], usage=usage)
                    return response
            except Exception:
                raise SystemExit("judge transport failed") from None
            finally:
                (output / "requests.json").write_text(dumps(calls), encoding="utf8")

    from json import dumps

    requests.post = bounded
    return calls


def rubric_coverage(rubric, raw):
    """Count explicit first-level votes. Never infer missing points, repair votes or regrade."""
    groups, expected = set(), set()
    group = None
    for depth, heading in re.findall(r"^(#{2,3})[ \t]+(.+)$", rubric, re.MULTILINE):
        if depth == "##":
            match = re.match(r"(?:Requirement|Demand)\s+(\d+)(?=[\s:(：\[]|$)", heading, re.I)
            if not match or match[1] in groups:
                return None
            group = match[1]
            groups.add(group)
        else:
            match = re.match(r"(?:Criterion|Standard)\s+(\d+)\.(\d+)(?=[\s:(：\[]|$)", heading, re.I)
            if not match or match[1] != group or match.groups() in expected:
                return None
            expected.add(match.groups())
    if not expected or groups != {key[0] for key in expected}:
        return None

    def unique(pairs):
        obj = dict(pairs)
        if len(obj) != len(pairs):
            raise ValueError("ambiguous duplicate vote")
        return obj

    try:
        votes = json.loads(raw.strip().removeprefix("```json").removesuffix("```"), object_pairs_hook=unique)
    except ValueError:
        return None
    if not isinstance(votes, dict):
        return None
    seen, scores = set(), []
    for label, items in votes.items():
        if label == "total_score":
            continue
        parent = re.fullmatch(r"(?:Requirement|Demand)\s+(\d+)", label, re.I)
        if not parent or parent[1] not in groups or not isinstance(items, dict):
            return None
        for key, entry in items.items():
            if key == "total_score":
                continue
            item = re.fullmatch(r"(?:Criterion|Standard)\s+(\d+)\.(\d+)", key, re.I)
            if not item or item[1] != parent[1] or item.groups() not in expected or item.groups() in seen:
                return None
            seen.add(item.groups())
            value = entry.get("score") if isinstance(entry, dict) else None
            if type(value) in (int, float, str):
                try:
                    value = float(value)
                except (ValueError, OverflowError):
                    continue
                if math.isfinite(value):
                    scores.append(value)
    return dict(expected_items=len(expected), scored_items=len(scores), explicit_zeros=scores.count(0),
                unscored_items=len(expected) - len(scores), all_items_scored=len(expected) == len(scores))


def validate_votes(path, uid, has_images):
    from core.tasks import is_valid_gsb_response, is_valid_rubrics_response, extract_total_score
    from core.tasks_loader import GSB_REF_KEYS
    from core.pipeline import NO_IMAGE_VIS_RESULT_TEXT

    csv.field_size_limit(16 * 1024 * 1024)
    with path.open(encoding="utf-8-sig", newline="") as stream:
        row, = csv.DictReader(stream)
    if (row["instance_id"] != uid or row["evaluation_mode"] != "full"
            or not is_valid_rubrics_response(row["rubrics_result"])
            or extract_total_score(row["rubrics_result"]) is None):
        raise ValueError("missing rubric vote")
    for channel in ("gsb_text_results", "gsb_vis_results"):
        votes = json.loads(row[channel])
        if set(votes) != set(GSB_REF_KEYS) or not all(is_valid_gsb_response(s) for s in votes.values()):
            raise ValueError("missing GSB vote")
        if channel == "gsb_vis_results":
            if any((s == NO_IMAGE_VIS_RESULT_TEXT) == has_images for s in votes.values()):
                raise ValueError("unexpected no-image vote")


def main():
    phase, uid, lib, model, base, release = sys.argv[1:]
    if lib:
        sys.path.append(lib)
    sys.path.insert(0, str(Path.cwd()))
    from llm_judge import convert_agent_directory
    from core.pipeline import build_tasks
    from core.prompts import get_gsb_prompt
    from core.tasks_loader import load_task_metadata

    out = Path.cwd().parent
    folder, scores = out / "submission", out / "scores"
    source = convert_agent_directory(folder, out)
    task, = build_tasks(source, load_task_metadata(Path("src")), {}, True, True, True, "", "", "")
    if task.instance_id != uid or not task.trajectory or not task.answer or len(task.reference_reports) != 5:
        raise ValueError("incomplete upstream task")
    channels = dict(images=len(task.answer_images), needs_visual=task.need_gsb_vis,
                    references=len(task.reference_reports), judge_requests=0)
    if task.answer_images:
        channels["visual_inputs"] = visual_inputs(task, get_gsb_prompt("en", "visual"))
    if phase in ("probe", "visual-inputs"):
        if not task.need_gsb_vis or not task.answer_images:
            raise ValueError("upstream image probe failed")
    else:
        if phase == "grade":
            if bool(task.need_gsb_vis) != bool(task.answer_images):
                raise ValueError("DAComp visual channel mismatch")
            calls = connect(model, base, release, out, visual=channels.get("visual_inputs"))
            sys.argv = ["llm_judge.py", "--rubrics-model", model, "--gsb-model-text", model,
                        "--gsb-model-vis", model, "--inputs", str(folder), "--output-dir", str(scores),
                        "--language", "en", "--max-workers", "1"]
            runpy.run_path("llm_judge.py", run_name="__main__")
            visual_requests = 5 if task.need_gsb_vis else 0
            if len(calls) != 6 + visual_requests or sum(bool(call["images"]) for call in calls) != visual_requests:
                raise ValueError("incomplete judge requests")
            channels.update(judge_requests=len(calls))
        score, = scores.glob("submission__*.csv")
        validate_votes(score, uid, bool(task.answer_images))
        sys.argv = ["get_score.py", "--scores-dir", str(scores)]
        runpy.run_path("get_score.py", run_name="__main__")
        # Diagnostics run only after native aggregation, in the grading process.
        with score.open(encoding="utf-8-sig", newline="") as stream:
            row, = csv.DictReader(stream)
        channels["rubric_coverage"] = rubric_coverage(task.rubrics, row["rubrics_result"])
    (out / "channels.json").write_text(json.dumps(channels), encoding="utf8")


if __name__ == "__main__":
    main()
