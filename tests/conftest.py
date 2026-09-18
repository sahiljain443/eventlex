"""Shared fixtures.

Unit tests never need a database. Tests that exercise real SQL take the ``pg_dsn`` fixture, which
skips them unless ``DATABASE_URL`` points at a Postgres with the eventlex schema applied (CI provides
one; locally run ``eventlex db upgrade`` first).
"""

from __future__ import annotations

import os

import pytest


@pytest.fixture
def pg_dsn() -> str:
    dsn = os.environ.get("DATABASE_URL")
    if not dsn:
        pytest.skip("DATABASE_URL not set; integration test skipped")
    return dsn
