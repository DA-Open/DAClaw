"""Pinned PersonaMem-v3 replay. The standalone entry point always runs offline."""
import csv
from hashlib import sha256
from pathlib import Path
import socket
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from zipfile import ZipFile


CODE_SHA = "19ce95c28ff0a69042c22709ae40e3d60df5fa7410f1a297a93a030b067001c8"


def no_network(*_, **__):
    raise RuntimeError("the offline PersonaMem score process cannot reach the network")


def _replay(upstream, backend, replay, result, user_id, judge=None):
    if judge is None:
        socket.socket.connect = no_network
        socket.socket.connect_ex = no_network
        socket.create_connection = no_network
    sys.path.insert(0, upstream)
    from evaluation import inference_utils, run_eval

    with (Path(replay) / user_id / "results.csv").open(encoding="utf-8", newline="") as stream:
        ids = {row["query_id"] for row in csv.DictReader(stream)}
    load = run_eval._load_queries

    def exact_rows(path):
        rows = [row for row in load(path) if row["query_id"] in ids]
        if len(rows) != len(ids) or not rows:
            raise ValueError("scoring requires the exact exported query set")
        return rows

    # The original replay loop requires a client object to stage a saved
    # response. Supply an inert carrier, so it cannot create or call a model.
    run_eval._build_llm_clients = lambda args: (SimpleNamespace(), judge)
    run_eval._load_queries = exact_rows
    # Tokenizer data is immaterial for replayed outputs and may be uncached.
    inference_utils._TIKTOKEN_ENC = False
    sys.argv = ["run_eval", "--user_id", user_id, "--backend_dir", backend, "--run_dir", result,
                "--replay_from", replay, "--mode", "llm_longctx", "--workers", "1",
                "--enable_llm_judge" if judge else "--no-enable_llm_judge"]
    if judge:
        sys.argv += ["--judge_model", judge.model]
    return run_eval.main()


def replay_pinned(upstream, backend, replay, result, user_id, judge=None):
    if not user_id.isdecimal():
        raise ValueError("invalid PersonaMem-v3 user ID")
    archive = Path(upstream).parent / "official-code.zip"
    if archive.stat().st_size > 7_000_000 or sha256(archive.read_bytes()).hexdigest() != CODE_SHA:
        raise ValueError("PersonaMem-v3 code archive fingerprint mismatch")
    with TemporaryDirectory(prefix="dara-personamem3-score-") as temporary, ZipFile(archive) as bundle:
        root = Path(temporary)
        for name in bundle.namelist():
            path = Path(name).parts[1:]
            if not path or not name.endswith(".py"):
                continue
            if path[0] == "evaluation" or path in {
                ("data_preparation", "__init__.py"), ("data_preparation", "utils.py"),
            }:
                destination = root.joinpath(*path)
                if not destination.resolve().is_relative_to(root.resolve()):
                    raise ValueError("unexpected out-of-root upstream module path")
                destination.parent.mkdir(parents=True, exist_ok=True)
                destination.write_bytes(bundle.read(name))
        return _replay(str(root), backend, replay, result, user_id, judge)


def main():
    upstream, backend, replay, result, user_id = sys.argv[1:]
    return replay_pinned(upstream, backend, replay, result, user_id)


if __name__ == "__main__":
    raise SystemExit(main())
