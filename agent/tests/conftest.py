"""Shared fixtures. Database tests fail loudly when no test database is configured."""

import os

import pytest


@pytest.fixture(scope="session")
def database_url() -> str:
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        raise RuntimeError("TEST_DATABASE_URL is not set; start db/docker-compose.test.yml")
    return url
