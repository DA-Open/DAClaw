"""Run one numbered PARE episode, HALO item or released text-v1 tau2 trial with Dara Worker."""
import argparse
import asyncio
import os
from pathlib import Path

from . import interactive_generate, paper_deepseek


def arguments(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("dataset", choices=("pare", "halo", "tau2"))
    parser.add_argument("--case", required=True)
    parser.add_argument("--root", type=Path, required=True, help="Dara-Benchmarks root")
    parser.add_argument("--out", type=Path, required=True, help="fresh run directory")
    parser.add_argument("--native-python", type=Path, required=True)
    parser.add_argument("--resume-from", type=Path, help="HALO only, interrupted run with a verified reply journal")
    parser.add_argument("--domain", help="tau2 only, released domain (default retail)")
    parser.add_argument("--language", help="tau2 only, released language (default en)")
    parser.add_argument("--run", dest="pare_run_number", type=int, choices=range(1, 5))
    parser.add_argument("--max-calls", type=int, required=True, help="transport guard only, includes all roles")
    args = parser.parse_args(argv)
    if args.resume_from is not None and args.dataset != "halo":
        parser.error("--resume-from applies only to HALO")
    if (args.language or args.domain) and args.dataset != "tau2":
        parser.error("--domain and --language apply only to tau2")
    if (args.dataset == "pare") != (args.pare_run_number is not None):
        parser.error("supply --run 1..4 only for PARE")
    if (args.out.resolve().is_relative_to(args.root.resolve()) or not args.native_python.is_file()
            or not (args.root / "official" / args.dataset).is_dir()):
        parser.error("check source directory, isolated output and native interpreter")
    args.official = True
    args.repeat = 1
    args.max_steps = 200 if args.dataset == "tau2" else 10
    args.pare_execute_iterations = 10
    args.language, args.domain = args.language or "en", args.domain or "retail"
    return args


if __name__ == "__main__":
    os.environ["DARA_EVAL_FORMAL_KEY_ENV"] = paper_deepseek.KEY
    raise SystemExit(0 if asyncio.run(interactive_generate.execute(arguments())) else 1)
