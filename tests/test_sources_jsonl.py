"""Tests for the Local JSONL / NDJSON adapter (eventlex.sources.jsonl)."""

from __future__ import annotations

import gzip
import json
from datetime import UTC, datetime, timedelta

import pytest

from eventlex.sources import Asset, SourceConfigError, configure_from_env, get_adapter, unregister_all
from eventlex.sources.jsonl import JsonlAdapter


def _write_jsonl(path, records):
    with path.open("w", encoding="utf-8") as fh:
        for r in records:
            fh.write(json.dumps(r) + "\n")


def test_jsonl_census_sampling_and_probes(tmp_path) -> None:
    now = datetime.now(UTC)
    okta_rows = [
        {
            "eventType": "user.session.start" if i % 4 else "user.mfa.factor.update",
            "published": (now - timedelta(hours=i)).isoformat().replace("+00:00", "Z"),
            "actor": {"alternateId": f"user{i % 3}@example.com"},
            "client": {"ipAddress": "192.0.2.10"} if i % 2 == 0 else {},
        }
        for i in range(20)
    ]
    _write_jsonl(tmp_path / "idp_okta.jsonl", okta_rows)

    # Also support gzipped files inside a scope subdirectory.
    sub = tmp_path / "cloudtrail"
    sub.mkdir()
    with gzip.open(sub / "part1.ndjson.gz", "wt", encoding="utf-8") as fh:
        for name in ("ConsoleLogin", "AssumeRole", "AssumeRole"):
            fh.write(json.dumps({"eventName": name, "sourceIPAddress": "198.51.100.5"}) + "\n")

    adapter = JsonlAdapter(tmp_path)
    assets = adapter.census()
    by_id = {a.asset_id: a for a in assets}
    assert set(by_id) == {"jsonl:idp_okta", "jsonl:cloudtrail"}
    assert by_id["jsonl:idp_okta"].count == 20
    assert by_id["jsonl:cloudtrail"].count == 3

    okta = by_id["jsonl:idp_okta"]
    assert adapter.shape_counts(okta, None, "eventType") == [
        ("user.session.start", 15),
        ("user.mfa.factor.update", 5),
    ]
    expr = adapter.shape_expr("eventType", "user.mfa.factor.update")
    assert expr is not None
    assert adapter.count(okta, expr, 24) == 5
    assert adapter.value_counts(
        okta, "eventType", ["user.session.start", "user.mfa.factor.update", "nope"], 24
    ) == {
        "user.session.start": 15,
        "user.mfa.factor.update": 5,
    }
    assert adapter.field_presence(okta, None, ["actor.alternateId", "client.ipAddress", "missing"], 100) == {
        "actor.alternateId": 1.0,
        "client.ipAddress": 0.5,
        "missing": 0.0,
    }

    or_expr = adapter.or_expr(expr, adapter.shape_expr("eventType", "user.session.start"))
    assert adapter.count(okta, or_expr, 24) == 20
    assert adapter.compared_values(or_expr, "eventType") == ["user.mfa.factor.update", "user.session.start"]

    strat, label = adapter.sample_stratified(okta, "", 2, buckets=4)
    assert label == "stratified_4x2" and len(strat) == 8


def test_jsonl_window_filtering_and_from_env(tmp_path, monkeypatch) -> None:
    now = datetime.now(UTC)
    _write_jsonl(
        tmp_path / "events.jsonl",
        [
            {"eventType": "recent", "timestamp": now.isoformat()},
            {"eventType": "old", "timestamp": (now - timedelta(days=30)).isoformat()},
        ],
    )
    asset = Asset("jsonl:events", "jsonl", "events", selector="events")

    # Default ignore_window=True reads archived exports regardless of age.
    assert JsonlAdapter(tmp_path).count(asset, "", 24) == 2
    # ignore_window=False enforces the rolling time window.
    assert JsonlAdapter(tmp_path, ignore_window=False).count(asset, "", 24) == 1

    with pytest.raises(SourceConfigError):
        JsonlAdapter(tmp_path / "does_not_exist")

    unregister_all()
    try:
        monkeypatch.setenv("EVENTLEX_SOURCES", "jsonl")
        monkeypatch.setenv("EVENTLEX_JSONL_DIR", str(tmp_path))
        assert "jsonl" in configure_from_env()
        assert isinstance(get_adapter("jsonl"), JsonlAdapter)
    finally:
        unregister_all()
