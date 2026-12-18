"""Boot the relocated Electron bundle twice with a disposable, non-default profile."""
import hashlib
import json
import os
from pathlib import Path
import selectors
import subprocess
import sys
import time

bundle, data = map(Path, sys.argv[1:])
exe = bundle / "Contents/MacOS/DaraOS"
state = data / "runtime"
subprocess.run(["codesign", "--verify", "--deep", "--strict", bundle], check=True)
data.mkdir(mode=0o700)
runtime = bundle / "Contents/Resources/dara/runtime"
for name in ("initdb", "pg_ctl", "postgres"):
    subprocess.run([runtime / "postgresql/bin" / name, "--version"], check=True)
subprocess.run([runtime / "python/bin/python3.13", "-sB", "-c",
                "from scripts.harness import desktop_local_runtime; from lxml import etree; "
                "import duckdb, pyarrow, pandas, asyncpg, scipy"],
               env={"HOME": os.environ["HOME"], "PATH": "/usr/bin:/bin:/usr/sbin:/sbin",
                    "PYTHONPATH": "src:.", "PYTHONUTF8": "1"}, cwd=runtime.parent / "app", check=True)
for iteration in range(2):
    process = subprocess.Popen([exe, "--hidden", "--local-data", data], stdout=subprocess.PIPE,
                               env={**os.environ, "DARAOS_HARNESS_DATABASE_DSN": "not-the-desktop-db"})
    seen = set()
    try:
        with selectors.DefaultSelector() as poll:
            poll.register(process.stdout, selectors.EVENT_READ)
            end = time.monotonic() + 150
            pending = b""
            while not {"bridge_ready", "desktop_page_loaded", "desktop_account_loaded"} <= seen:
                if not poll.select(max(0, end - time.monotonic())):
                    raise TimeoutError(f"Missing desktop startup events, saw {seen}")
                chunk = os.read(process.stdout.fileno(), 65536)
                if not chunk:
                    raise RuntimeError(f"Desktop exited before startup, saw {seen}")
                *lines, pending = (pending + chunk).split(b"\n")
                for line in lines:
                    if not line.startswith(b'{"event":'):
                        continue
                    detail = json.loads(line)
                    event = detail["event"]
                    if event == "managed_runtime_stopped":
                        print("Runtime phase:", detail.get("phase"), flush=True)
                    print(event, flush=True)
                    if event == "desktop_offline":
                        raise RuntimeError("Local runtime unavailable")
                    seen.add(event)
        digest = hashlib.sha256((state / "identity").read_bytes()).digest()
        if iteration:
            assert digest == first
        else:
            first = digest
        assert (state / "postgres/PG_VERSION").read_text().strip() == "16"
    finally:
        if process.poll() is None:
            process.terminate()
            process.wait(timeout=35)
    assert process.returncode == 0
    assert not (state / "postgres/postmaster.pid").exists()
print("Desktop bootstrap, account, database shutdown and restart passed")
