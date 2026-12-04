"""Check PostgreSQL connection capacity and rehearse a quiesced Harness backup.

The portable pg_dump/pg_restore clients run in a locally available postgres:16
image on the Linux database host. Supply DSNs through the environment.
"""
import argparse
import asyncio
from dataclasses import asdict, dataclass
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess

from sqlalchemy import func, inspect, select, text, update
from sqlalchemy.engine import make_url

from harness.config import HarnessConfig
from harness.personal.analysis_types import VERSION_SOURCE
from harness.storage import schema
from harness.storage.postgres import PgRepositories


@dataclass(frozen=True)
class ConnectionBudget:
    required: int
    available: int


async def connection_budget(dsn, config, processes, *, extra_reserved=0):
    if len(processes) != 4 or min(processes) < 0 or sum(processes) == 0 or extra_reserved < 0:
        raise ValueError("give four non-negative process counts and a non-negative reserve")
    pg = PgRepositories.from_dsn(dsn, pool_size=1, max_overflow=0)
    try:
        async with pg.engine.connect() as conn:
            available = (await conn.execute(text("""
                SELECT current_setting('max_connections')::integer -
                       current_setting('superuser_reserved_connections')::integer -
                       COALESCE(current_setting('reserved_connections', true)::integer, 0)
            """))).scalar_one() - extra_reserved
    finally:
        await pg.close()
    return ConnectionBudget((config.db_pool_size + config.db_max_overflow) * sum(processes), available)


def _pg_cli(dsn, program, *flags, **streams):
    url = make_url(dsn)
    subprocess.run(
        ["docker", "run", "--rm", "--pull=never", "--network", "host", "-i", "-e", "PGPASSWORD",
         "postgres:16", program, "--host", url.host or "127.0.0.1", "--port", str(url.port or 5432),
         "--username", url.username, "--dbname", url.database, *flags],
        env=os.environ | {"PGPASSWORD": url.password or ""}, check=True, timeout=120, **streams,
    )


def _inventory(root):
    files = {}
    for file in sorted(root.rglob("*")):
        if file.is_symlink():
            raise ValueError("backup roots must contain regular files and directories")
        if file.is_file():
            with file.open("rb") as stream:
                files[file.relative_to(root).as_posix()] = hashlib.file_digest(stream, "sha256").hexdigest()
    return files


def capture(dsn, bundle, artifacts, versions):
    """Capture a backup with the API, Scheduler and both worker lanes stopped."""
    bundle = bundle.resolve()
    roots = {"artifacts": artifacts.resolve(strict=True), "versions": versions.resolve(strict=True)}
    if any(bundle.is_relative_to(root) for root in roots.values()):
        raise ValueError("the backup destination must be outside the source roots")
    bundle.mkdir(parents=True, exist_ok=False)
    for name, root in roots.items():
        inventory = _inventory(root)
        shutil.copytree(root, bundle / name)
        if _inventory(bundle / name) != inventory:
            raise ValueError(f"{name} changed during backup")
    with (bundle / "database.dump").open("xb") as stream:
        _pg_cli(dsn, "pg_dump", "--format=custom", "--no-owner", "--no-acl", stdout=stream)
    (bundle / "manifest.json").write_text(json.dumps({
        "roots": {name: str(root) for name, root in roots.items()}, "sha256": _inventory(bundle)
    }, indent=2) + "\n", encoding="utf-8")


def _move_paths(value, source, destination):
    """Change only stored absolute paths rooted in the old frozen version directory."""
    if isinstance(value, str) and value.startswith(source + os.sep):
        return destination + value[len(source):]
    if isinstance(value, list):
        return [_move_paths(entry, source, destination) for entry in value]
    if isinstance(value, dict):
        return {key: _move_paths(entry, source, destination) for key, entry in value.items()}
    return value


async def _rebase(conn, manifest, artifacts, versions):
    moved = {}
    original = Path(manifest["roots"]["artifacts"]).as_uri() + "/"
    files = schema.artifacts
    uri = files.c.uri
    new_prefix = artifacts.as_uri() + "/"
    moved["artifacts"] = (await conn.execute(update(files).where(uri.startswith(original, autoescape=True)).values(
        uri=new_prefix + func.substr(uri, len(original) + 1)))).rowcount
    old_versions, new_versions = manifest["roots"]["versions"], str(versions)
    events = schema.events
    moved["versions"] = 0
    rows = (await conn.execute(select(events.c.id, events.c.payload).where(events.c.source == VERSION_SOURCE))).all()
    for event_id, payload in rows:
        snapshot = _move_paths(payload, old_versions, new_versions)
        if snapshot != payload:
            await conn.execute(update(events).where(events.c.id == event_id).values(payload=snapshot))
            moved["versions"] += 1
    for table in (schema.subscription_events, schema.inbox_items):
        keys = tuple(table.primary_key.columns)
        for row in (await conn.execute(select(*keys, table.c.body))).all():
            body = row[-1]
            snapshot = _move_paths(body, old_versions, new_versions)
            if snapshot != body:
                await conn.execute(update(table).where(*(column == value for column, value in zip(keys, row)))
                                   .values(body=snapshot))
    return moved


async def restore(dsn, bundle, artifacts, versions):
    """Restore into an empty database and new physical roots."""
    bundle, artifacts, versions = (path.resolve() for path in (bundle, artifacts, versions))
    manifest = json.loads((bundle / "manifest.json").read_text(encoding="utf-8"))
    inventory = _inventory(bundle)
    inventory.pop("manifest.json")
    if inventory != manifest["sha256"]:
        raise ValueError("backup manifest checksum mismatch")
    original_roots = {Path(root) for root in manifest["roots"].values()}
    targets = (artifacts, versions)
    if (any(target.exists() or target in original_roots or target.is_relative_to(bundle) for target in targets)
            or artifacts.is_relative_to(versions) or versions.is_relative_to(artifacts)):
        raise ValueError("restore requires two separate, new directories")
    pg = PgRepositories.from_dsn(dsn, pool_size=1, max_overflow=0)
    try:
        async with pg.engine.connect() as conn:
            tables = await conn.run_sync(lambda sync: inspect(sync).get_table_names(schema="public"))
        if tables:
            raise ValueError("restore requires an empty PostgreSQL database")
        for name, target in zip(("artifacts", "versions"), targets, strict=True):
            shutil.copytree(bundle / name, target)
            expected = {file.removeprefix(f"{name}/"): digest for file, digest in manifest["sha256"].items()
                        if file.startswith(f"{name}/")}
            if _inventory(target) != expected:
                raise ValueError(f"{name} restore checksum mismatch")
        with (bundle / "database.dump").open("rb") as stream:
            await asyncio.to_thread(_pg_cli, dsn, "pg_restore", "--single-transaction", "--exit-on-error",
                                    "--no-owner", "--no-acl", stdin=stream)
        async with pg.engine.begin() as conn:
            return await _rebase(conn, manifest, artifacts, versions)
    finally:
        await pg.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    budget = commands.add_parser("pool")
    budget.add_argument("--processes", nargs=4, type=int, default=(1, 1, 1, 1),
                        metavar=("API", "SCHEDULER", "FG", "BG"))
    budget.add_argument("--extra-reserved", type=int, default=0)
    for command in ("backup", "restore"):
        operation = commands.add_parser(command)
        operation.add_argument("--bundle", required=True, type=Path)
        operation.add_argument("--artifacts", required=True, type=Path)
        operation.add_argument("--versions", required=True, type=Path)
    args = parser.parse_args()
    dsn = os.environ.get("DARAOS_HARNESS_DATABASE_DSN")
    if not dsn:
        parser.error("DARAOS_HARNESS_DATABASE_DSN is required")
    if args.command == "pool":
        result = asyncio.run(connection_budget(dsn, HarnessConfig.from_env(), args.processes,
                                               extra_reserved=args.extra_reserved))
        print(json.dumps(asdict(result), sort_keys=True))
        return int(result.required > result.available)
    if args.command == "backup":
        capture(dsn, args.bundle, args.artifacts, args.versions)
    else:
        print(json.dumps(asyncio.run(restore(dsn, args.bundle, args.artifacts, args.versions)), sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
