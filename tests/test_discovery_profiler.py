"""Tests for eventlex.discovery.profiler — split_families, adapter-driven sampling, and the
per-asset pipeline (sample -> analyze -> propose -> validate -> publish).

`_propose`/`_publish` are lazy-imported from `eventlex.discovery.proposer`/`publisher` inside
`profile_asset` precisely so this module can be imported and tested before those sibling modules
exist; tests monkeypatch `profiler._propose` / `profiler._publish` directly rather than the real
proposer/publisher.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from eventlex.discovery import profiler, validator
from eventlex.sources import Asset, BaseAdapter, register_adapter, unregister_all

# ── split_families ────────────────────────────────────────────────────────────


def test_split_families_partitions_by_family_key():
    events = [{"sourcetype": "idp:groupUser", "groupid": f"g{i}"} for i in range(90)] + [
        {"sourcetype": "idp:log", "eventType": "user.session.start"} for _ in range(10)
    ]
    fams = profiler.split_families(events, "sourcetype")
    assert set(fams) == {"idp:groupUser", "idp:log"}
    assert len(fams["idp:log"]) == 10


def test_split_families_folds_sub_share_and_caps():
    events = [{"sourcetype": f"st{i % 6}", "x": 1} for i in range(600)]
    fams = profiler.split_families(events, "sourcetype")
    assert len(fams) <= profiler.MAX_FAMILIES
    # One noise record below the share threshold disappears.
    events2 = [{"sourcetype": "main", "x": 1}] * 99 + [{"sourcetype": "noise", "x": 1}]
    assert set(profiler.split_families(events2, "sourcetype")) == {"main"}


def test_split_families_single_family_when_no_family_key():
    assert profiler.split_families([{"a": 1}], None) == {None: [{"a": 1}]}


# ── FakeAdapter: in-memory stand-in for the BaseAdapter contract ─────────────

OKTA_EVENTS = [
    {
        "eventType": "user.session.start",
        "sourcetype": "idp:log",
        "actor": {"alternateId": f"u{i}@example.com"},
    }
    for i in range(8)
] + [
    {
        "eventType": "user.mfa.factor.update",
        "sourcetype": "idp:log",
        "actor": {"alternateId": "u9@example.com"},
    }
    for _ in range(2)
]


class FakeAdapter(BaseAdapter):
    key = "fake"
    default_family_key = "sourcetype"
    meta_prefixes = ("_meta",)

    def __init__(self, events: list[dict[str, Any]] | None = None):
        self.events = list(events if events is not None else OKTA_EVENTS)
        self.sample_calls: list[str] = []
        self.sample_stratified_calls = 0

    def shape_expr(self, field: str, value: str) -> str | None:
        return f'{field}="{value}"'

    def exists_expr(self, path: str) -> str | None:
        return f"{path}=*"

    def census(self, window_h: int = 24) -> list[Asset]:
        return []

    def sample(self, asset: Asset, expr: str, limit: int, *, window_h: int = 24) -> list[dict[str, Any]]:
        self.sample_calls.append(expr)
        return []

    def sample_stratified(self, asset, expr, per_bucket, *, buckets=6, window_h=24):
        self.sample_stratified_calls += 1
        return list(self.events), "stratified_6x50"

    def count(self, asset: Asset, expr: str, hours: int) -> int | None:
        return 0


ASSET_ROW = {
    "asset_id": "fake:idp",
    "source": "fake",
    "scope": "idp",
    "selector": "index=idp",
    "family_key": "sourcetype",
    "sensitivity": "medium",
    "identity_realm": None,
    "tags": [],
    "registry_status": "discovered",
}


@pytest.fixture(autouse=True)
def _clean_registry():
    unregister_all()
    yield
    unregister_all()


def _no_op_fetch(*_a, **_kw):
    return []


def _patched_db(row=None, fetch_rows=None):
    return (
        patch.object(profiler, "fetchrow", AsyncMock(return_value=row)),
        patch.object(profiler, "fetch", AsyncMock(return_value=fetch_rows or [])),
        patch.object(profiler, "execute", AsyncMock(return_value="OK")),
        patch.object(profiler, "fetchval", AsyncMock(return_value=1)),
    )


PROPOSED_EMPTY = {"event_bindings": [], "field_bindings": [], "new_class_suggestions": []}
PUBLISHED_EMPTY = {"auto_published": 0, "queued_for_review": 0}


async def test_load_known_discriminator_picks_the_most_common_published_field():
    rows = [
        {"discriminator_field": "eventType"},
        {"discriminator_field": "eventType"},
        {"discriminator_field": "op"},
    ]
    with patch.object(profiler, "fetch", AsyncMock(return_value=rows)):
        known = await profiler._load_known_discriminator("fake:idp")
    assert known == "eventType"


async def test_load_known_discriminator_none_when_nothing_published():
    with patch.object(profiler, "fetch", AsyncMock(return_value=[])):
        known = await profiler._load_known_discriminator("fake:idp")
    assert known is None


async def test_collect_samples_uses_adapter_sample_stratified_and_splits_families():
    adapter = FakeAdapter()
    asset = Asset.from_row(ASSET_ROW)
    with patch.object(profiler, "fetch", AsyncMock(return_value=[])):
        events, families = await profiler._collect_samples(asset, adapter)
    assert adapter.sample_stratified_calls == 1
    assert len(events) == 10
    assert len(families) == 1
    fam = families[0]
    assert fam["family"] == "idp:log"
    assert fam["discriminator_field"] == "eventType"
    values = {s["value"] for s in fam["shapes"]}
    assert values == {"user.session.start", "user.mfa.factor.update"}


async def test_collect_samples_returns_nothing_when_the_sample_is_empty():
    adapter = FakeAdapter(events=[])
    asset = Asset.from_row(ASSET_ROW)
    with patch.object(profiler, "fetch", AsyncMock(return_value=[])):
        events, families = await profiler._collect_samples(asset, adapter)
    assert events == [] and families == []


async def test_profile_asset_skips_unknown_asset():
    with patch.object(profiler, "fetchrow", AsyncMock(return_value=None)):
        result = await profiler.profile_asset({"asset_id": "fake:missing"})
    assert result["skipped"] == "unknown or disabled asset"


async def test_profile_asset_skips_disabled_asset():
    row = {**ASSET_ROW, "registry_status": "disabled"}
    with patch.object(profiler, "fetchrow", AsyncMock(return_value=row)):
        result = await profiler.profile_asset({"asset_id": "fake:idp"})
    assert result["skipped"] == "unknown or disabled asset"


async def test_profile_asset_skips_asset_with_no_selector():
    row = {**ASSET_ROW, "selector": None}
    with patch.object(profiler, "fetchrow", AsyncMock(return_value=row)):
        result = await profiler.profile_asset({"asset_id": "fake:idp"})
    assert result["skipped"] == "no selector"


async def test_profile_asset_records_zero_events_without_proposing():
    register_adapter(FakeAdapter(events=[]))
    fetchrow_mock = AsyncMock(return_value=dict(ASSET_ROW))
    execute_mock = AsyncMock(return_value="OK")
    with (
        patch.object(profiler, "fetchrow", fetchrow_mock),
        patch.object(profiler, "fetch", AsyncMock(return_value=[])),
        patch.object(profiler, "execute", execute_mock),
    ):
        result = await profiler.profile_asset({"asset_id": "fake:idp", "run_id": "run-1"})
    assert result == {"asset_id": "fake:idp", "events_sampled": 0, "proposals": 0}
    # profile_requested_at is cleared even on the zero-events branch.
    args = execute_mock.call_args.args
    assert "profile_requested_at = NULL" in args[0]
    assert args[1:] == ("fake:idp", "run-1")


async def test_profile_asset_end_to_end_with_stubbed_propose_and_publish():
    adapter = FakeAdapter()
    register_adapter(adapter)
    fetchrow_mock = AsyncMock(return_value=dict(ASSET_ROW))
    execute_mock = AsyncMock(return_value="OK")

    proposed = {
        "event_bindings": [
            {
                "discriminator_field": "eventType",
                "discriminator_value": "user.session.start",
                "class_key": "authentication.logon_success",
                "confidence": 0.9,
            }
        ],
        "field_bindings": [],
        "new_class_suggestions": [],
    }
    published = {"auto_published": 1, "queued_for_review": 0}

    with (
        patch.object(profiler, "fetchrow", fetchrow_mock),
        patch.object(profiler, "fetch", AsyncMock(return_value=[])),
        patch.object(profiler, "execute", execute_mock),
        patch.object(profiler, "_propose", AsyncMock(return_value=proposed)) as propose_mock,
        patch.object(profiler, "_publish", AsyncMock(return_value=published)) as publish_mock,
        # validate_proposals runs for real (it is this port's own code); only its DB reads
        # (conflict/dedupe lookups) need stubbing.
        patch.object(validator, "fetchrow", AsyncMock(return_value=None)),
    ):
        result = await profiler.profile_asset({"asset_id": "fake:idp", "run_id": "run-1"})

    assert result["events_sampled"] == 10
    assert result["families"] == {"idp:log": "eventType"}
    assert result["shapes"] == 2
    assert result["auto_published"] == 1
    assert result["queued_for_review"] == 0

    # _propose was called with field_only=False (a discriminator was found) and the profile
    # carries the adapter's selector under the key redactor.compact_profile still reads.
    assert propose_mock.await_args.kwargs["field_only"] is False
    profile_arg = propose_mock.await_args.args[1]
    assert profile_arg["selector"] == "index=idp"

    # validator ran for real (not mocked) and passed its annotated proposals through to _publish.
    published_proposals = publish_mock.await_args.args[1]
    assert published_proposals[0]["proposal_type"] == "new_event_binding"
    assert published_proposals[0]["validation"]["checks"]["grounded"] is True

    # The final bookkeeping update flips a freshly-discovered asset to catalogued and clears the
    # profile_requested_at demand marker.
    last_update = execute_mock.call_args_list[-2].args
    assert "registry_status = CASE" in last_update[0]
    assert "profile_requested_at = NULL" in last_update[0]


async def test_profile_asset_field_only_when_no_discriminator_found():
    # No field reads as an event type: every event carries only a high-cardinality id.
    adapter = FakeAdapter(events=[{"sourcetype": "idp:log", "only_field": f"unique-{i}"} for i in range(60)])
    register_adapter(adapter)
    fetchrow_mock = AsyncMock(return_value=dict(ASSET_ROW))
    execute_mock = AsyncMock(return_value="OK")
    proposed = {"event_bindings": [], "field_bindings": [], "new_class_suggestions": []}

    with (
        patch.object(profiler, "fetchrow", fetchrow_mock),
        patch.object(profiler, "fetch", AsyncMock(return_value=[])),
        patch.object(profiler, "execute", execute_mock),
        patch.object(profiler, "_propose", AsyncMock(return_value=proposed)) as propose_mock,
        patch.object(profiler, "_publish", AsyncMock(return_value=PUBLISHED_EMPTY)),
    ):
        result = await profiler.profile_asset({"asset_id": "fake:idp", "run_id": "run-1"})

    assert result["families"] == {}
    assert propose_mock.await_args.kwargs["field_only"] is True
    # The no_discriminator note is written to profile_notes as the first UPDATE.
    note_call = execute_mock.call_args_list[0]
    assert "no_discriminator" in note_call.args[2]
    assert '"events_sampled": 60' in note_call.args[2]


# ── one integration test against a real Postgres JSON adapter ───────────────


async def test_collect_samples_against_real_postgres_json_adapter(pg_dsn):
    """Read-only: proves the adapter contract end to end against real rows, without touching
    ontology.* (no register/upsert/publish here — those paths are covered by the FakeAdapter
    tests above with a scripted database)."""
    from eventlex import db
    from eventlex.demo import load_demo_data
    from eventlex.sources.postgres_json import PostgresJsonAdapter

    # The demo generator owns demo.events (create/truncate/fill), so the test brings its own rows
    # instead of assuming a previous `eventlex demo load`.
    await load_demo_data(rows=300, days=2)
    await db.close_pool()
    adapter = PostgresJsonAdapter(pg_dsn, table="demo.events")
    asset = Asset(
        asset_id="postgres_json:idp_okta",
        source="postgres_json",
        scope="idp_okta",
        selector="idp_okta",
        family_key=adapter.default_family_key,
    )
    with patch.object(profiler, "fetch", AsyncMock(return_value=[])):
        events, families = await profiler._collect_samples(asset, adapter)

    assert len(events) > 0
    assert len(families) == 1
    fam = families[0]
    # The synthetic idp_okta events carry a single "system:log" family and an eventType field
    # that reads as the discriminator (session/mfa/lock/... event types).
    assert fam["discriminator_field"] == "eventType"
    values = {s["value"] for s in fam["shapes"]}
    assert "user.session.start" in values
