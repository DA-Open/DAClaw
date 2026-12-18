"""Inspect DAComp 061 download coverage and the daily product size gate."""
from argparse import ArgumentParser
from hashlib import file_digest
import json
from pathlib import Path
import re

from harness.dialogue_attachments import TABLE_LIMIT


BLOCK = 8 * 1024 * 1024


def inspect(root):
    manifest, = json.loads((root / "hf.json").read_bytes())
    size, expected_sha = manifest["size"], manifest["lfs"]["oid"]
    if (manifest["path"] != "dacomp-061/dacomp-061.sqlite" or size != manifest["lfs"]["size"] or
            type(size) is not int or size <= 0 or not isinstance(expected_sha, str) or
            not re.fullmatch(r"[0-9a-f]{64}", expected_sha)):
        raise ValueError("unexpected DAComp 061 upstream manifest")
    complete = root / "dacomp-061.sqlite"
    complete_size = complete.stat().st_size if complete.is_file() else 0
    whole_hash = None
    if complete_size == size:
        with complete.open("rb") as handle:
            whole_hash = file_digest(handle, "sha256").hexdigest()
    by_length, short, missing = [], [], []
    for start in range(0, size, BLOCK):
        expected = min(BLOCK, size - start)
        path = root / f"chunk-{start:010d}.bin"
        if not path.is_file():
            missing.append(start)
        elif path.stat().st_size == expected:
            by_length.append({"offset": start, "bytes": expected})
        else:
            short.append({"offset": start, "observed_bytes": path.stat().st_size, "expected_bytes": expected})
    partial = root / "dacomp-061.sqlite.part"
    return {"database": "dacomp-061", "expected_bytes": size, "expected_sha256": expected_sha,
            "complete_file_bytes": complete_size, "complete_sha256": whole_hash, "download_verified": whole_hash == expected_sha,
            "separate_partial_bytes": partial.stat().st_size if partial.is_file() else 0,
            "range_bytes": BLOCK, "ranges_expected": len(range(0, size, BLOCK)),
            "ranges_matching_length": len(by_length), "bytes_in_length_matched_ranges": sum(item["bytes"] for item in by_length),
            "ranges_with_wrong_length": short, "missing_range_offsets": missing,
            "daily_upload_limit_bytes": TABLE_LIMIT, "daily_upload_fits": size <= TABLE_LIMIT}


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--data", type=Path, required=True, help="Dara-Benchmarks root containing official/")
    parser.add_argument("--output", type=Path, required=True, help="new JSON receipt path")
    args = parser.parse_args()
    result = inspect(args.data / "official/dacomp-da/dacomp-061")
    with args.output.open("x", encoding="utf-8") as handle:
        json.dump(result, handle, indent=2)
    print(json.dumps({key: result[key] for key in ("expected_bytes", "download_verified", "ranges_expected",
                                                   "ranges_matching_length", "daily_upload_fits")}, indent=2))


if __name__ == "__main__":
    main()
