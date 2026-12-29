"""Stage authorized GAIA validation prompts or grade the three text submissions privately."""
import argparse
from contextlib import redirect_stdout
from hashlib import sha256
import io
import json
import os
from pathlib import Path
import re
import runpy

REV = "682dd723ee1e1697e00360edccf2366dc8418dd9"
SCORER = "9f133d71362e77b3539f1514f31b9c101a545fec"
SCORER_HASH = "0d44c07f3046eec521697c22e3eaca8719cc81e422a8eaf32695c5f22bdac6e2"
META = "2023/validation/metadata.parquet"
URL = f"https://huggingface.co/datasets/gaia-benchmark/GAIA/resolve/{REV}/{META}"


def authorize(root):
    import requests
    target = root / META
    if target.exists():
        return {"source": "local", "sha256": sha256(target.read_bytes()).hexdigest()}
    home = Path(os.getenv("HF_HOME", Path.home() / ".cache/huggingface"))
    path = Path(os.getenv("HF_TOKEN_PATH", home / "token"))
    token = os.getenv("HF_TOKEN") or (path.read_text().strip() if path.is_file() else "")
    headers = {"Authorization": "Bearer " + token} if token else {}
    try:
        with requests.get(URL, timeout=30, headers=headers) as r:
            if r.status_code != 200:
                return {"http": r.status_code, "gated": r.headers.get("X-Error-Code") == "GatedRepo",
                        "credential_present": bool(token)}
            data = r.content
    except requests.RequestException as error:
        return {"transport_error": type(error).__name__}
    if not data.startswith(b"PAR1") or not data.endswith(b"PAR1"):
        raise ValueError("expected a validation parquet file")
    target.parent.mkdir(exist_ok=True, parents=True)
    with target.open("xb") as f:
        f.write(data)
    return {"source": REV, "sha256": sha256(data).hexdigest()}


def sample(root, *, private=False):
    from pyarrow.parquet import ParquetFile
    fields = ["task_id", "Level", "file_name"] + (["Final answer"] if private else ["Question"])
    rows = ParquetFile(root / META).read(columns=fields).to_pylist()
    picked = {}
    for r in rows:
        if str(r["Level"]) != "1" or r["file_name"]:
            continue
        key = r["task_id"]
        if not re.fullmatch(r"[A-Za-z0-9-]{1,80}", key) or key in picked:
            raise ValueError("invalid or duplicate task ID")
        picked[key] = r["Final answer" if private else "Question"]
    keys = sorted(picked)[:3]
    if len(keys) != 3 or any(not isinstance(picked[k], str) or not picked[k].strip() for k in keys):
        raise ValueError("incomplete GAIA validation sample")
    return {k: picked[k] for k in keys}


def scorer(script):
    if sha256(script.read_bytes()).hexdigest() != SCORER_HASH:
        raise ValueError("unverified GAIA scorer")
    return runpy.run_path(str(script))["question_scorer"]


def product_predictions(root, runs):
    """Bind each sample_run export to the original public prompt before opening any labels."""
    questions = sample(root)
    for key, question in questions.items():
        row = json.loads((runs / key / "product-evidence.json").read_bytes())
        if (row.get("task_id") != key or row.get("question_sha256") != sha256(question.encode()).hexdigest()
                or row.get("verified") is not True or row.get("reply_status") != "succeeded"
                or not row.get("model_calls") or row.get("preview_truncated") is not False):
            raise ValueError("missing, mismatched or incomplete GAIA product receipt")
        yield {"task_id": key, "model_answer": row["answer"]}


def grade(root, predictions, script):
    if predictions.is_dir():
        rows = list(product_predictions(root, predictions))
    else:
        rows = [json.loads(line) for line in predictions.read_bytes().splitlines()]
    labels = sample(root, private=True)
    outputs = {}
    for row in rows:
        key, text = row["task_id"], row["model_answer"]
        if key in outputs or key not in labels or not isinstance(text, str) or not text.strip():
            raise ValueError("duplicate, unrelated or empty prediction")
        outputs[key] = text
    if outputs.keys() != labels.keys():
        raise ValueError("incomplete sample")
    check = scorer(script)
    with redirect_stdout(io.StringIO()):
        return {k: bool(check(outputs[k], value)) for k, value in labels.items()}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("phase", choices=("access", "stage", "grade", "controls"))
    parser.add_argument("--root", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--scorer", type=Path)
    parser.add_argument("--predictions", type=Path)
    args = parser.parse_args()
    if args.phase == "access":
        result = {"revision": REV, "calls": 0, **authorize(args.root)}
    elif args.phase == "stage":
        if args.output.resolve().is_relative_to(args.root.resolve()):
            parser.error("keep the solver export separate from private metadata")
        result = [{"task_id": k, "Question": question} for k, question in sample(args.root).items()]
    elif args.phase == "controls":
        check = scorer(args.scorer)
        controls = [bool(check(a, b)) for a, b in [("1,234", "1234"), ("A; B", "a, b"), ("7", "8")]]
        if controls != [True, True, False]:
            raise ValueError("unexpected official scorer result")
        result = {"scorer_revision": SCORER, "sha256": SCORER_HASH, "controls": controls, "model_calls": 0}
    else:
        result = grade(args.root, args.predictions, args.scorer)
    with args.output.open("x", encoding="utf8") as output:
        json.dump(result, output, indent=2, ensure_ascii=False)


if __name__ == "__main__":
    main()
