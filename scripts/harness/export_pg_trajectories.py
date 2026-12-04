"""Export one redacted scope from PostgreSQL and its local ArtifactStore."""

import argparse
import asyncio
import json
from dataclasses import replace
import os
from pathlib import Path

from export_trajectories import secrets
from harness.app import build_system
from harness.config import HarnessConfig
from harness.runtime.models import ScriptedModelAdapter
from harness.storage.postgres import PgRepositories
from harness.trace_export import TraceExporter, TraceMetadata


async def export(args):
    repos = PgRepositories.from_dsn(args.dsn)
    try:
        await repos.check_ready()
        config = replace(HarnessConfig.from_env(), database_dsn=args.dsn, artifact_root=args.artifact_root,
                         policy_file=args.policy)
        system = build_system(config, ScriptedModelAdapter(), repos=repos)
        exporter = TraceExporter(repos, system.artifacts, secret_values=secrets(), delivery=system.delivery)
        counts = await exporter.export_scope(args.scope, args.out, TraceMetadata(
            user_kind=args.user_kind, model_kind=args.model_kind, provider=args.provider,
            model=args.model, cost_usd=args.cost_usd,
        ))
        print(json.dumps(counts, sort_keys=True))
        return int(counts["missing"] > 0 or counts["corrupt"] > 0)
    finally:
        await repos.close()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scope", required=True)
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--delete", action="store_true", help="delete this scope's export instead of reading PostgreSQL")
    parser.add_argument("--dsn", default=os.getenv("DARAOS_HARNESS_DATABASE_DSN"))
    parser.add_argument("--artifact-root", type=Path)
    parser.add_argument("--policy", type=Path, default=os.getenv("DARAOS_HARNESS_POLICY_FILE"))
    parser.add_argument("--user-kind", choices=("simulated", "real"), default="real")
    parser.add_argument("--model-kind", choices=("scripted", "real"), default="real")
    parser.add_argument("--provider", default="unknown")
    parser.add_argument("--model", default="unknown")
    parser.add_argument("--cost-usd", type=float)
    args = parser.parse_args(argv)
    if args.delete:
        print(json.dumps({"deleted": TraceExporter.delete_scope(args.scope, args.out)}))
        return 0
    if not args.dsn or args.artifact_root is None or args.policy is None:
        parser.error("export requires --dsn, --artifact-root and the current --policy (or DARAOS_HARNESS_POLICY_FILE)")
    return asyncio.run(export(args))


if __name__ == "__main__":
    raise SystemExit(main())
