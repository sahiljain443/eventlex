"""Postgres connection helper — one asyncpg pool per process, built from ``DATABASE_URL``.

Configuration (environment):

- ``DATABASE_URL``            ``postgresql://user:password@host:5432/dbname?sslmode=require``
- ``EVENTLEX_DB_POOL_MIN``    default 1
- ``EVENTLEX_DB_POOL_MAX``    default 5
- ``EVENTLEX_DB_TIMEOUT_S``   per-statement ceiling, default 60

Deployments that keep credentials in a secret manager register a resolver with
:func:`register_dsn_resolver`; it is awaited once per pool build and must return a DSN.
The pool is rebuilt when the running event loop changes, which is what happens in
serverless runtimes that call ``asyncio.run()`` per invocation.
"""

from __future__ import annotations

import asyncio
import os
from collections.abc import Awaitable, Callable
from typing import Any

import asyncpg

from eventlex.logging import get_logger

log = get_logger(__name__)

_pool: asyncpg.Pool | None = None
_pool_loop: asyncio.AbstractEventLoop | None = None
_dsn_resolver: Callable[[], Awaitable[str]] | None = None


def register_dsn_resolver(resolver: Callable[[], Awaitable[str]] | None) -> None:
    """Install (or clear) a coroutine that returns the DSN, e.g. after fetching a secret."""
    global _dsn_resolver
    _dsn_resolver = resolver


async def _resolve_dsn() -> str:
    if _dsn_resolver is not None:
        return await _dsn_resolver()
    dsn = os.environ.get("DATABASE_URL")
    if not dsn:
        raise RuntimeError("DATABASE_URL is not set and no DSN resolver is registered")
    return dsn


def _int_env(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, default))
    except ValueError:
        return default


async def get_pool() -> asyncpg.Pool:
    global _pool, _pool_loop
    current_loop = asyncio.get_running_loop()
    if _pool is not None and _pool_loop is not current_loop:
        try:
            _pool.terminate()
        except Exception as e:  # noqa: BLE001 — a dead pool is what we are replacing
            log.debug("stale pool terminate failed", extra={"error": f"{type(e).__name__}: {e}"})
        _pool = None
        _pool_loop = None
    if _pool is None:
        _pool = await asyncpg.create_pool(
            dsn=await _resolve_dsn(),
            min_size=_int_env("EVENTLEX_DB_POOL_MIN", 1),
            max_size=_int_env("EVENTLEX_DB_POOL_MAX", 5),
            command_timeout=_int_env("EVENTLEX_DB_TIMEOUT_S", 60),
        )
        _pool_loop = current_loop
        log.info("database pool initialized")
    return _pool


async def close_pool() -> None:
    """Close the pool (tests, CLI exit). Safe when called after an earlier event loop closed."""
    global _pool, _pool_loop
    pool, loop = _pool, _pool_loop
    _pool = None
    _pool_loop = None
    if pool is None:
        return
    try:
        current_loop = asyncio.get_running_loop()
    except RuntimeError:
        current_loop = None
    if loop is current_loop and loop is not None and not loop.is_closed():
        await pool.close()
    elif loop is not None and not loop.is_closed():
        pool.terminate()


async def fetch(query: str, *args: Any, timeout: float | None = None) -> list[asyncpg.Record]:  # noqa: ASYNC109
    """``timeout`` overrides the pool's per-statement ceiling for one deliberately heavy read."""
    pool = await get_pool()
    async with pool.acquire() as conn:
        return await conn.fetch(query, *args, timeout=timeout)


async def fetchrow(query: str, *args: Any) -> asyncpg.Record | None:
    pool = await get_pool()
    async with pool.acquire() as conn:
        return await conn.fetchrow(query, *args)


async def fetchval(query: str, *args: Any) -> Any:
    pool = await get_pool()
    async with pool.acquire() as conn:
        return await conn.fetchval(query, *args)


async def execute(query: str, *args: Any) -> str:
    pool = await get_pool()
    async with pool.acquire() as conn:
        return await conn.execute(query, *args)


async def transaction():  # noqa: D401 — returns an acquire() context manager
    """Return a pool ``acquire()`` context manager; open ``conn.transaction()`` inside it."""
    pool = await get_pool()
    return pool.acquire()
