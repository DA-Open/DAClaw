"""LongMemEval S cleaned. Isolate the official QA scripts from Dara and the history store."""
import argparse
import asyncio
from contextlib import redirect_stdout
from dataclasses import replace
from hashlib import sha256
import io
import json
import os
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest.mock import patch

from . import paper_deepseek, personal_m1
from .longmem_judge import JUDGE_HASH, read_predictions
from .personal_m1_inputs import LONG_FILE, LONG_HASH, json_array, long_case, verified
from .product import write_json

METRICS_SHA = "e9283933a0cefb7a0ded7365e436ae3d1be5aac41853325e6155d83bf07607f0"
OLD = "gpt-4o-2024-08-06"


def sample(path):
    # Select by source order and category only. Drop private QA fields before replay.
    seen = set()
    for row in json_array(verified(path / LONG_FILE, LONG_HASH)):
        key = "abstention" if "_abs" in row["question_id"] else row["question_type"]
        if key in seen or key not in ("multi-session", "temporal-reasoning", "abstention"):
            continue
        seen.add(key)
        case = long_case(row)
        question, = case.questions
        yield replace(case, questions=(replace(question, gold=None),))
        if len(seen) == 3:
            return
    raise ValueError("missing sample category")


def run_pinned(script, expected, args):
    body = verified(script, expected).read_bytes()
    if body.count(OLD.encode()) != 1:
        raise ValueError("unrecognized official model binding")
    # Substitute the model ID only. Never mislabel the new judge as the default.
    body = body.replace(OLD.encode(), paper_deepseek.MODEL.encode())
    captured = io.StringIO()
    with patch.object(sys, "argv", [str(script), *map(str, args)]), redirect_stdout(captured):
        exec(compile(body, str(script), "exec"), {"__name__": "__main__", "__file__": str(script)})
    return captured.getvalue()


def score(data, metrics, hypotheses, out, *, dry=False):
    import openai
    ids = [case.id for case in sample(data)]
    predictions = read_predictions(hypotheses.read_bytes(), set(ids), 3)
    requests = []
    with openai.OpenAI(api_key="offline" if dry else os.environ[paper_deepseek.KEY],
                       base_url=paper_deepseek.BASE, timeout=90, max_retries=0) as sdk:
        def create(**kwargs):
            if (len(requests) >= len(predictions) or kwargs["model"] != paper_deepseek.MODEL
                    or kwargs["max_tokens"] != 10 or kwargs["temperature"] != 0):
                raise ValueError("unexpected grading request")
            requests.append(sha256(json.dumps(kwargs["messages"]).encode()).hexdigest())
            if dry:
                return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="no"))])
            try:
                result = sdk.chat.completions.create(**kwargs, extra_body={"thinking": {"type": "disabled"}})
            except openai.APIError as exc:
                raise RuntimeError("judge transport failed") from exc
            if (result.model != paper_deepseek.MODEL or result.choices[0].finish_reason != "stop"
                    or not result.choices[0].message.content):
                raise ValueError("incomplete or unexpected judge response")
            return result

        # The upstream CLI selects its provider by a short argument. Replace the transport
        # with a bounded client. Preserve its prompt, abstention handling and decision rule.
        client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
        with patch.object(openai, "OpenAI", lambda **kwargs: client):
            run_pinned(data / "upstream/src/evaluation/evaluate_qa.py", JUDGE_HASH,
                       ["gpt-4o", hypotheses, data / LONG_FILE])
    labels = Path(str(hypotheses) + ".eval-results-gpt-4o")
    renamed = out / "judge-results.jsonl"
    labels.rename(renamed)
    rows = [json.loads(line) for line in renamed.read_bytes().splitlines()]
    if [r["question_id"] for r in rows] != list(predictions) or len(requests) != len(rows):
        raise ValueError("official QA did not return exactly the submitted cases")
    text = run_pinned(metrics, METRICS_SHA, [renamed, data / LONG_FILE])
    (out / "upstream-metrics.txt").write_text(text, encoding="utf8")
    write_json(out / "score.json", dict(offline=dry, selected=ids, submitted=len(rows),
               correct=sum(r["autoeval_label"]["label"] for r in rows), request_digests=requests,
               model="fixture" if dry else paper_deepseek.MODEL, calls=0 if dry else len(requests),
               aggregate=False, missing=[i for i in ids if i not in predictions]))


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("phase", choices=["check", "solve", "score"])
    p.add_argument("--data", type=Path, required=True)
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--metrics", type=Path, required=True)
    args = p.parse_args()
    data, out = args.data.resolve(), args.out.resolve()
    if out.is_relative_to(data):
        p.error("use an isolated output directory")
    if args.phase == "score":
        if (out / "score.json").exists() or (out / "judge-results.jsonl").exists():
            p.error("already graded")
        score(data, args.metrics, out / "hypotheses.jsonl", out)
        return
    cases = list(sample(data))
    out.mkdir(exist_ok=False, parents=True)
    write_json(out / "selection.json", [{"id": c.id, "history_chunks": len(c.chunks),
               "question_sha256": sha256(c.questions[0].prompt.encode()).hexdigest(),
               "question_date_sha256": sha256(c.questions[0].question_date.encode()).hexdigest()} for c in cases])
    if args.phase == "check":
        synthetic = out / "fixture.jsonl"
        synthetic.write_text("".join(json.dumps(dict(question_id=c.id, hypothesis="fixture")) + "\n"
                                     for c in cases), encoding="utf8")
        score(data, args.metrics, synthetic, out, dry=True)
        return
    os.environ["DARA_EVAL_FORMAL_KEY_ENV"] = paper_deepseek.KEY
    result = asyncio.run(personal_m1.replay("longmemeval", cases, out, "formal", export_answers=False,
                                           index_history=True))
    write_json(out / "run.json", dict(result, model=paper_deepseek.MODEL, intended=paper_deepseek.RELEASE,
                                      index_history=True, fact_read_reminder="once for a single authorized hit"))


if __name__ == "__main__":
    main()
