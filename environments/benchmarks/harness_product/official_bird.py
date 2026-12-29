"""Pinned BIRD-Interact Lite bootstrap. Keep the official test bundle outside solver inputs."""
import argparse
from contextlib import redirect_stderr, redirect_stdout
import hashlib
import io
import json
import os
from pathlib import Path
import re
import subprocess
from tempfile import TemporaryDirectory
from uuid import uuid4
from zipfile import ZipFile

SOURCE = "c330390491a671cc810380961dde3f9d31832f42a41299520311432abcd0ca1a"
DUMPS = "fb1aa1f4108284e5d3af8d72b8e25c36b028832d3c525d500f9a4299e6370b44"
PUBLIC = "d155fa0855bc1885f77df2fcc357d3056e10426cd6093c0042aa99d79067af08"
SAMPLE = ("alien", "archeology", "cross_db")
IMAGE = "postgres:14.12"
IMAGE_SHA = "sha256:f055b09e632d40c562d80e1078c21362d720d3c8c040f65edf6cb609229f09d3"


def pinned(path, expected):
    with path.open("rb") as f:
        if hashlib.file_digest(f, "sha256").hexdigest() != expected:
            raise ValueError("BIRD-Interact version mismatch")
    return path


def records(path):
    rows = {}
    for line in path.read_bytes().splitlines():
        if not line.strip():
            continue
        row = json.loads(line)
        key = row["instance_id"]
        if not key or key in rows:
            raise ValueError("missing or duplicate task identifier")
        rows[key] = row
    return rows


def verify_tests(public, private):
    def code(value):
        snippets = value if isinstance(value, list) else [value]
        return bool(snippets) and all(isinstance(v, str) and v.strip() for v in snippets)

    if public.keys() != private.keys():
        raise ValueError("Lite public and private task sets differ")
    for key, task in public.items():
        tests = private[key]
        blocks = [(task, tests)]
        if task.get("follow_up"):
            blocks.append((task["follow_up"], tests.get("follow_up")))
        for visible, block in blocks:
            if not isinstance(block, dict) or not code(block.get("sol_sql")):
                raise ValueError("private SQL or executable tests missing")
            # The upstream Query route uses execution equivalence. Management tasks need state tests.
            if visible.get("category") == "Query" and block.get("test_cases") == []:
                continue
            if not code(block.get("test_cases")):
                raise ValueError("private executable tests missing")


def combine(root, gt, target):
    """Use the archived script only after checking IDs. Never give this path to the solver."""
    public = pinned(root / "hf/bird_interact_data.jsonl", PUBLIC)
    if target.resolve().is_relative_to(root.resolve()) or target.exists() or target.is_symlink():
        raise ValueError("choose a fresh private destination outside the public dataset")
    original = records(public)
    verify_tests(original, records(gt))
    with ZipFile(pinned(root / "source.zip", SOURCE)) as z:
        code = z.read("BIRD-Interact-main/combine_public_with_gt.py")
    scope = {"__name__": "bird_merge"}
    exec(compile(code, "combine_public_with_gt.py", "exec"), scope)
    with TemporaryDirectory() as folder:
        tmp = Path(folder) / "merged.jsonl"
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            scope["combine_public_with_gt"](public, gt, tmp)
        verify_tests(original, records(tmp))
        with target.open("xb") as output:
            output.write(tmp.read_bytes())
    return len(original)


# No port, external access, credentials or writable host volume. The init script and SQL are pinned.
_PREFIX = """
set -euo pipefail
export PGHOST=/tmp PGUSER=root LC_ALL=C.UTF-8
initdb -D /tmp/data -U root -E UTF8 >/dev/null
pg_ctl -D /tmp/data -l /tmp/server.log -o "-k /tmp -c listen_addresses='' -c max_prepared_transactions=100" -w start
createdb root
test "$(psql -XAtc 'SHOW server_version_num')" = 140012
bash /docker-entrypoint-initdb.d/init-databases_postgresql.sh > /tmp/import.log 2>&1
if grep -Ei 'error:|fatal:|warning: folder|errors occurred' /tmp/import.log; then exit 1; fi
"""
_CHECK = r"""
counts() {
    psql -XAt -v ON_ERROR_STOP=1 -d "$1" <<'END'
SELECT format('SELECT %L, count(*) FROM %I.%I',tablename,schemaname,tablename)
FROM pg_tables WHERE schemaname='public' ORDER BY tablename
\gexec
END
}
for db in $DATABASES; do
    counts "$db" > /tmp/before
    counts "$db"_template > /tmp/template
    cmp /tmp/before /tmp/template
    case "$db" in
        alien|archeology|cross_db)
            psql -Xq -v ON_ERROR_STOP=1 -d "$db" -c 'CREATE TABLE reset_check(id integer)'
            dropdb "$db"
            createdb "$db" --template="$db"_template
            counts "$db" > /tmp/after
            cmp /tmp/before /tmp/after ;;
    esac
    sed "s/^/COUNT|$db|/" /tmp/before
done
"""


def database_check(root, *, all_databases=False):
    docker = ["wsl.exe", "-d", "Ubuntu-22.04", "--exec", "docker"] if os.name == "nt" else ["docker"]
    name = "dara-bird-" + uuid4().hex
    with TemporaryDirectory() as tmp:
        folder = Path(tmp)
        script = "init-databases_postgresql.sh"
        with ZipFile(pinned(root / "source.zip", SOURCE)) as z:
            body = z.read("BIRD-Interact-main/env/" + script).decode()
        mapping = dict(re.findall(r'\["(\w+)_template"\]="([\w ]+)"', body))
        if len(mapping) != 18:
            raise ValueError("unexpected database map")
        # Limit setup to the sample by filtering the upstream database list, never the SQL.
        if not all_databases:
            for db in set(mapping) - set(SAMPLE):
                body = body.replace(f'["{db}_template"]="{mapping.pop(db)}"', "")
        (folder / script).write_bytes(body.encode())
        with ZipFile(pinned(root / "livesqlbench-base-lite-dumps.zip", DUMPS)) as z:
            for db, names in mapping.items():
                sub = db + "_template"
                dest = folder / "postgre_table_dumps" / sub
                dest.mkdir(parents=True)
                for table in names.split():
                    file = table + ".sql"
                    (dest / file).write_bytes(z.read(f"livesqlbench-base-lite-dumps/{sub}/{file}"))
        folder.chmod(0o755)
        source = ("/mnt/" + folder.drive[0].lower() + folder.as_posix()[2:] if os.name == "nt" else str(folder))
        cmd = docker + ["run", "--name", name, "--rm", "--pull=never", "--network=none", "--read-only",
                        "--cap-drop=ALL", "--user=postgres", "--security-opt=no-new-privileges",
                        "--pids-limit=128", "--cpus=2", "--memory=3g", "--tmpfs=/tmp:rw,noexec,size=2g",
                        "--mount", f"type=bind,src={source},dst=/docker-entrypoint-initdb.d,readonly",
                        "--env", "DATABASES=" + " ".join(mapping), "--entrypoint=/bin/bash", IMAGE + "@" + IMAGE_SHA,
                        "-c", _PREFIX + _CHECK]
        try:
            run = subprocess.run(cmd, capture_output=True, timeout=2400 if all_databases else 600)
        except subprocess.TimeoutExpired:
            subprocess.run(docker + ["rm", "-f", name], capture_output=True, timeout=20)
            raise
        if run.returncode:
            raise RuntimeError((run.stdout + run.stderr).decode(errors="replace")[-1500:])
        tables = {db: {} for db in mapping}
        for line in run.stdout.decode().splitlines():
            if line.startswith("COUNT|"):
                _, db, table, count = line.split("|")
                tables[db][table] = int(count)
        for db, counts in tables.items():
            if set(counts) != set(mapping[db].split()) or not sum(counts.values()):
                raise ValueError(f"database table inventory mismatch for {db}: {len(counts)}")
        return {"postgres": IMAGE, "image_sha": IMAGE_SHA, "tables": tables, "reset_verified": SAMPLE, "network": "none",
                "source": SOURCE, "dumps": DUMPS, "native_scores": None}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", required=True, type=Path)
    parser.add_argument("--receipt", required=True, type=Path)
    parser.add_argument("--gt", type=Path)
    parser.add_argument("--private-output", type=Path)
    parser.add_argument("--all-databases", action="store_true")
    args = parser.parse_args()
    if bool(args.gt) != bool(args.private_output):
        parser.error("use --gt together with --private-output")
    result = database_check(args.root, all_databases=args.all_databases)
    result["merged"] = combine(args.root, args.gt, args.private_output) if args.gt else None
    with args.receipt.open("x", encoding="utf8") as stream:
        json.dump(result, stream, indent=2)
