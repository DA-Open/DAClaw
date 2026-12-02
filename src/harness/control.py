"""Operator CLI for deployment-wide pause. Run with the Harness PostgreSQL DSN."""
import argparse
import asyncio

from .config import HarnessConfig
from .contracts import utcnow
from .storage.postgres import PgRepositories
from .storage.runtime_controls import GLOBAL


async def set_pause(paused):
    config = HarnessConfig.from_env()
    if not config.database_dsn:
        raise SystemExit("DARAOS_HARNESS_DATABASE_DSN is required")
    repos = PgRepositories.from_dsn(config.database_dsn, pool_size=1, max_overflow=0)
    try:
        await repos.events.set_pause(GLOBAL, paused, utcnow())
    finally:
        await repos.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("pause", "resume"))
    asyncio.run(set_pause(parser.parse_args().action == "pause"))
