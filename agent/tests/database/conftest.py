"""Database entry-point tests reuse the Postgres fixtures."""

from tests.adapters.postgres.conftest import pg_pool, pg_schema  # noqa: F401 (db fixtures)
