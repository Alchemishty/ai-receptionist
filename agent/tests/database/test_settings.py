"""`DatabaseSettings.from_environment`: local defaults and public-mode safeguards (Plan 3d
Task 1). Public mode must fail loudly rather than connect without verified TLS."""

from __future__ import annotations

from pathlib import Path

import certifi
import pytest

from receptionist.adapters.postgres.pool import PostgresTarget
from receptionist.database.composition import AppEnvironment, DatabaseSettings, SchemaPolicy

CA = certifi.where()
URL = "postgresql://app:pw-secret@db.example:5432/postgres"


def test_local_defaults_migrate_without_tls() -> None:
    """Fails if local development loses its automatic migration or suddenly needs a CA."""
    settings = DatabaseSettings.from_environment({"DATABASE_URL": URL})
    assert settings == DatabaseSettings(
        app_environment=AppEnvironment.LOCAL,
        target=PostgresTarget(URL),
        migration_target=PostgresTarget(URL),
        schema_policy=SchemaPolicy.MIGRATE,
    )


def test_local_without_database_url_is_in_memory() -> None:
    """Fails if text mode can no longer run on in-memory stores without DATABASE_URL."""
    assert DatabaseSettings.from_environment({}) is None
    assert DatabaseSettings.from_environment({"DATABASE_URL": "  "}) is None


def test_public_mode_is_check_only_with_verified_tls() -> None:
    """Fails if a deployed service migrates on startup or connects without the CA."""
    settings = DatabaseSettings.from_environment(
        {
            "APP_ENV": "public_demo",
            "DATABASE_URL": URL,
            "DATABASE_SSL_ROOT_CERT": CA,
            "DB_POOL_MAX_SIZE": "2",
        }
    )
    assert settings is not None
    assert settings.app_environment is AppEnvironment.PUBLIC_DEMO
    assert settings.schema_policy is SchemaPolicy.CHECK
    assert settings.target == PostgresTarget(URL, ssl_root_cert=Path(CA), pool_max_size=2)


def test_migration_url_is_used_only_for_migration() -> None:
    """Fails if MIGRATION_DATABASE_URL replaces the application's session connection, or is
    ignored by the release migration."""
    direct = "postgresql://admin:pw@direct.example:5432/postgres"
    settings = DatabaseSettings.from_environment(
        {"DATABASE_URL": URL, "MIGRATION_DATABASE_URL": direct, "DATABASE_SSL_ROOT_CERT": CA}
    )
    assert settings is not None
    assert settings.target.database_url == URL
    assert settings.migration_target == PostgresTarget(direct, ssl_root_cert=Path(CA))


@pytest.mark.parametrize(
    ("environ", "message"),
    [
        ({"APP_ENV": "public_demo"}, "DATABASE_URL: required when APP_ENV=public_demo"),
        (
            {"APP_ENV": "public_demo", "DATABASE_URL": URL},
            "DATABASE_SSL_ROOT_CERT: required when APP_ENV=public_demo",
        ),
        (
            {
                "APP_ENV": "public_demo",
                "DATABASE_URL": URL + "?sslmode=disable",
                "DATABASE_SSL_ROOT_CERT": CA,
            },
            "DATABASE_URL: sslmode=disable is refused when APP_ENV=public_demo",
        ),
        (
            {
                "APP_ENV": "public_demo",
                "DATABASE_URL": URL,
                "MIGRATION_DATABASE_URL": URL + "?sslmode=disable",
                "DATABASE_SSL_ROOT_CERT": CA,
            },
            "MIGRATION_DATABASE_URL: sslmode=disable is refused when APP_ENV=public_demo",
        ),
        ({"APP_ENV": "production", "DATABASE_URL": URL}, "APP_ENV: expected local or public_demo"),
        (
            {"DATABASE_URL": URL, "DB_POOL_MAX_SIZE": "0"},
            "DB_POOL_MAX_SIZE: expected a positive integer, got '0'",
        ),
        (
            {"DATABASE_URL": URL, "DB_POOL_MAX_SIZE": "two"},
            "DB_POOL_MAX_SIZE: expected a positive integer, got 'two'",
        ),
        (
            {"DATABASE_URL": URL, "DB_POOL_MAX_SIZE": "²"},  # isdigit() but not int()-able
            "DB_POOL_MAX_SIZE: expected a positive integer, got '²'",
        ),
        (
            {"DATABASE_URL": URL, "DATABASE_SSL_ROOT_CERT": "/nonexistent/ca.pem"},
            "DATABASE_SSL_ROOT_CERT: no readable file at /nonexistent/ca.pem",
        ),
        (
            {"DATABASE_URL": "postgresql://u:pa/ss@h/db"},
            "DATABASE_URL isn't a valid postgresql:// URL",
        ),
        (
            {"DATABASE_URL": URL, "MIGRATION_DATABASE_URL": "mysql://u:pw-secret@h/db"},
            "MIGRATION_DATABASE_URL isn't a valid postgresql:// URL",
        ),
    ],
)
def test_bad_or_unsafe_configuration_is_named(environ: dict[str, str], message: str) -> None:
    """Fails if a missing or unsafe database input starts the service (public mode without
    verified TLS, a disabled TLS mode, a bad pool size) or the error doesn't name it."""
    with pytest.raises(ValueError) as raised:
        DatabaseSettings.from_environment(environ)
    assert message in str(raised.value)
    assert "pw-secret" not in str(raised.value)
