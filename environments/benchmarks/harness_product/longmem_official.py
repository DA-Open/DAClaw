"""LongMemEval-V2 plugin entry. Run from the pinned upstream source environment."""
import argparse
from contextlib import contextmanager
import sys
from .longmem_archive import RETRIEVALS, register


@contextmanager
def installed(upstream, memory, argv, *, retrieval="tags"):
    if retrieval not in RETRIEVALS:
        raise ValueError("unknown archive retrieval")
    if "dara_archive" in upstream.METHODS or "dara_archive" in memory.MEMORY_TYPES:
        raise RuntimeError("duplicate memory plugin")
    old_config = upstream.build_memory_config
    old_argv = sys.argv

    def build(args, data_root):
        if args.method == "dara_archive":
            params = {"limit": 5}
            if retrieval != "tags":
                params["retrieval"] = retrieval
            return {"memory_type": args.method, "memory_params": params}
        return old_config(args, data_root)

    register(memory)
    try:
        upstream.METHODS.add("dara_archive")
        upstream.build_memory_config = build
        sys.argv = ["evaluation.run_eval", "--method", "dara_archive", *argv]
        yield
    finally:
        sys.argv = old_argv
        upstream.build_memory_config = old_config
        upstream.METHODS.discard("dara_archive")
        memory.MEMORY_TYPES.pop("dara_archive", None)


def main(argv):
    from evaluation import run_eval
    from memory_modules import memory
    parser = argparse.ArgumentParser(add_help=False, allow_abbrev=False)
    parser.add_argument("--archive-retrieval", choices=RETRIEVALS, default="tags")
    opts, argv = parser.parse_known_args(argv)
    if any(x == "--method" or x.startswith("--method=") for x in argv):
        raise ValueError("the plugin selects its own memory method")
    with installed(run_eval, memory, argv, retrieval=opts.archive_retrieval):
        run_eval.main()


if __name__ == "__main__":
    main(sys.argv[1:])
