"""Sign Mach-O dependencies and nested Electron bundles from the inside out."""
from pathlib import Path
import subprocess
import sys


def sign(path):
    subprocess.run(["codesign", "--force", "--sign", "-", "--timestamp=none", path], check=True)


app = Path(sys.argv[1])
contents = app / "Contents"
for root in (contents / "Resources/dara/runtime", contents / "Frameworks"):
    for entry in sorted(root.rglob("*"), key=lambda path: -len(path.parts)):
        if entry.is_symlink():
            continue
        if entry.is_dir() and entry.suffix in {".app", ".framework", ".xpc"}:
            sign(entry)
        elif entry.is_file():
            with entry.open("rb") as stream:
                if stream.read(4).hex() in {"cffaedfe", "cafebabe", "cafebabf"}:
                    sign(entry)
sign(app)
