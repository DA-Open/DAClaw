"""Replace PostgreSQL's build-time absolute dylib references with bundle-relative ones."""
import os
from pathlib import Path
import subprocess
import sys

home = Path(sys.argv[1])
for file in [*home.joinpath("bin").iterdir(), *home.joinpath("lib").glob("*.dylib")]:
    if file.is_symlink() or not file.is_file():
        continue
    with file.open("rb") as stream:
        if stream.read(4).hex() not in {"cffaedfe", "cafebabe", "cafebabf"}:
            continue
    changes = []
    for line in subprocess.check_output(["otool", "-L", file], text=True).splitlines()[1:]:
        target = line.strip().split(" (compatibility version")[0]
        if target.startswith(("/usr/lib/", "/System/Library/", "@")):
            continue
        lib = home / "lib" / Path(target).name
        if not lib.is_file() or Path(target).resolve() != lib.resolve():
            raise RuntimeError(f"Unbundled library for {file.name}: {target}")
        if file.samefile(lib):
            changes.extend(["-id", "@rpath/" + lib.name])
        else:
            changes.extend(["-change", target, "@loader_path/" + os.path.relpath(lib, file.parent)])
    if changes:
        subprocess.run(["install_name_tool", *changes, file], check=True)
