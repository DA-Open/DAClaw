"""Product compatibility runner and separate synthetic scoring."""
import argparse
import asyncio
from collections import Counter, defaultdict
import json
import os
from pathlib import Path
import platform
import re
import subprocess
from tempfile import TemporaryDirectory

from harness.evaluation_profile import isolated_profile

from . import demo
from .inputs import TRACKS, Unsupported, identifier, normalize
from .product import FORMAL_MODEL, digest, formal_config, loopback_url, run_case, write_json


def revision():
    root = Path(__file__).resolve().parents[3]
    installed = root / "benchmark-revision.txt"
    if not (root / ".git").exists() and installed.is_file():
        sha = installed.read_text(encoding="ascii").strip()
        if not re.fullmatch(r"[a-f0-9]{40}", sha):
            raise ValueError("invalid packaged revision")
        return {"commit": sha, "source": "packaged_snapshot",
                "candidate_version": (root / "packaging/release/candidate-version.txt").read_text().strip(),
                "adapter_sha256": {p.name: digest(p.read_bytes()) for p in sorted(Path(__file__).parent.glob("*.py"))},
                "python": platform.python_version(), "platform": platform.platform()}
    # Never pass the model credential to Git or any of its helper processes.
    binary = os.environ.get("DARA_EVAL_GIT", "git")
    if binary != "git" and not Path(binary).is_absolute():
        raise ValueError("expected absolute git executable")
    env = {k: os.environ[k] for k in ("PATH", "SYSTEMROOT", "WINDIR", "TEMP", "TMP", "LANG", "LC_ALL")
           if k in os.environ}

    def git(*args):
        return subprocess.check_output([binary, *args], cwd=root, env=env, timeout=15)

    sha, *tree = git("rev-parse", "HEAD", "HEAD^{tree}").decode("ascii").splitlines()
    inputs = ("src/harness", "environments/benchmarks/harness_product", "packaging/release/candidate-version.txt")
    diff = git("diff", "--binary", "HEAD", "--", *inputs)
    untracked = git("ls-files", "-z", "--others", "--exclude-standard", *inputs)
    additions = {name: digest((root / name).read_bytes()) for name in untracked.decode().split("\0") if name}
    adapter = {path.name: digest(path.read_bytes()) for path in sorted(Path(__file__).parent.glob("*.py"))}
    return {"candidate_version": (root / "packaging/release/candidate-version.txt").read_text().strip(),
            "commit": sha, "tree": tree[0] if tree else None, "tracked_harness_diff_sha256": digest(diff),
            "tracked_harness_dirty": bool(diff), "untracked_harness_sha256": additions,
            "adapter_sha256": adapter,
            "python": platform.python_version(), "platform": platform.platform()}


def workload(args, scratch):
    if args.demo:
        return list(demo.cases(scratch)), scratch
    rows = json.loads(args.input.read_text(encoding="utf-8-sig"))
    if not isinstance(rows, list):
        raise ValueError("input must be a JSON array of cases")
    return [(args.suite, item) for item in rows], args.data_root.resolve() if args.data_root else None


async def run(args):
    formal = getattr(args, "formal_gpt", False)
    if formal and (args.demo or args.loopback_url or args.model):
        raise ValueError("formal GPT uses an explicit workload and fixed model")
    if formal:
        formal_config().api_key()
    model_name = FORMAL_MODEL if formal else args.model
    args.output.mkdir(parents=True)
    with TemporaryDirectory(prefix="allowed-data-", dir=args.output) as scratch:
        samples, root = workload(args, Path(scratch))
        if not samples:
            raise ValueError("the workload is empty")
        if len(samples) > args.max_cases:
            raise ValueError("workload exceeds --max-cases; make an explicit subset")
        metadata = revision() | {"product_profile": isolated_profile().model_dump(mode="json"),
                                 "reasoning_effort": formal_config().reasoning_effort if formal else None,
                                 "official_judge": False, "model": model_name if args.loopback_url or formal else "scripted",
                                 "backend": "isolated ASGI Harness with memory repositories",
                                 "max_adapter_calls_per_case": args.max_calls, "max_cases": args.max_cases,
                                 "max_task_retries": args.retries, "workflow_retries": 0,
                                 "wire": "loopback OpenAI Chat, SDK retries disabled"
                                         if args.loopback_url else ("OpenAI Responses, SDK retries disabled" if formal else "none (scripted)")}
        write_json(args.output / "run.json", metadata)
        reports, hypotheses, seen = [], [], set()
        quota_exhausted = False
        for index, (suite, raw) in enumerate(samples):
            label = f"case-{index + 1:04}"
            public_id = label
            try:
                if not isinstance(raw, dict):
                    raise ValueError("case must be a JSON object")
                public_id = identifier(raw.get("question_id" if suite == "longmemeval" else "task_id"))
                if (suite, public_id) in seen:
                    raise ValueError("duplicate case identifier")
                seen.add((suite, public_id))
                case = normalize(suite, raw, root)
            except (Unsupported, ValueError) as exc:
                result = {"status": "unsupported" if isinstance(exc, Unsupported) else "invalid",
                          "reason": str(exc), "adapter_calls": 0, "cost_usd": None}
                (args.output / label).mkdir(exist_ok=True)
            else:
                if quota_exhausted:
                    (args.output / label).mkdir()
                    result = {"status": "not_run", "reason": "insufficient_quota",
                              "adapter_calls": 0, "cost_usd": None}
                else:
                    result = await run_case(case, args.output / label, max_calls=args.max_calls, retries=args.retries,
                                            url=args.loopback_url, model_name=model_name, formal_gpt=formal)
                    quota_exhausted = formal and any(c.get("provider_failure") == "insufficient_quota"
                                                     for c in result.get("model_inputs", []))
            result.update({"id": public_id, "suite": suite, "directory": label})
            write_json(args.output / label / "result.json", result)
            reports.append(result)
            if suite == "longmemeval":
                hypotheses.append({"question_id": public_id, "hypothesis": (
                    result.get("hypothesis") or "") if result["status"] == "delivered" else ""})
    statuses = Counter(item["status"] for item in reports)
    write_json(args.output / "summary.json", {
        "denominator": len(reports), "statuses": dict(statuses), "cases": reports, "model_score": None,
        "adapter_calls": sum(item["adapter_calls"] for item in reports),
        "tool_refusals": sum(item.get("tool_refusals", 0) for item in reports),
        "cost_usd": None,
    })
    (args.output / "hypotheses.jsonl").write_text(
        "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in hypotheses), encoding="utf-8")
    print(json.dumps({"denominator": len(reports), "statuses": dict(statuses)}))


def score(args):
    """A separate deterministic smoke oracle; no rubric is loaded by run()."""
    summary = json.loads((args.run / "summary.json").read_text(encoding="utf-8"))
    expected = json.loads(args.key.read_text(encoding="utf-8"))
    suites = defaultdict(set)
    for case in summary["cases"]:
        suites[case["id"]].add(case["suite"])
    if any(len(values) > 1 and key in expected for key, values in suites.items()):
        raise ValueError("ambiguous unqualified oracle ID; use suite/id")
    outcomes = []
    for item in summary["cases"]:
        query = expected.get(f"{item['suite']}/{item['id']}", expected.get(item["id"]))
        text = item.get("hypothesis", "") or ""
        report = item.get("report")
        if report is not None:
            content = (args.run / item["directory"] / report["file"]).read_bytes()
            if digest(content) != report["sha256"]:
                raise ValueError("report digest differs from recorded evidence")
            text = content.decode("utf-8")
        match = query is not None and item["status"] == query["status"] and query.get("contains", "") in text
        outcomes.append({"id": item["id"], "suite": item["suite"], "status": item["status"],
                         "expected_fixture_behavior": match if query is not None else None})
    write_json(args.output, {"denominator": len(outcomes), "outcomes": outcomes,
                            "matching_contract_expectations": sum(row["expected_fixture_behavior"] is True
                                                                  for row in outcomes),
                            "model_score": None, "official_judge": False})


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    runner = commands.add_parser("run")
    runner.add_argument("--demo", action="store_true")
    runner.add_argument("--suite", choices=TRACKS)
    runner.add_argument("--input", type=Path)
    runner.add_argument("--data-root", type=Path)
    runner.add_argument("--output", type=Path, required=True)
    runner.add_argument("--loopback-url")
    runner.add_argument("--model")
    runner.add_argument("--formal-gpt", action="store_true",
                        help="send non-demo inputs to gpt-6.2-sol via OPENAI_API_KEY (billable)")
    runner.add_argument("--max-calls", type=int, default=10)
    runner.add_argument("--max-cases", type=int, default=20)
    runner.add_argument("--retries", type=int, default=1,
                        help="retry a standalone turn after a retryable model failure; workflows are not resubmitted")
    scorer = commands.add_parser("score")
    scorer.add_argument("--run", type=Path, required=True)
    scorer.add_argument("--key", type=Path, required=True)
    scorer.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if args.command == "score":
        score(args)
        return
    if args.demo:
        if any((args.suite, args.input, args.data_root, args.loopback_url, args.model, args.formal_gpt)):
            parser.error("--demo uses only invented built-in data and a scripted model")
    else:
        if args.formal_gpt:
            if args.loopback_url or args.model or not args.suite or not args.input:
                parser.error("--formal-gpt requires --suite and --input without --loopback-url or --model")
        elif not all((args.input, args.suite, args.loopback_url, args.model)):
            parser.error("custom inputs require --suite, --input, --loopback-url and --model")
        if args.suite == "dacomp-da" and args.data_root is None:
            parser.error("DAComp-DA requires --data-root")
        try:
            if args.loopback_url:
                loopback_url(args.loopback_url)
            elif args.formal_gpt:
                formal_config().api_key()
        except ValueError as exc:
            parser.error(str(exc))
    if not (1 <= args.max_calls <= 30 and 1 <= args.max_cases <= 100 and 0 <= args.retries <= 2):
        parser.error("expected max-calls 1–30, max-cases 1–100, retries 0–2")
    asyncio.run(run(args))


if __name__ == "__main__":
    main()
