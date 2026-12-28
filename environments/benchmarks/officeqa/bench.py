"""OfficeQA Pro / Full / Pro V2 benchmark runner for DAClaw.

  python -m environments.benchmarks.officeqa.bench download --subset pro
  python -m environments.benchmarks.officeqa.bench sample --limit 5
  python -m environments.benchmarks.officeqa.bench run --name my-run \
      --model <model> --base-url <url>
  python -m environments.benchmarks.officeqa.bench summary --name my-run

Outputs go to <bench_root>/runs/<run_name>/:
  config.json                 resolved config + selected uids (no secrets)
  <uid>/result.json           pass/fail, score, predicted answer, usage, timings
  <uid>/messages.json         full agent conversation (OpenAI format)
  summary.csv                 one row per question
  summary.json                accuracy overall / by tolerance / by difficulty

Datasets are gated on Hugging Face; accept the terms on the dataset page and
set HF_TOKEN before running `download`.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

HERE = Path(__file__).resolve().parent
if str(HERE.parent.parent.parent) not in sys.path:
    sys.path.insert(0, str(HERE.parent.parent.parent))

from environments.benchmarks.officeqa import runner  # noqa: E402

SUBSETS: Dict[str, Dict[str, str]] = {
    "pro": {
        "repo": "databricks/officeqa",
        "questions": "officeqa_pro.csv",
        "corpus_pattern": "treasury_bulletins_parsed/transformed/*.txt",
        "corpus_rel": "treasury_bulletins_parsed/transformed",
        "dest": "officeqa",
    },
    "full": {
        "repo": "databricks/officeqa",
        "questions": "officeqa_full.csv",
        "corpus_pattern": "treasury_bulletins_parsed/transformed/*.txt",
        "corpus_rel": "treasury_bulletins_parsed/transformed",
        "dest": "officeqa",
    },
    "pro_v2": {
        "repo": "databricks/officeqa-pro-v2",
        "questions": "officeqa_pro_v2.csv",
        "corpus_pattern": "parsed_corpus/jsons/*.json",
        "corpus_rel": "parsed_corpus/jsons",
        "dest": "officeqa-pro-v2",
    },
}

DEFAULT_CONFIG = str(HERE / "default.yaml")


def _uids(value: Optional[Any]) -> List[str]:
    if not value:
        return []
    if isinstance(value, str):
        return [part.strip() for part in value.split(",") if part.strip()]
    return [str(v).strip() for v in value if str(v).strip()]


def _apply_data_overrides(cfg: Dict[str, Any], args: argparse.Namespace) -> None:
    data = cfg.setdefault("data", {})
    if getattr(args, "subset", None):
        data["subset"] = args.subset
        spec = SUBSETS.get(args.subset)
        if spec is not None:
            default_root = (
                Path((cfg.get("paths") or {}).get("bench_root") or "~/officeqa_bench").expanduser()
                / "data"
                / spec["dest"]
            )
            if not getattr(args, "questions_file", None):
                data["questions_file"] = str(default_root / spec["questions"])
            if not getattr(args, "corpus_dir", None):
                data["corpus_dir"] = str(default_root / spec["corpus_rel"])
    if getattr(args, "questions_file", None):
        data["questions_file"] = str(Path(args.questions_file).expanduser())
    if getattr(args, "corpus_dir", None):
        data["corpus_dir"] = str(Path(args.corpus_dir).expanduser())


def _apply_agent_overrides(cfg: Dict[str, Any], args: argparse.Namespace) -> None:
    agent = cfg.setdefault("agent", {})
    if getattr(args, "model", None):
        agent["model"] = args.model
    if getattr(args, "base_url", None):
        agent["base_url"] = args.base_url
    if getattr(args, "api_key_env", None):
        agent["api_key_env"] = args.api_key_env
    scoring = cfg.setdefault("scoring", {})
    if getattr(args, "tolerance", None) is not None:
        scoring["tolerance"] = float(args.tolerance)
    run_cfg = cfg.setdefault("run", {})
    if getattr(args, "workers", None):
        run_cfg["workers"] = int(args.workers)
    if getattr(args, "keep_workspaces", False):
        run_cfg["keep_workspaces"] = True


def _selection_args(cfg: Dict[str, Any], args: argparse.Namespace) -> Dict[str, Any]:
    run_cfg = cfg.get("run") or {}
    uids = _uids(getattr(args, "uids", None)) or _uids(run_cfg.get("uids"))
    difficulty = (
        args.difficulty
        if getattr(args, "difficulty", None) is not None
        else str(run_cfg.get("difficulty") or "")
    )
    sample_size = (
        int(args.sample_size)
        if getattr(args, "sample_size", None) is not None
        else int(run_cfg.get("sample_size") or 0)
    )
    seed = (
        int(args.seed)
        if getattr(args, "seed", None) is not None
        else int(run_cfg.get("sample_seed") or 20260309)
    )
    limit = (
        int(args.limit)
        if getattr(args, "limit", None) is not None
        else int(run_cfg.get("limit") or 0)
    )
    return {
        "uids": uids,
        "difficulty": difficulty,
        "sample_size": sample_size,
        "sample_seed": seed,
        "limit": limit,
    }


def _selected(cfg: Dict[str, Any], args: argparse.Namespace) -> List[Dict[str, Any]]:
    rows = runner.load_questions(cfg["data"]["questions_file"])
    return runner.select_questions(rows, **_selection_args(cfg, args))


def cmd_download(args: argparse.Namespace) -> int:
    cfg = runner.load_config(args.config)
    _apply_data_overrides(cfg, args)
    subset = args.subset or (cfg.get("data") or {}).get("subset") or "pro"
    if subset not in SUBSETS:
        print(f"unknown subset: {subset} (choose from {', '.join(SUBSETS)})", file=sys.stderr)
        return 2
    spec = SUBSETS[subset]
    try:
        from huggingface_hub import hf_hub_download, snapshot_download
    except Exception as exc:  # noqa: BLE001
        print(
            "huggingface_hub is required for download: pip install huggingface_hub "
            f"({type(exc).__name__}: {exc})",
            file=sys.stderr,
        )
        return 2

    token = os.environ.get("HF_TOKEN") or os.environ.get("HUGGING_FACE_HUB_TOKEN")
    data_root = Path(args.data_root).expanduser() if args.data_root else (
        Path((cfg.get("paths") or {}).get("bench_root") or "~/officeqa_bench").expanduser() / "data"
    )
    dest = data_root / spec["dest"]
    dest.mkdir(parents=True, exist_ok=True)
    repo = spec["repo"]
    questions_path = dest / spec["questions"]
    corpus_path = dest / spec["corpus_rel"]

    try:
        if not args.corpus_only:
            path = hf_hub_download(
                repo_id=repo,
                filename=spec["questions"],
                repo_type="dataset",
                local_dir=str(dest),
                token=token,
            )
            print(f"questions: {path}")
        if not args.questions_only:
            snapshot_download(
                repo_id=repo,
                repo_type="dataset",
                allow_patterns=[spec["corpus_pattern"]],
                local_dir=str(dest),
                token=token,
            )
            print(f"corpus:    {corpus_path}")
    except Exception as exc:  # noqa: BLE001
        msg = str(exc)
        print(f"download failed: {type(exc).__name__}: {msg}", file=sys.stderr)
        if "401" in msg or "403" in msg or "gated" in msg.lower() or "access" in msg.lower():
            print(
                f"OfficeQA datasets are gated on Hugging Face. Request access at "
                f"https://huggingface.co/datasets/{repo} and set HF_TOKEN.",
                file=sys.stderr,
            )
        return 1

    print("\nUse these paths in default.yaml or pass them on the command line:")
    print(f"  data.questions_file: {questions_path}")
    print(f"  data.corpus_dir:     {corpus_path}")
    if subset == "pro_v2":
        print(
            "Note: OfficeQA Pro V2 ships parsed JSON (no pre-transformed txt). "
            "Set data.corpus_dir to the JSON directory or convert it with the "
            "upstream corpus_scripts before running."
        )
    return 0


def cmd_sample(args: argparse.Namespace) -> int:
    cfg = runner.load_config(args.config)
    _apply_data_overrides(cfg, args)
    rows = _selected(cfg, args)
    if not rows:
        print("no questions selected")
        return 2
    for i, row in enumerate(rows, 1):
        question = row["question"].replace("\n", " ")
        if len(question) > 160:
            question = question[:160] + "..."
        print(
            f"{i:4d} {row['uid']:<12} {row.get('difficulty', ''):<5} "
            f"{row.get('source_files', '')[:60]:<60} {question}"
        )
    print(f"\n{len(rows)} question(s)")
    return 0


async def _run_async(cfg: Dict[str, Any], args: argparse.Namespace, run_dir: Path, rows: List[Dict[str, Any]]) -> int:
    from openai import AsyncOpenAI

    agent_cfg = cfg.get("agent") or {}
    model = str(agent_cfg.get("model") or "").strip()
    if not model:
        print("agent.model is empty; pass --model <model> or edit default.yaml", file=sys.stderr)
        return 2
    key_env = str(agent_cfg.get("api_key_env") or "OPENAI_API_KEY")
    api_key = runner.resolve_api_key(cfg)
    base_url = str(agent_cfg.get("base_url") or "https://api.openai.com/v1")
    workers = max(1, int((cfg.get("run") or {}).get("workers", 1)))

    client = AsyncOpenAI(base_url=base_url, api_key=api_key, timeout=600, max_retries=0)
    sem = asyncio.Semaphore(workers)
    done = 0
    total = len(rows)

    async def one(row: Dict[str, Any]) -> None:
        nonlocal done
        uid = str(row["uid"])
        out_dir = run_dir / runner._safe_dirname(uid)
        res_path = out_dir / "result.json"
        if res_path.is_file() and not args.force:
            try:
                prev = json.loads(res_path.read_text(encoding="utf-8"))
                if prev.get("status") == "ok":
                    done += 1
                    print(f"[{done}/{total}] [skip] {uid} (done)", flush=True)
                    return
            except Exception:  # noqa: BLE001
                pass
        async with sem:
            print(f"[start] {uid} ({row.get('difficulty', '')})", flush=True)
            res = await runner.run_task(row, cfg, out_dir, client)
            done += 1
            print(
                f"[{done}/{total}] [done] {uid} status={res.get('status')} "
                f"score={res.get('score')} turns={res.get('turns_used')} "
                f"{res.get('elapsed_seconds')}s"
                + (f" error={str(res.get('error'))[:120]}" if res.get("error") else ""),
                flush=True,
            )

    try:
        await asyncio.gather(*(one(row) for row in rows))
    finally:
        await client.close()

    summary = runner.write_summary(run_dir, cfg)
    print(
        f"summary: {summary['n_passed']}/{summary['n_scored']} passed "
        f"({summary['accuracy']}%) scanned={summary['n_total']} "
        f"errors={summary['n_errors']} timeout={summary['n_timeout']} -> {run_dir / 'summary.csv'}"
    )
    return 0 if summary["n_errors"] == 0 else 1


def cmd_run(args: argparse.Namespace) -> int:
    cfg = runner.load_config(args.config)
    _apply_data_overrides(cfg, args)
    _apply_agent_overrides(cfg, args)

    logging.basicConfig(level=logging.WARNING, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    for noisy in ("httpx", "openai", "urllib3"):
        logging.getLogger(noisy).setLevel(logging.WARNING)

    rows = _selected(cfg, args)
    if not rows:
        print("no questions selected", file=sys.stderr)
        return 2
    model = str((cfg.get("agent") or {}).get("model") or "").strip()
    if not model:
        print("agent.model is empty; pass --model <model> or edit default.yaml", file=sys.stderr)
        return 2

    run_name = args.name or f"run_{time.strftime('%Y%m%d_%H%M%S')}"
    run_dir = Path(cfg["paths"]["bench_root"]).expanduser() / "runs" / run_name
    run_dir.mkdir(parents=True, exist_ok=True)
    existing_cfg = run_dir / "config.json"
    if existing_cfg.is_file() and not args.force:
        try:
            prev = json.loads(existing_cfg.read_text(encoding="utf-8"))
            prev_model = str((prev.get("agent") or {}).get("model") or "")
            if prev_model and prev_model != model:
                print(
                    f"run {run_name!r} was started with model {prev_model!r}, not {model!r}; "
                    "use a new --name or pass --force to overwrite",
                    file=sys.stderr,
                )
                return 2
        except Exception:  # noqa: BLE001
            pass

    cfg_out = json.loads(json.dumps(cfg))
    cfg_out["run_name"] = run_name
    cfg_out["created"] = time.strftime("%Y-%m-%d %H:%M:%S")
    cfg_out["selected"] = [
        {"uid": r["uid"], "difficulty": r.get("difficulty", ""), "source_files": r.get("source_files", "")}
        for r in rows
    ]
    cfg_out["reward_source"] = "databricks/officeqa reward.py @7b9a3c154ef9fb40215bb67934afc43e6799de16"
    (run_dir / "config.json").write_text(
        json.dumps(cfg_out, ensure_ascii=False, indent=1), encoding="utf-8"
    )

    print(
        f"OfficeQA {cfg.get('data', {}).get('subset', '')}: {len(rows)} question(s), "
        f"model={cfg['agent'].get('model')} @ {cfg['agent'].get('base_url')}, "
        f"workers={(cfg.get('run') or {}).get('workers', 1)}, run={run_dir}",
        flush=True,
    )
    try:
        return asyncio.run(_run_async(cfg, args, run_dir, rows))
    except RuntimeError as exc:
        print(str(exc), file=sys.stderr)
        return 2


def cmd_summary(args: argparse.Namespace) -> int:
    cfg = runner.load_config(args.config)
    _apply_data_overrides(cfg, args)
    name = args.name
    if not name:
        print("--name is required", file=sys.stderr)
        return 2
    run_dir = Path(cfg["paths"]["bench_root"]).expanduser() / "runs" / name
    if not run_dir.is_dir():
        print(f"run directory not found: {run_dir}", file=sys.stderr)
        return 2
    summary = runner.write_summary(run_dir, cfg)
    print(f"OfficeQA {summary['subset']} -- {summary['n_total']} result(s)")
    print(f"  scored:     {summary['n_scored']} (passed {summary['n_passed']}, accuracy {summary['accuracy']}%)")
    print(f"  errors:     {summary['n_errors']}   timeout: {summary['n_timeout']}")
    print(f"  tolerance:  {summary['tolerance']}")
    print("  by tolerance:")
    for tol, accuracy in summary["accuracy_by_tolerance"].items():
        print(f"    {float(tol) * 100:>5.1f}%: {accuracy}%")
    if summary["by_difficulty"]:
        print("  by difficulty:")
        for diff, stats in summary["by_difficulty"].items():
            print(f"    {diff:<12} n={stats['n']} accuracy={stats['accuracy']}%")
    print(f"  artifacts:  {run_dir}")
    return 0


def _add_selection_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--questions-file", default=None)
    parser.add_argument("--corpus-dir", default=None)
    parser.add_argument("--uids", default=None, help="comma-separated uids")
    parser.add_argument("--difficulty", default=None, help="easy | hard")
    parser.add_argument("--sample-size", type=int, default=None, help="random sample size (0 = all)")
    parser.add_argument("--seed", type=int, default=None, help="sample seed")
    parser.add_argument("--limit", type=int, default=None, help="take first N selected questions")


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_dl = sub.add_parser("download", help="download questions and corpus from Hugging Face (gated)")
    p_dl.add_argument("--config", default=DEFAULT_CONFIG)
    p_dl.add_argument("--subset", choices=sorted(SUBSETS), default=None)
    p_dl.add_argument("--data-root", default=None, help="override <bench_root>/data")
    p_dl.add_argument("--questions-only", action="store_true")
    p_dl.add_argument("--corpus-only", action="store_true")

    p_sample = sub.add_parser("sample", help="list selected questions")
    p_sample.add_argument("--config", default=DEFAULT_CONFIG)
    p_sample.add_argument("--subset", default=None)
    _add_selection_args(p_sample)

    p_run = sub.add_parser("run", help="run the agent on selected questions")
    p_run.add_argument("--config", default=DEFAULT_CONFIG)
    p_run.add_argument("--name", default=None)
    p_run.add_argument("--subset", default=None)
    p_run.add_argument("--model", default=None)
    p_run.add_argument("--base-url", default=None)
    p_run.add_argument("--api-key-env", default=None)
    p_run.add_argument("--tolerance", type=float, default=None)
    p_run.add_argument("--workers", type=int, default=None)
    p_run.add_argument("--force", action="store_true")
    p_run.add_argument("--keep-workspaces", action="store_true")
    _add_selection_args(p_run)

    p_sum = sub.add_parser("summary", help="aggregate a finished run")
    p_sum.add_argument("--config", default=DEFAULT_CONFIG)
    p_sum.add_argument("--name", required=True)
    p_sum.add_argument("--subset", default=None)
    p_sum.add_argument("--questions-file", default=None)

    args = ap.parse_args(argv)
    handlers = {
        "download": cmd_download,
        "sample": cmd_sample,
        "run": cmd_run,
        "summary": cmd_summary,
    }
    try:
        return handlers[args.cmd](args)
    except (FileNotFoundError, ValueError) as exc:
        print(str(exc), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
