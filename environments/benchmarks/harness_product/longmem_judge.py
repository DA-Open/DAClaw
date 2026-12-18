"""Score saved LongMemEval_S predictions, isolated from solver turns.

Use the pinned upstream question/abstention prompts. The requested Sol judge
is an explicit substitution for the upstream GPT-4o judge, so scores are local.
"""
import argparse
from hashlib import sha256
import json
from pathlib import Path
import runpy

from .personal_m1_inputs import LONG_FILE, LONG_HASH, verified
from .product import formal_config

JUDGE_HASH = "ecce9c4c79dc89d99534ac17b383a5cbb5b9f0c69ee98adaf0684742e3d95251"


def read_predictions(raw, references, limit):
    if not 1 <= limit <= len(references):
        raise ValueError("invalid judge call budget")
    predictions = {}
    for line in raw.splitlines():
        item = json.loads(line)
        qid = item["question_id"]
        if (qid not in references or qid in predictions or set(item) != {"question_id", "hypothesis"}
                or not isinstance(item["hypothesis"], str) or not item["hypothesis"].strip()):
            raise ValueError("unknown, duplicate or missing prediction")
        predictions[qid] = item["hypothesis"]
    if not predictions or len(predictions) > limit:
        raise ValueError("empty submission or judge call budget exceeded")
    return predictions


def grade(data, predictions, out, limit):
    from openai import OpenAI

    ref = json.loads(verified(data / LONG_FILE, LONG_HASH).read_bytes())
    refs = {r["question_id"]: r for r in ref}
    raw = predictions.read_bytes()
    answers = read_predictions(raw, refs, limit)
    upstream = verified(data / "upstream/src/evaluation/evaluate_qa.py", JUDGE_HASH)
    prompt = runpy.run_path(str(upstream))["get_anscheck_prompt"]
    config = formal_config()
    with OpenAI(api_key=config.api_key(), base_url=config.base_url, max_retries=0, timeout=60) as client:
        with out.open("x", encoding="utf8") as stream:
            for qid, answer in answers.items():
                row = refs[qid]
                request = prompt(row["question_type"], row["question"], row["answer"], answer,
                                 abstention="_abs" in qid)
                result = client.responses.create(model=config.model, reasoning={"effort": config.reasoning_effort},
                                                 input=request, max_output_tokens=512, store=False)
                label = result.output_text.strip().lower().rstrip(".")
                if result.status != "completed" or label not in ("yes", "no"):
                    raise ValueError("indeterminate judge output")
                record = dict(question_id=qid, autoeval_label=label == "yes",
                              model=config.model, effort=config.reasoning_effort, official=False,
                              prediction_sha256=sha256(raw).hexdigest(), judge_sha256=JUDGE_HASH,
                              usage=result.usage.model_dump() if result.usage else None)
                stream.write(json.dumps(record) + "\n")
                stream.flush()


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--data", type=Path, required=True)
    p.add_argument("--predictions", type=Path, required=True)
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--max-calls", type=int, required=True)
    p.add_argument("--formal-gpt", action="store_true", required=True)
    args = p.parse_args()
    grade(args.data, args.predictions, args.out, args.max_calls)
