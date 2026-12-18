"""Offline operator command. Import unsigned score summaries, never raw run directories."""
import argparse
import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile

from harness.contracts import Actor
from harness.research_evaluation_formal import _document, _read
from harness.research_scores import MAX_REPORT_BYTES, archive_name, report_rows, score_fields


def install(actor, directory, files):
    target = directory / archive_name(actor)
    lock = target.with_suffix(".lock")
    lock.touch(exist_ok=False, mode=0o600)
    try:
        rows = {}
        if os.path.lexists(target):
            report = _document(_read(target, MAX_REPORT_BYTES))
            rows = {r["id"]: r for r in report_rows(actor, report)}
        for file in files:
            doc = _document(_read(file, MAX_REPORT_BYTES))
            if "schema" not in doc:
                items = [doc]
            elif doc["schema"] == "dara.score_bundle.v1" and isinstance(doc.get("rows"), list):
                items = doc["rows"]
            else:
                raise ValueError("expected score.json or an unassigned score bundle")
            for item in items:
                row = score_fields(item)
                if rows.setdefault(row["id"], row) != row:
                    raise ValueError("conflicting scores for one run")
        report = dict(schema="dara.scores.v1", owner=target.stem, rows=list(rows.values()))
        report_rows(actor, report)
        data = json.dumps(report, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode()
        if not rows or len(data) > MAX_REPORT_BYTES:
            raise ValueError("empty or oversized report")
        temp = NamedTemporaryFile(dir=directory, delete=False)
        try:
            with temp:
                temp.write(data)
                temp.flush()
                os.fsync(temp.fileno())
            os.replace(temp.name, target)
        finally:
            Path(temp.name).unlink(missing_ok=True)
        return len(rows)
    finally:
        lock.unlink()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scope", required=True)
    parser.add_argument("--actor", required=True)
    parser.add_argument("summaries", type=Path, nargs="+")
    args = parser.parse_args()
    directory = Path(os.environ.get("DARA_EVAL_SCORE_DIRECTORY", ""))
    if not directory.is_absolute() or not directory.is_dir():
        parser.error("set DARA_EVAL_SCORE_DIRECTORY to an existing private directory")
    try:
        count = install(Actor(scope_id=args.scope, actor_id=args.actor), directory, args.summaries)
    except (ValueError, TypeError, KeyError, RuntimeError, OSError) as exc:
        parser.error(f"unable to import score summaries ({type(exc).__name__})")
    print(f"Stored {count} unsigned result summaries.")


if __name__ == "__main__":
    main()
