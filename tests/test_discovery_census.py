"""Tests for eventlex.discovery.census — the upsert shaping around adapter.census().

The adapter itself (aggregation, safety gates) belongs to the source-specific modules and is
tested there; this module only owns turning the `Asset` objects an adapter returns into
`ontology.telemetry_assets` rows and `ontology.discovery_runs` bookkeeping. A FakeAdapter stands
in for a real source; `fetchval`/`execute` are stubbed so no database is needed.
"""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from eventlex.discovery import census
from eventlex.sources import Asset, BaseAdapter, register_adapter, unregister_all


class FakeAdapter(BaseAdapter):
    key = "fake"
    default_family_key = "sourcetype"

    def __init__(self, assets: list[Asset] | None = None, *, error: Exception | None = None):
        self._assets = list(assets or [])
        self._error = error
        self.census_calls: list[int] = []

    def census(self, window_h: int = 24) -> list[Asset]:
        self.census_calls.append(window_h)
        if self._error:
            raise self._error
        return self._assets

    # Unused by census tests, but required by the ABC.
    def shape_expr(self, field: str, value: str) -> str | None:
        return f'{field}="{value}"'

    def exists_expr(self, path: str) -> str | None:
        return f"{path}=*"

    def sample(self, asset: Asset, expr: str, limit: int, *, window_h: int = 24) -> list[dict[str, Any]]:
        return []

    def sample_stratified(self, asset, expr, per_bucket, *, buckets=6, window_h=24):
        return [], "stratified_6x0"

    def count(self, asset: Asset, expr: str, hours: int) -> int | None:
        return 0


class FakeDB:
    """Scripted stand-in for ontology.telemetry_assets / ontology.discovery_runs, addressed the
    same way census.py addresses the real tables: fetchval for the two INSERT ... RETURNING
    statements, execute for the UPDATE statements."""

    def __init__(self, existing_assets: dict[str, dict[str, Any]] | None = None):
        self.assets: dict[str, dict[str, Any]] = dict(existing_assets or {})
        self.runs: dict[int, dict[str, Any]] = {}
        self._next_run_id = 1

    async def fetchval(self, query: str, *args: Any) -> Any:
        if "INSERT INTO ontology.discovery_runs" in query:
            run_id = self._next_run_id
            self._next_run_id += 1
            self.runs[run_id] = {"status": "running", "triggered_by": args[0]}
            return run_id
        if "INSERT INTO ontology.telemetry_assets" in query:
            (asset_id, source, scope, selector, family_key, volume_per_hour, notes, run_id) = args
            if asset_id in self.assets:
                return None
            self.assets[asset_id] = {
                "asset_id": asset_id,
                "source": source,
                "scope": scope,
                "registry_status": "discovered",
                "selector": selector,
                "family_key": family_key,
                "sensitivity": "high",
                "observed_volume_per_hour": volume_per_hour,
                "profile_notes": json.loads(notes) if notes else {},
                "last_discovery_run_id": run_id,
            }
            return 1
        raise AssertionError(f"unexpected fetchval query: {query}")

    async def execute(self, query: str, *args: Any) -> str:
        if "UPDATE ontology.telemetry_assets" in query:
            asset_id, volume_per_hour, notes, run_id = args
            row = self.assets[asset_id]
            row["observed_volume_per_hour"] = volume_per_hour
            if notes:
                row["profile_notes"] = {**row.get("profile_notes", {}), **json.loads(notes)}
            row["last_discovery_run_id"] = run_id
        elif "UPDATE ontology.discovery_runs" in query:
            run_id, status, touched, error, budget = args
            self.runs[run_id].update(
                {
                    "status": status,
                    "assets_touched": touched,
                    "error": error,
                    "budget_used": json.loads(budget),
                }
            )
        else:
            raise AssertionError(f"unexpected execute query: {query}")
        return "OK"


@pytest.fixture(autouse=True)
def _clean_registry():
    unregister_all()
    yield
    unregister_all()


def _patched(fake_db: FakeDB):
    return (
        patch.object(census, "fetchval", AsyncMock(side_effect=fake_db.fetchval)),
        patch.object(census, "execute", AsyncMock(side_effect=fake_db.execute)),
    )


async def test_census_upserts_new_asset_with_expected_shape():
    adapter = FakeAdapter(
        [
            Asset(
                asset_id="fake:idp",
                source="fake",
                scope="idp",
                selector="index=idp",
                family_key="sourcetype",
                count=240,
                extra={"families": {"idp:log": 240}},
            )
        ]
    )
    register_adapter(adapter)
    fake_db = FakeDB()
    p1, p2 = _patched(fake_db)
    with p1, p2:
        result = await census.run({})
    assert result["new_assets"] == 1
    assert result["refreshed"] == 0
    assert result["deferred"] == 0
    row = fake_db.assets["fake:idp"]
    assert row["registry_status"] == "discovered"
    assert row["sensitivity"] == "high"
    assert row["selector"] == "index=idp"
    assert row["family_key"] == "sourcetype"
    assert row["observed_volume_per_hour"] == pytest.approx(240 / 24)
    assert row["profile_notes"] == {"families": {"idp:log": 240}}


async def test_census_omits_profile_notes_when_no_families_observed():
    adapter = FakeAdapter(
        [Asset(asset_id="fake:plain", source="fake", scope="plain", selector="index=plain", count=10)]
    )
    register_adapter(adapter)
    fake_db = FakeDB()
    p1, p2 = _patched(fake_db)
    with p1, p2:
        await census.run({})
    assert fake_db.assets["fake:plain"]["profile_notes"] == {}


async def test_census_refreshes_existing_asset_without_touching_status():
    existing = {
        "fake:idp": {
            "asset_id": "fake:idp",
            "registry_status": "curated",
            "observed_volume_per_hour": 1.0,
            "profile_notes": {},
        }
    }
    adapter = FakeAdapter(
        [Asset(asset_id="fake:idp", source="fake", scope="idp", selector="index=idp", count=480)]
    )
    register_adapter(adapter)
    fake_db = FakeDB(existing)
    p1, p2 = _patched(fake_db)
    with p1, p2:
        result = await census.run({})
    assert result["new_assets"] == 0
    assert result["refreshed"] == 1
    row = fake_db.assets["fake:idp"]
    # registry_status is never part of the refresh UPDATE, so a curated row stays curated.
    assert row["registry_status"] == "curated"
    assert row["observed_volume_per_hour"] == pytest.approx(480 / 24)


async def test_census_respects_new_asset_cap_and_reports_deferred(monkeypatch):
    monkeypatch.setattr(census, "CENSUS_MAX_NEW_ASSETS_PER_RUN", 2)
    adapter = FakeAdapter(
        [
            Asset(asset_id=f"fake:s{i}", source="fake", scope=f"s{i}", selector=f"index=s{i}", count=24)
            for i in range(5)
        ]
    )
    register_adapter(adapter)
    fake_db = FakeDB()
    p1, p2 = _patched(fake_db)
    with p1, p2:
        result = await census.run({})
    assert result["new_assets"] == 2
    assert result["refreshed"] == 0
    assert result["deferred"] == 3
    assert result["candidates"] == 5


async def test_census_one_source_failing_does_not_sink_the_others():
    good = FakeAdapter([Asset(asset_id="good:a", source="good", scope="a", selector="a", count=24)])
    good.key = "good"
    bad = FakeAdapter([], error=RuntimeError("boom"))
    bad.key = "bad"
    register_adapter(good)
    register_adapter(bad)
    fake_db = FakeDB()
    p1, p2 = _patched(fake_db)
    with p1, p2:
        result = await census.run({})
    assert result["new_assets"] == 1
    assert len(result["errors"]) == 1
    assert "bad: RuntimeError: boom" in result["errors"][0]
    # One source succeeded, so the run as a whole is not a failure.
    assert fake_db.runs[1]["status"] == "complete"


async def test_census_all_sources_failing_marks_the_run_failed():
    bad = FakeAdapter([], error=RuntimeError("down"))
    register_adapter(bad)
    fake_db = FakeDB()
    p1, p2 = _patched(fake_db)
    with p1, p2:
        result = await census.run({})
    assert result["new_assets"] == 0
    assert fake_db.runs[1]["status"] == "failed"
    assert "fake: RuntimeError: down" in fake_db.runs[1]["error"]


async def test_census_window_h_is_passed_to_the_adapter_and_used_for_volume():
    adapter = FakeAdapter([Asset(asset_id="fake:idp", source="fake", scope="idp", selector="i", count=48)])
    register_adapter(adapter)
    fake_db = FakeDB()
    p1, p2 = _patched(fake_db)
    with p1, p2:
        await census.run({"window_h": 12})
    assert adapter.census_calls == [12]
    assert fake_db.assets["fake:idp"]["observed_volume_per_hour"] == pytest.approx(4.0)
