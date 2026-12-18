"""Operator-only smoke check. Recalculate a generated cross-sheet SUM in a disposable container."""
import argparse
import json
from pathlib import Path
import re
import subprocess

CHECK = """
from decimal import Decimal
from io import BytesIO
import json
import re
import sys
import xml.etree.ElementTree as ET
from zipfile import ZipFile

with ZipFile(BytesIO(sys.stdin.buffer.read())) as book:
    source, check = [ET.fromstring(book.read(f'xl/worksheets/sheet{i}.xml')) for i in (1, 2)]
cell = check.find(".//{*}c[@r='A1']")
formula = cell.findtext("{*}f")
if not re.fullmatch(r"SUM\\(PPA![A-Z]+[0-9]+(?:,PPA![A-Z]+[0-9]+)+\\)", formula):
    raise ValueError("unexpected formula")
refs = re.findall(r"!([A-Z]+[0-9]+)", formula)
total = sum(Decimal(source.findtext(f".//{{*}}c[@r='{ref}']/{{*}}v")) for ref in refs)
if total != Decimal(cell.findtext("{*}v")):
    raise ValueError("recalculation mismatch")
print(json.dumps({"terms":len(refs), "sum":str(total), "matches_cache":True}))
"""


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--image", required=True, help="approved local Python image ID")
    parser.add_argument("run", type=Path)
    args = parser.parse_args()
    if not re.fullmatch("sha256:[0-9a-f]{64}", args.image):
        parser.error("use a local image digest")
    data = (args.run / "sheet" / "recalculated.xlsx").read_bytes()
    if len(data) > 8_000_000:
        raise ValueError("oversized workbook")
    output = subprocess.check_output([
        "docker", "run", "--rm", "--pull=never", "-i", "--network", "none", "--read-only",
        "--cap-drop", "ALL", "--security-opt=no-new-privileges", "--pids-limit", "40",
        "--memory", "384m", "--cpus", "1", "--user", "65534:65534",
        "--entrypoint", "python", args.image, "-I", "-B", "-c", CHECK,
    ], input=data, timeout=30)
    print(json.dumps({"image": args.image, "run": args.run.name, **json.loads(output)}))


if __name__ == "__main__":
    main()
