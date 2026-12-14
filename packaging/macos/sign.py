"""Sign the relocated native dependencies before sealing the outer application."""
from pathlib import Path
import subprocess
import sys

for entry in Path(sys.argv[1]).rglob("*"):
    if entry.is_symlink() or not entry.is_file():
        continue
    with entry.open("rb") as stream:
        if stream.read(4).hex() not in {"cffaedfe", "cafebabe", "cafebabf"}:
            continue
    subprocess.run(["codesign", "--force", "--sign", "-", "--timestamp=none", entry], check=True)
