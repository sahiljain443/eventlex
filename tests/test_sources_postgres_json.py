"""Postgres JSON adapter: expression documents (pure) and an end-to-end integration test."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import asyncpg
import pytest

from eventlex.sources import Asset, SourceConfigError
from eventlex.sources.postgres_json import PostgresJsonAdapter, _path_sql


def test_expressions_are_json_documents() -> None:
    a = PostgresJsonAdapter("postgresql://x@localhost/x", table="demo.events")
    assert json.loads(a.shape_expr("data.type", "s")) == {"eq": ["data.type", "s"]}
    assert json.loads(a.exists_expr("client.ip")) == {"exists": "client.ip"}
    assert json.loads(a.family_expr("f1")) == {"family": "f1"}
    combined = json.loads(a.and_expr(a.family_expr("f1"), None, a.shape_expr("a", "b")))
    assert combined == {"and": [{"family": "f1"}, {"eq": ["a", "b"]}]}
    disj = a.or_expr(a.shape_expr("a", "b"), a.shape_expr("a", "c"))
    assert json.loads(disj) == {"or": [{"eq": ["a", "b"]}, {"eq": ["a", "c"]}]}
    assert a.compared_values(disj, "a") == ["b", "c"]
    assert a.shape_expr("arr[].x", "v") is None
    assert a.shape_expr("data.type", 'x" OR 1=1') is None
    assert _path_sql("a.b") == "raw #>> '{a,b}'" and _path_sql("a b") is None


def test_where_translation_uses_bound_parameters() -> None:
    a = PostgresJsonAdapter("postgresql://x@localhost/x")
    args: list = []
    where = a._where(
        a.and_expr(a.family_expr("f1"), a.shape_expr("data.type", "s"), a.exists_expr("client.ip")), args
    )
    assert where == "(family = $1 AND (raw #>> '{data,type}') = $2 AND (raw #>> '{client,ip}') IS NOT NULL)"
    assert args == ["f1", "s"]


def test_invalid_table_name_is_rejected() -> None:
    with pytest.raises(SourceConfigError):
        PostgresJsonAdapter("postgresql://x@localhost/x", table="demo.events; drop table x")


async def test_integration_roundtrip(pg_dsn: str) -> None:
    conn = await asyncpg.connect(pg_dsn)
    try:
        await conn.execute(
            """
            CREATE SCHEMA IF NOT EXISTS test_pgjson;
            DROP TABLE IF EXISTS test_pgjson.events;
            CREATE TABLE test_pgjson.events (event_id BIGSERIAL PRIMARY KEY, source_name TEXT NOT NULL,
                family TEXT, event_time TIMESTAMPTZ NOT NULL, raw JSONB NOT NULL);
            """
        )
        now = datetime.now(UTC)
        rows = [
            (
                "s1",
                "fam",
                now - timedelta(minutes=i),
                json.dumps({"t": "a" if i % 3 else "b", "u": {"id": f"u{i % 4}"}}),
            )
            for i in range(30)
        ]
        await conn.executemany(
            "INSERT INTO test_pgjson.events (source_name, family, event_time, raw) VALUES ($1,$2,$3,$4::jsonb)",
            rows,
        )
    finally:
        await conn.close()
    a = PostgresJsonAdapter(pg_dsn, table="test_pgjson.events")
    asset = Asset("postgres_json:s1", "postgres_json", "s1", selector="s1", family_key="family")
    census = a.census(24)
    assert census[0].asset_id == "postgres_json:s1" and census[0].count == 30
    assert a.shape_counts(asset, a.family_expr("fam"), "t") == [("a", 20), ("b", 10)]
    assert a.count(asset, a.shape_expr("t", "b"), 24) == 10
    assert a.value_counts(asset, "t", ["a", "b", "zzz"], 24) == {"a": 20, "b": 10}
    assert a.field_presence(asset, a.family_expr("fam"), ["u.id", "nope"], 100) == {"u.id": 1.0, "nope": 0.0}
    events, label = a.sample_stratified(asset, "", 2, buckets=3, window_h=1)
    assert label == "stratified_3x2" and 1 <= len(events) <= 6
