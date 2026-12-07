"""receptionist-migrate: the explicit release migration, or `--check` that the database has
exactly this release's migrations. Services in public mode only check; this command is the
one release step that writes DDL (Plan 3d)."""

from __future__ import annotations

import argparse
import asyncio
import sys
from collections.abc import Sequence

from receptionist.database.composition import DatabaseSettings, check_database, migrate_database


def parser() -> argparse.ArgumentParser:
    result = argparse.ArgumentParser(
        prog="receptionist-migrate",
        description="Apply pending database migrations under the migration lock.",
    )
    result.add_argument(
        "--check",
        action="store_true",
        help="verify the exact migration manifest without changing anything; exit 1 on mismatch",
    )
    return result


async def run(arguments: Sequence[str], settings: DatabaseSettings) -> int:
    """0 on success; 1 (with the reason on stderr) when the schema doesn't match or the
    database can't be reached or migrated."""
    is_check = parser().parse_args(arguments).check
    try:
        if is_check:
            count = await check_database(settings)
            print(f"schema matches this release ({count} migrations)", flush=True)
            return 0
        applied = await migrate_database(settings)
    except (RuntimeError, ValueError) as error:  # SchemaMismatch, pool or CA failures; no DSN
        print(f"receptionist-migrate: {error}", file=sys.stderr, flush=True)
        return 1
    if applied:
        print(f"applied {len(applied)} migration(s): {', '.join(applied)}", flush=True)
    else:
        print("schema already current; nothing applied", flush=True)
    return 0


def main() -> None:
    arguments = sys.argv[1:]
    parser().parse_args(arguments)  # --help and bad flags exit before reading settings
    try:
        settings = DatabaseSettings.from_environment()
    except ValueError as error:
        print(f"receptionist-migrate: {error}", file=sys.stderr, flush=True)
        raise SystemExit(2) from None
    if settings is None:
        print(
            "receptionist-migrate: DATABASE_URL: required for receptionist-migrate",
            file=sys.stderr,
            flush=True,
        )
        raise SystemExit(2)
    raise SystemExit(asyncio.run(run(arguments, settings)))
