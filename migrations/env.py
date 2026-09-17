"""Alembic environment for the eventlex schema.

The database URL is taken from ``DATABASE_URL`` (``postgresql://user:pass@host:5432/db``); the
``postgresql://`` scheme is rewritten to the psycopg driver automatically. ``alembic upgrade head
--sql`` prints the DDL instead of applying it, for teams that review migrations before running them.

Each migration runs in its own transaction and is committed explicitly. Do not issue statements on
the connection before ``context.configure`` without committing them: with SQLAlchemy 2.x
"autobegin", an uncommitted preparatory statement would wrap the whole run in a transaction that is
rolled back when the connection closes — every migration would report success and none would land.
"""

from __future__ import annotations

import os

from alembic import context
from sqlalchemy import create_engine, pool, text


def database_url() -> str:
    url = os.environ.get("DATABASE_URL")
    if not url:
        raise RuntimeError("DATABASE_URL is not set")
    if url.startswith("postgresql://"):
        url = "postgresql+psycopg://" + url[len("postgresql://") :]
    elif url.startswith("postgres://"):
        url = "postgresql+psycopg://" + url[len("postgres://") :]
    return url


def run_migrations_offline() -> None:
    context.configure(url=database_url(), literal_binds=True, dialect_opts={"paramstyle": "named"})
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    engine = create_engine(database_url(), poolclass=pool.NullPool)
    with engine.connect() as connection:
        connection.execute(text("SET statement_timeout = 0"))
        connection.commit()  # close the autobegun transaction before Alembic opens its own
        context.configure(connection=connection, target_metadata=None, transaction_per_migration=True)
        with context.begin_transaction():
            context.run_migrations()
        connection.commit()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
