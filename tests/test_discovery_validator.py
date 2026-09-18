"""Tests for eventlex.discovery.validator — the deterministic grounding/live/conflict/dedupe gate.

A FakeAdapter stands in for a real source (shape_expr/family_expr/and_expr/count), and
`fetchrow` is stubbed so no database is needed. Grounding and typing are pure-Python checks;
"live" is the one adapter-backed probe, and it must never read as passing on an inconclusive
(`None`) result.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from eventlex.discovery import validator
from eventlex.sources import Asset, BaseAdapter, register_adapter, unregister_all


class FakeAdapter(BaseAdapter):
    key = "fake"
    default_family_key = "sourcetype"

    def __init__(self, counts: dict[str, int | None] | None = None):
        self.counts = dict(counts or {})
        self.count_calls: list[tuple[Asset, str, int]] = []

    def shape_expr(self, field: str, value: str) -> str | None:
        if value == "unexpressible":
            return None
        return f'{field}="{value}"'

    def exists_expr(self, path: str) -> str | None:
        return f"{path}=*"

    def census(self, window_h: int = 24) -> list[Asset]:
        return []

    def sample(self, asset: Asset, expr: str, limit: int, *, window_h: int = 24) -> list[dict[str, Any]]:
        return []

    def sample_stratified(self, asset, expr, per_bucket, *, buckets=6, window_h=24):
        return [], "stratified_6x0"

    def count(self, asset: Asset, expr: str, hours: int) -> int | None:
        self.count_calls.append((asset, expr, hours))
        return self.counts.get(expr, 0)


ASSET = Asset(asset_id="fake:idp", source="fake", scope="idp", selector="index=idp", family_key="sourcetype")

FAMILIES = [
    {
        "family": "idp:log",
        "discriminator_field": "eventType",
        "shapes": [
            {"value": "user.session.start", "approx_count": 90, "samples": 8, "stats": {}},
            {"value": "user.mfa.factor.update", "approx_count": 10, "samples": 2, "stats": {}},
        ],
    }
]


@pytest.fixture(autouse=True)
def _clean_registry():
    unregister_all()
    yield
    unregister_all()


def _patched_fetchrow(rows_by_call=None):
    """rows_by_call: list of return values, consumed in call order (default: always None)."""
    mock = AsyncMock(side_effect=list(rows_by_call) if rows_by_call is not None else None)
    if rows_by_call is None:
        mock.return_value = None
    return patch.object(validator, "fetchrow", mock)


async def test_grounded_live_no_conflict_passes():
    adapter = FakeAdapter(counts={'sourcetype="idp:log" eventType="user.session.start"': 5})
    register_adapter(adapter)
    with _patched_fetchrow():
        out = await validator.validate_proposals(
            asset=ASSET,
            families=FAMILIES,
            overall_stats={},
            event_proposals=[
                {
                    "discriminator_field": "eventType",
                    "discriminator_value": "user.session.start",
                    "class_key": "authentication.logon_success",
                    "confidence": 0.9,
                }
            ],
            field_proposals=[],
        )
    assert len(out) == 1
    v = out[0]["validation"]
    assert v["checks"]["grounded"] is True
    assert v["checks"]["live"] is True
    assert v["checks"]["live_count_24h"] == 5
    assert v["conflicts"] is False
    assert v["passed"] is True
    # The live probe is scoped to the shape's own family.
    assert adapter.count_calls[0][1] == 'sourcetype="idp:log" eventType="user.session.start"'


async def test_ungrounded_value_never_passes():
    adapter = FakeAdapter()
    register_adapter(adapter)
    with _patched_fetchrow():
        out = await validator.validate_proposals(
            asset=ASSET,
            families=FAMILIES,
            overall_stats={},
            event_proposals=[
                {
                    "discriminator_field": "eventType",
                    "discriminator_value": "never.seen.this",
                    "class_key": "authentication.logon_success",
                }
            ],
            field_proposals=[],
        )
    assert out[0]["validation"]["checks"]["grounded"] is False
    assert out[0]["validation"]["passed"] is False
    assert adapter.count_calls == []  # never probed — nothing to ground the probe in


async def test_inconclusive_live_probe_never_passes():
    adapter = FakeAdapter(counts={'sourcetype="idp:log" eventType="user.session.start"': None})
    register_adapter(adapter)
    with _patched_fetchrow():
        out = await validator.validate_proposals(
            asset=ASSET,
            families=FAMILIES,
            overall_stats={},
            event_proposals=[
                {
                    "discriminator_field": "eventType",
                    "discriminator_value": "user.session.start",
                    "class_key": "authentication.logon_success",
                }
            ],
            field_proposals=[],
        )
    checks = out[0]["validation"]["checks"]
    # An inconclusive probe is recorded as unknown (None), never as absence: it can neither
    # publish nor condemn the proposal.
    assert checks["live"] is None
    assert checks["live_count_24h"] is None
    assert out[0]["validation"]["passed"] is False
    assert checks["note"] == "live probe inconclusive (source timeout)"
    assert out[0]["validation"]["passed"] is False


async def test_conflicting_published_binding_blocks_even_when_live():
    adapter = FakeAdapter(counts={'sourcetype="idp:log" eventType="user.session.start"': 5})
    register_adapter(adapter)
    conflict_row = {"class_key": "authentication.logon_failure"}  # different from the proposal
    with _patched_fetchrow([conflict_row, False]):
        out = await validator.validate_proposals(
            asset=ASSET,
            families=FAMILIES,
            overall_stats={},
            event_proposals=[
                {
                    "discriminator_field": "eventType",
                    "discriminator_value": "user.session.start",
                    "class_key": "authentication.logon_success",
                }
            ],
            field_proposals=[],
        )
    v = out[0]["validation"]
    assert v["conflicts"] is True
    assert v["passed"] is False
    assert v["checks"]["conflict"]["published_class"] == "authentication.logon_failure"


async def test_already_published_dedupes_and_skips_the_probe():
    adapter = FakeAdapter(counts={'sourcetype="idp:log" eventType="user.session.start"': 5})
    register_adapter(adapter)
    same_row = {"class_key": "authentication.logon_success"}
    with _patched_fetchrow([same_row, False]):
        out = await validator.validate_proposals(
            asset=ASSET,
            families=FAMILIES,
            overall_stats={},
            event_proposals=[
                {
                    "discriminator_field": "eventType",
                    "discriminator_value": "user.session.start",
                    "class_key": "authentication.logon_success",
                }
            ],
            field_proposals=[],
        )
    dedupe = out[0]["dedupe"]
    assert dedupe["already_published"] is True
    assert out[0]["validation"]["checks"]["live"] is None
    assert "note" not in out[0]["validation"]["checks"]
    assert adapter.count_calls == []  # already true; probing again would be wasted budget


async def test_open_proposal_dedupe_is_recorded_but_does_not_gate_passed():
    adapter = FakeAdapter(counts={'sourcetype="idp:log" eventType="user.session.start"': 5})
    register_adapter(adapter)
    with _patched_fetchrow([None, True]):
        out = await validator.validate_proposals(
            asset=ASSET,
            families=FAMILIES,
            overall_stats={},
            event_proposals=[
                {
                    "discriminator_field": "eventType",
                    "discriminator_value": "user.session.start",
                    "class_key": "authentication.logon_success",
                }
            ],
            field_proposals=[],
        )
    assert out[0]["dedupe"]["open_proposal"] is True
    assert out[0]["validation"]["passed"] is True  # dedupe informs the publisher, not "passed"


async def test_probe_budget_exhaustion_stops_further_live_probes():
    adapter = FakeAdapter(counts={f'eventType="v{i}"': 5 for i in range(validator.MAX_LIVE_PROBES_PER_ASSET)})
    register_adapter(adapter)
    families = [
        {
            "family": None,
            "discriminator_field": "eventType",
            "shapes": [{"value": f"v{i}", "approx_count": 1, "samples": 1, "stats": {}} for i in range(11)],
        }
    ]
    proposals = [
        {"discriminator_field": "eventType", "discriminator_value": f"v{i}", "class_key": "k"}
        for i in range(11)
    ]
    with _patched_fetchrow():
        out = await validator.validate_proposals(
            asset=ASSET, families=families, overall_stats={}, event_proposals=proposals, field_proposals=[]
        )
    probed = [o for o in out if o["validation"]["checks"].get("live") is True]
    exhausted = [
        o
        for o in out
        if o["validation"]["checks"].get("note") == "live probe not run (per-asset probe budget exhausted)"
    ]
    assert len(probed) == validator.MAX_LIVE_PROBES_PER_ASSET
    assert len(exhausted) == 1


async def test_unexpressible_value_records_a_note_and_never_probes():
    adapter = FakeAdapter()
    register_adapter(adapter)
    with _patched_fetchrow():
        out = await validator.validate_proposals(
            asset=ASSET,
            families=[
                {
                    "family": None,
                    "discriminator_field": "eventType",
                    "shapes": [{"value": "unexpressible", "approx_count": 1, "samples": 1, "stats": {}}],
                }
            ],
            overall_stats={},
            event_proposals=[
                {"discriminator_field": "eventType", "discriminator_value": "unexpressible", "class_key": "k"}
            ],
            field_proposals=[],
        )
    checks = out[0]["validation"]["checks"]
    assert checks["live"] is None
    assert checks["note"] == "live probe not run (value not expressible for this source)"
    assert adapter.count_calls == []


async def test_field_binding_grounded_and_conflict_no_live_probe():
    adapter = FakeAdapter()
    register_adapter(adapter)
    conflict_row = {"source_path": "other.path"}
    with _patched_fetchrow([conflict_row, False]):
        out = await validator.validate_proposals(
            asset=ASSET,
            families=[],
            overall_stats={"actor.email": {"coverage": 0.95, "type": "string"}},
            event_proposals=[],
            field_proposals=[
                {"canonical_field": "actor_email", "source_path": "actor.email", "confidence": 0.9}
            ],
        )
    v = out[0]["validation"]
    assert v["checks"]["grounded"] is True
    assert v["conflicts"] is True
    assert v["passed"] is False
    assert adapter.count_calls == []  # field bindings are never live-probed


async def test_field_binding_ungrounded_path_never_passes():
    register_adapter(FakeAdapter())
    with _patched_fetchrow():
        out = await validator.validate_proposals(
            asset=ASSET,
            families=[],
            overall_stats={},
            event_proposals=[],
            field_proposals=[
                {"canonical_field": "actor_email", "source_path": "never.sampled", "confidence": 0.9}
            ],
        )
    assert out[0]["validation"]["checks"]["grounded"] is False
    assert out[0]["validation"]["passed"] is False


def test_new_class_suggestions_never_pass_validation():
    out = validator.class_suggestions_to_proposals(
        [
            {
                "suggested_key": "network.vpn_session",
                "category": "network",
                "description": "VPN tunnel established",
                "rationale": "seen tunnel events",
            }
        ]
    )
    assert len(out) == 1
    assert out[0]["proposal_type"] == "new_event_class"
    assert out[0]["validation"]["passed"] is False


def test_class_suggestions_pass_plain_through_and_drop_malformed():
    good = {
        "found": "f",
        "why": "w",
        "hunting_value": "yes",
        "hunting_reason": "r",
        "suggested": "approve",
        "suggested_reason": "s",
    }
    out = validator.class_suggestions_to_proposals(
        [
            {"suggested_key": "a.b", "category": "a", "description": "d", "rationale": "r", "plain": good},
            {
                "suggested_key": "c.d",
                "category": "c",
                "description": "d",
                "rationale": "r",
                "plain": {"found": "only"},
            },
        ]
    )
    assert out[0]["payload"]["plain"] == good
    assert "plain" not in out[1]["payload"]
