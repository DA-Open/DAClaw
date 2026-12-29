"""Use DSBench's original analysis judge on one sealed data_old.zip prediction.

The upstream script uses a hardcoded solver directory as an input convention.
The actual solver and the separately routed judge are recorded in status.json.
"""
import argparse
from contextlib import chdir, redirect_stdout
from hashlib import file_digest, sha256
from io import BytesIO
import json
import os
from pathlib import Path
import runpy
from types import SimpleNamespace
from unittest.mock import patch
from zipfile import ZipFile

import httpx
import openai

from . import paper_deepseek
from .native_data_inputs import DS_ARCHIVE, DS_REVIEWED_INPUTS, DS_SOURCE_SHA

TASKS = ("00000034/question1", "00000034/question8", "00000034/question16")
FOLDER = Path("save_process/gpt-3.5-turbo-0125")


def read(path):
    return json.loads(path.read_bytes())


def submission(trial):
    summary = read(trial / "summary.json")
    uid = summary["id"]
    record = read(trial / "product-evidence.json")
    visible = read(trial / "visible-input.json")
    checksum = sha256(json.dumps(visible, sort_keys=True).encode()).hexdigest()
    if (uid not in TASKS or checksum != DS_REVIEWED_INPUTS[uid] or summary["dataset"] != "dsbench"
            or summary["model"] != paper_deepseek.MODEL or not summary["product_verified"]
            or not summary["successful_data_query"] or not record["verified"]
            or not record["answer"].strip() or record["reply_status"] != "succeeded"
            or not record["model_calls"] or any(c["blocked_fixture_label"] for c in record["model_calls"])):
        raise ValueError("missing a verified, reviewed DSBench response")
    return uid, record["answer"]


def autogen_summary(trial):
    """Accept only the final reflection of the bound, live AutoGen chat."""
    run = read(trial / "run.json")
    uid = f"00000034/question{run['case']}"
    workers = run["workers"]
    answer = read(trial / "prediction.json")["summary"]
    if (uid not in TASKS or run["mode"] != "live" or run["status"] != "delivered"
            or run["model"] != paper_deepseek.MODEL or run["release"] != paper_deepseek.RELEASE
            or run["inputs"]["public_sha256"] != DS_REVIEWED_INPUTS[uid]
            or not workers or not run["calls"] or any(c["blocked_fixture_label"] for c in run["calls"])
            or not all(w["verified"] and w["status"] == "succeeded" for w in workers)
            or workers[-1]["role"] != "summary" or not answer.strip()
            or len(workers) != run["native"]["requests"]
            or sha256(answer.encode()).hexdigest() != run["native"]["summary_sha256"]):
        raise ValueError("unverified notebook reflection")
    return uid, answer


def stage(bank, uid, answer, out):
    challenge, question = uid.split("/")
    with (bank / "official/dsbench/source.zip").open("rb") as f:
        if file_digest(f, "sha256").hexdigest() != DS_SOURCE_SHA:
            raise ValueError("wrong DSBench release")
        with ZipFile(f) as z:
            root = "DSBench-main/data_analysis/"
            row, = [r for r in map(json.loads, z.read(root + "data.json").splitlines()) if r["id"] == challenge]
            idx = row["questions"].index(question)
            row.update(questions=[question], answers=[row["answers"][idx]])
            (out / "data.json").write_text(repr(row) + "\n", encoding="utf8")
            with ZipFile(BytesIO(z.read("DSBench-main/" + DS_ARCHIVE))) as data:
                entry = "data/" + uid + ".txt"
                (out / entry).parent.mkdir(parents=True)
                (out / entry).write_bytes(data.read(entry))
            (out / "compute_answer.py").write_bytes(z.read(root + "compute_answer.py"))
    # The verified notebook summary is the prediction. Adapt our payload, leaving the scorer untouched.
    (out / FOLDER).mkdir(parents=True)
    (out / FOLDER / f"{challenge}.json").write_text(repr({"response": answer}) + "\n", encoding="utf8")
    return FOLDER


class Judge:
    def __init__(self, key):
        self.key = key
        self.calls = 0
        self.vote = None
        self.chat = SimpleNamespace(completions=self)

    def create(self, *, model, messages, **options):
        if (model != "gpt-4o-2024-05-13" or self.calls != 0 or len(messages) != 1
                or options.get("temperature") != 0 or options.get("max_tokens") != 256):
            raise ValueError("unexpected DSBench request")
        self.calls += 1
        block, = messages[0]["content"]
        if block["type"] != "text" or messages[0]["role"] != "user":
            raise ValueError("unexpected DSBench content")
        # Preserve the original prompt, decoding limits and the upstream True/False parser.
        body = dict(options, model=paper_deepseek.MODEL, thinking={"type": "disabled"},
                    messages=[{"role": "user", "content": block["text"]}])
        with httpx.Client(timeout=100, trust_env=False, follow_redirects=False) as client:
            response = client.post(paper_deepseek.BASE + "/chat/completions", json=body,
                                   headers={"Authorization": "Bearer " + self.key})
            response.raise_for_status()
            record = response.json()
        choice = record["choices"][0]
        raw = choice["message"]["content"]
        if (record["model"] not in (paper_deepseek.MODEL, paper_deepseek.RELEASE)
                or choice["finish_reason"] != "stop" or not isinstance(raw, str) or not raw.strip()):
            raise ValueError("incomplete judge response")
        self.vote = dict(model=record["model"], usage=record.get("usage"), content=raw)
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=raw))])


def evaluate(out, judge, folder=FOLDER):
    with chdir(out), patch.object(openai, "OpenAI", return_value=judge), \
            Path("judge.log").open("x", encoding="utf8") as log, redirect_stdout(log):
        runpy.run_path("compute_answer.py", run_name="__main__")
    # Upstream turns API errors into False. Do not report such a fallback as a real vote.
    results, = (out / folder / "results.json").read_text(encoding="utf8").splitlines()
    if judge.calls != 1 or judge.vote is None or json.loads(results) != [judge.vote["content"]]:
        raise ValueError("missing native vote")
    return "true" in judge.vote["content"].lower()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data", type=Path, required=True)
    parser.add_argument("--trial", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--deepseek", action="store_true", required=True)
    parser.add_argument("--autogen", action="store_true")
    args = parser.parse_args()
    uid, answer = autogen_summary(args.trial) if args.autogen else submission(args.trial)
    out = args.out.resolve()
    out.mkdir(parents=True)
    folder = stage(args.data.resolve(), uid, answer, out)
    judge = Judge(os.environ[paper_deepseek.KEY].strip())
    if not judge.key:
        raise ValueError("DeepSeek profile required")
    record = dict(id=uid, status="pending", solver=paper_deepseek.MODEL, release=DS_ARCHIVE,
                  answer_sha256=sha256(answer.encode()).hexdigest(), benchmark_aggregate=False)
    try:
        record.update(input_field="response", prediction_source="summary" if args.autogen else "response",
                      scorer_sha256=sha256((out / "compute_answer.py").read_bytes()).hexdigest())
        record.update(status="graded", passed=evaluate(out, judge, folder))
    finally:
        record.update(judge_calls=judge.calls, vote=judge.vote)
        (out / "status.json").write_text(json.dumps(record, indent=2), encoding="utf8")


if __name__ == "__main__":
    main()
