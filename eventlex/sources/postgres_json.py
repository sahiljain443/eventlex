"""Postgres JSON adapter — events stored as JSONB rows, for the demo, tests and small deployments.

Table (created by ``eventlex demo load`` or by you)::

    CREATE TABLE demo.events (
        event_id    BIGSERIAL PRIMARY KEY,
        source_name TEXT NOT NULL,          -- the asset's selector (e.g. 'idp')
        family      TEXT,                   -- optional record family (Splunk's sourcetype analogue)
        event_time  TIMESTAMPTZ NOT NULL,
        raw         JSONB NOT NULL
    );

Configuration (``from_env``): ``EVENTLEX_PGJSON_DATABASE_URL`` (defaults to ``DATABASE_URL``),
``EVENTLEX_PGJSON_TABLE`` (default ``demo.events``).

Expressions are small JSON documents the adapter itself produces and parses —
``{"eq": ["data.type", "s"]}``, ``{"exists": "client.ip"}``, ``{"and": [...]}`` — so callers stay
syntax-agnostic exactly as with the other adapters. Paths are dotted JSON paths into ``raw``.

The adapter opens its own short-lived asyncpg connection per call inside a private event loop so
it is safe to use from the discovery loop's worker threads without touching the main pool.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
from typing import Any

import asyncpg

from eventlex.sources.base import (
    CENSUS_WINDOW_H,
    SAMPLE_WINDOW_H,
    STRATIFIED_BUCKETS,
    Asset,
    BaseAdapter,
    SourceConfigError,
    sample_method_label,
)
from eventlex.sources.safety import safe_field, safe_query_value

_TABLE_RE = re.compile(r"^[a-z_][a-z0-9_]*(\.[a-z_][a-z0-9_]*)?$")


def _path_sql(path: str) -> str | None:
    """``a.b.c`` → ``raw #>> '{a,b,c}'``; array markers are not supported here."""
    if "[]" in path or not safe_field(path):
        return None
    parts = [p for p in path.split(".") if p]
    if not parts or any(not re.match(r"^[A-Za-z0-9_\-]+$", p) for p in parts):
        return None
    return "raw #>> '{" + ",".join(parts) + "}'"


class PostgresJsonAdapter(BaseAdapter):
    key = "postgres_json"
    default_family_key = "family"
    meta_prefixes = ()

    def __init__(self, dsn: str, *, table: str = "demo.events"):
        if not dsn:
            raise SourceConfigError("Postgres JSON adapter needs a DSN")
        if not _TABLE_RE.match(table):
            raise SourceConfigError(f"invalid table name {table!r}")
        self.dsn = dsn
        self.table = table

    @classmethod
    def from_env(cls) -> PostgresJsonAdapter:
        dsn = os.environ.get("EVENTLEX_PGJSON_DATABASE_URL") or os.environ.get("DATABASE_URL")
        if not dsn:
            raise SourceConfigError(
                "Postgres JSON adapter is not configured (EVENTLEX_PGJSON_DATABASE_URL / DATABASE_URL)"
            )
        return cls(dsn, table=os.environ.get("EVENTLEX_PGJSON_TABLE", "demo.events"))

    # ── transport ───────────────────────────────────────────────────────────
    def _run(self, sql: str, *args: Any) -> list[dict[str, Any]]:
        async def go() -> list[dict[str, Any]]:
            conn = await asyncpg.connect(self.dsn)
            try:
                rows = await conn.fetch(sql, *args)
                return [dict(r) for r in rows]
            finally:
                await conn.close()

        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return asyncio.run(go())
        # Called from inside a running loop (a test, an interactive session): hop to a helper thread so
        # the private loop never nests. Production callers already wrap adapters in asyncio.to_thread.
        import concurrent.futures

        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as ex:
            return ex.submit(asyncio.run, go()).result()

    # ── expressions (JSON documents) ────────────────────────────────────────
    def shape_expr(self, field: str, value: str) -> str | None:
        if _path_sql(field) is None or safe_query_value(value) is None:
            return None
        return json.dumps({"eq": [field, str(value)]})

    def exists_expr(self, path: str) -> str | None:
        if _path_sql(path) is None:
            return None
        return json.dumps({"exists": path})

    def family_expr(self, family: str | None) -> str | None:
        if family is None:
            return None
        return json.dumps({"family": str(family)})

    def and_expr(self, *exprs: str | None) -> str:
        parts = [json.loads(e) for e in exprs if e]
        if not parts:
            return ""
        return json.dumps({"and": parts}) if len(parts) > 1 else json.dumps(parts[0])

    def or_expr(self, *exprs: str | None) -> str:
        parts = [json.loads(e) for e in exprs if e]
        if not parts:
            return ""
        return json.dumps({"or": parts}) if len(parts) > 1 else json.dumps(parts[0])

    def compared_values(self, fragment: str, field: str) -> list[str]:
        from eventlex.resolver.fragments import postgres_json_compared_values

        return sorted(postgres_json_compared_values(fragment, field))

    def _where(self, expr: str | None, args: list[Any]) -> str:
        """Translate an expression document into a WHERE fragment with positional params."""
        if not expr:
            return "TRUE"
        node = json.loads(expr)
        return self._node(node, args)

    def _node(self, node: dict[str, Any], args: list[Any]) -> str:
        if "and" in node:
            return "(" + " AND ".join(self._node(n, args) for n in node["and"]) + ")"
        if "or" in node:
            return "(" + " OR ".join(self._node(n, args) for n in node["or"]) + ")"
        if "eq" in node:
            path, value = node["eq"]
            col = _path_sql(path)
            if col is None:
                return "FALSE"
            args.append(str(value))
            return f"({col}) = ${len(args)}"
        if "exists" in node:
            col = _path_sql(node["exists"])
            return "FALSE" if col is None else f"({col}) IS NOT NULL"
        if "family" in node:
            args.append(str(node["family"]))
            return f"family = ${len(args)}"
        return "FALSE"

    def _scope(self, asset: Asset, args: list[Any]) -> str:
        args.append(asset.selector or asset.scope)
        return f"source_name = ${len(args)}"

    # ── inventory + sampling ────────────────────────────────────────────────
    def census(self, window_h: int = CENSUS_WINDOW_H) -> list[Asset]:
        rows = self._run(
            f"SELECT source_name, family, count(*) AS n FROM {self.table} "
            f"WHERE event_time > now() - make_interval(hours => $1) GROUP BY 1, 2",
            int(window_h),
        )
        by_source: dict[str, dict[str, Any]] = {}
        for r in rows:
            entry = by_source.setdefault(r["source_name"], {"count": 0, "families": {}})
            entry["count"] += int(r["n"])
            if r["family"]:
                entry["families"][r["family"]] = entry["families"].get(r["family"], 0) + int(r["n"])
        return [
            Asset(
                asset_id=f"{self.key}:{name}",
                source=self.key,
                scope=name,
                selector=name,
                family_key=self.default_family_key if entry["families"] else None,
                count=entry["count"],
                extra={"families": entry["families"]},
            )
            for name, entry in by_source.items()
        ]

    def _events(self, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        out = []
        for r in rows:
            raw = r["raw"]
            body = json.loads(raw) if isinstance(raw, str) else dict(raw)
            if r.get("family") is not None:
                body.setdefault("family", r["family"])
            out.append(body)
        return out

    def sample(
        self, asset: Asset, expr: str, limit: int, *, window_h: int = SAMPLE_WINDOW_H
    ) -> list[dict[str, Any]]:
        args: list[Any] = []
        where = f"{self._scope(asset, args)} AND {self._where(expr, args)}"
        args.append(int(window_h))
        hours = f"${len(args)}"
        args.append(int(limit))
        return self._events(
            self._run(
                f"SELECT raw, family FROM {self.table} WHERE {where} "
                f"AND event_time > now() - make_interval(hours => {hours}) ORDER BY event_time DESC LIMIT ${len(args)}",
                *args,
            )
        )

    def sample_stratified(
        self,
        asset: Asset,
        expr: str,
        per_bucket: int,
        *,
        buckets: int = STRATIFIED_BUCKETS,
        window_h: int = SAMPLE_WINDOW_H,
    ) -> tuple[list[dict[str, Any]], str]:
        events: list[dict[str, Any]] = []
        step = window_h / buckets
        for i in range(buckets):
            args: list[Any] = []
            where = f"{self._scope(asset, args)} AND {self._where(expr, args)}"
            args.append(window_h - i * step)
            lo = f"${len(args)}"
            args.append(window_h - (i + 1) * step)
            hi = f"${len(args)}"
            args.append(int(per_bucket))
            rows = self._run(
                f"SELECT raw, family FROM {self.table} WHERE {where} "
                f"AND event_time > now() - make_interval(hours => {lo}) "
                f"AND event_time <= now() - make_interval(hours => {hi}) ORDER BY event_time DESC LIMIT ${len(args)}",
                *args,
            )
            events.extend(self._events(rows))
        return events, sample_method_label(buckets, per_bucket)

    # ── probes ──────────────────────────────────────────────────────────────
    def shape_counts(
        self,
        asset: Asset,
        family_expr: str | None,
        field: str,
        limit: int = 20,
        *,
        window_h: int = SAMPLE_WINDOW_H,
    ) -> list[tuple[str, int]] | None:
        col = _path_sql(field)
        if col is None:
            return None
        args: list[Any] = []
        where = f"{self._scope(asset, args)} AND {self._where(family_expr, args)}"
        args.append(int(window_h))
        hours = f"${len(args)}"
        args.append(int(limit))
        rows = self._run(
            f"SELECT ({col}) AS v, count(*) AS n FROM {self.table} WHERE {where} "
            f"AND event_time > now() - make_interval(hours => {hours}) AND ({col}) IS NOT NULL "
            f"GROUP BY 1 ORDER BY 2 DESC LIMIT ${len(args)}",
            *args,
        )
        return [(str(r["v"]), int(r["n"])) for r in rows]

    def count(self, asset: Asset, expr: str, hours: int) -> int | None:
        try:
            args: list[Any] = []
            where = f"{self._scope(asset, args)} AND {self._where(expr, args)}"
            args.append(int(hours))
            rows = self._run(
                f"SELECT count(*) AS n FROM {self.table} WHERE {where} AND event_time > now() - make_interval(hours => ${len(args)})",
                *args,
            )
            return int(rows[0]["n"]) if rows else 0
        except Exception:  # noqa: BLE001 — best-effort probe
            return None

    def value_counts(self, asset: Asset, field: str, values: list[str], hours: int) -> dict[str, int]:
        col = _path_sql(field)
        safe = [v for v in (safe_query_value(x) for x in values) if v]
        if col is None or not safe:
            return {}
        try:
            args: list[Any] = []
            where = self._scope(asset, args)
            args.append(safe)
            vals = f"${len(args)}::text[]"
            args.append(int(hours))
            rows = self._run(
                f"SELECT ({col}) AS v, count(*) AS n FROM {self.table} WHERE {where} AND ({col}) = ANY({vals}) "
                f"AND event_time > now() - make_interval(hours => ${len(args)}) GROUP BY 1",
                *args,
            )
            return {str(r["v"]): int(r["n"]) for r in rows}
        except Exception:  # noqa: BLE001
            return {}

    def field_presence(
        self,
        asset: Asset,
        family_expr: str | None,
        paths: list[str],
        sample: int,
        *,
        window_h: int = SAMPLE_WINDOW_H,
    ) -> dict[str, float]:
        cols = {p: _path_sql(p) for p in paths}
        cols = {p: c for p, c in cols.items() if c}
        if not cols:
            return {}
        try:
            args: list[Any] = []
            where = f"{self._scope(asset, args)} AND {self._where(family_expr, args)}"
            args.append(int(window_h))
            hours = f"${len(args)}"
            args.append(int(sample))
            sums = ", ".join(
                f"sum(CASE WHEN ({c}) IS NOT NULL THEN 1 ELSE 0 END) AS p{i}"
                for i, c in enumerate(cols.values())
            )
            rows = self._run(
                f"SELECT count(*) AS n, {sums} FROM (SELECT raw FROM {self.table} WHERE {where} "
                f"AND event_time > now() - make_interval(hours => {hours}) ORDER BY event_time DESC LIMIT ${len(args)}) s",
                *args,
            )
            if not rows or not rows[0]["n"]:
                return {}
            n = int(rows[0]["n"])
            return {p: round(int(rows[0][f"p{i}"]) / n, 4) for i, p in enumerate(cols)}
        except Exception:  # noqa: BLE001
            return {}
