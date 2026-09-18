"""Tests for eventlex.discovery.publisher — the tiered auto-publish decision table.

Contract under test:
  - risk_tier's decision table under each of the three AUTO_PUBLISH_POLICY values
    (drift-guard: if the table changes, these tests must change with it)
  - the two evidence gates (unverified / conflicting) hold under every policy
  - review_lane / status_for_lane / LANES / HUMAN_LANES match the migration's
    review_lane CHECK constraint
  - write_and_publish: dedupe, the auto-publish-then-link ordering, one release
    per batch, and value_format normalization before it lands in evidence
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

from eventlex.core import AUTO_PUBLISH_CONFIDENCE_FLOOR, AUTO_PUBLISH_FIELD_COVERAGE_FLOOR, IDENTITY_FIELDS
from eventlex.discovery import publisher

FLOOR = AUTO_PUBLISH_CONFIDENCE_FLOOR
COVERAGE_FLOOR = AUTO_PUBLISH_FIELD_COVERAGE_FLOOR
AN_IDENTITY_FIELD = next(iter(IDENTITY_FIELDS))


def _tier(
    ptype,
    payload,
    *,
    classes=frozenset(),
    disc_fields=frozenset(("eventType",)),
    fields=False,
    conflicts=False,
    passed=True,
):
    return publisher.risk_tier(
        ptype,
        payload,
        asset_published_event_classes=set(classes),
        asset_published_disc_fields=set(disc_fields),
        asset_has_published_fields=fields,
        conflicts=conflicts,
        validation_passed=passed,
    )


# ── evidence gates hold under every policy ───────────────────────────────────


@pytest.mark.parametrize("policy", ["structural", "confidence_only", "none"])
def test_unverified_or_conflicting_never_publishes_under_any_policy(monkeypatch, policy):
    monkeypatch.setattr(publisher, "AUTO_PUBLISH_POLICY", policy)
    good = {"class_key": "x", "discriminator_field": "eventType", "confidence": FLOOR + 0.1}
    assert _tier("new_event_binding", good, classes={"x"}, passed=False) == "analyst_gated"
    assert _tier("new_event_binding", good, classes={"x"}, conflicts=True) == "analyst_gated"


@pytest.mark.parametrize("policy", ["structural", "confidence_only", "none"])
def test_non_binding_proposal_types_always_gated(monkeypatch, policy):
    monkeypatch.setattr(publisher, "AUTO_PUBLISH_POLICY", policy)
    for ptype in (
        "new_event_class",
        "update_event_binding",
        "update_field_binding",
        "new_identity_link",
        "deprecate_binding",
        "reverify_drift",
        "outcome_low",
        "reverify_ok",
    ):
        assert (
            _tier(
                ptype,
                {"class_key": "x", "canonical_field": "actor_user", "confidence": 0.99},
                classes={"x"},
                fields=True,
            )
            == "analyst_gated"
        ), ptype


# ── policy: none ──────────────────────────────────────────────────────────────


def test_policy_none_gates_everything_even_a_perfect_binding(monkeypatch):
    monkeypatch.setattr(publisher, "AUTO_PUBLISH_POLICY", "none")
    perfect_event = {"class_key": "x", "discriminator_field": "eventType", "confidence": 0.99}
    assert (
        _tier("new_event_binding", perfect_event, classes={"x"}, disc_fields={"eventType"}) == "analyst_gated"
    )
    perfect_field = {"canonical_field": "geo_country", "coverage_ratio": 0.99, "confidence": 0.99}
    assert _tier("new_field_binding", perfect_field, fields=True) == "analyst_gated"


# ── policy: confidence_only — confidence is the only gate ───────────────────


def test_confidence_only_ignores_every_structural_signal(monkeypatch):
    monkeypatch.setattr(publisher, "AUTO_PUBLISH_POLICY", "confidence_only")
    conf = FLOOR + 0.05
    # First binding of an unseen class on an asset with zero published bindings.
    assert (
        _tier(
            "new_event_binding",
            {
                "class_key": "account_change.password_change",
                "discriminator_field": "groupid",
                "confidence": conf,
            },
            classes=set(),
            disc_fields=set(),
        )
        == "auto_publishable"
    )
    # First field ever published on the asset, an identity field, low coverage.
    assert (
        _tier(
            "new_field_binding",
            {"canonical_field": AN_IDENTITY_FIELD, "coverage_ratio": 0.01, "confidence": conf},
            fields=False,
        )
        == "auto_publishable"
    )
    # Missing coverage_ratio entirely.
    assert (
        _tier("new_field_binding", {"canonical_field": "geo_country", "confidence": conf}, fields=False)
        == "auto_publishable"
    )


def test_confidence_only_strictly_greater_than_the_floor(monkeypatch):
    monkeypatch.setattr(publisher, "AUTO_PUBLISH_POLICY", "confidence_only")
    base = {"class_key": "x", "discriminator_field": "eventType"}
    assert (
        _tier("new_event_binding", {**base, "confidence": FLOOR + 0.01}, classes={"x"}) == "auto_publishable"
    )
    assert _tier("new_event_binding", {**base, "confidence": FLOOR}, classes={"x"}) == "analyst_gated"
    assert _tier("new_event_binding", {**base, "confidence": FLOOR - 0.01}, classes={"x"}) == "analyst_gated"
    # A missing/None confidence must never be read as passing.
    assert _tier("new_event_binding", base, classes={"x"}) == "analyst_gated"
    assert _tier("new_event_binding", {**base, "confidence": None}, classes={"x"}) == "analyst_gated"


# ── policy: structural (default) — confidence AND every structural gate ─────


def test_structural_first_of_class_on_asset_is_gated():
    good_conf = {
        "class_key": "account_change.password_change",
        "discriminator_field": "eventType",
        "confidence": FLOOR + 0.1,
    }
    assert _tier("new_event_binding", good_conf, classes=set(), disc_fields={"eventType"}) == "analyst_gated"
    assert (
        _tier(
            "new_event_binding",
            good_conf,
            classes={"account_change.password_change"},
            disc_fields={"eventType"},
        )
        == "auto_publishable"
    )


def test_structural_novel_discriminator_field_is_gated():
    payload = {"class_key": "x", "discriminator_field": "groupid", "confidence": FLOOR + 0.1}
    assert _tier("new_event_binding", payload, classes={"x"}, disc_fields=set()) == "analyst_gated"
    assert _tier("new_event_binding", payload, classes={"x"}, disc_fields={"groupid"}) == "auto_publishable"


def test_structural_first_field_on_asset_is_gated():
    payload = {
        "canonical_field": "geo_country",
        "coverage_ratio": COVERAGE_FLOOR + 0.1,
        "confidence": FLOOR + 0.1,
    }
    assert _tier("new_field_binding", payload, fields=False) == "analyst_gated"
    assert _tier("new_field_binding", payload, fields=True) == "auto_publishable"


def test_structural_identity_fields_stay_gated():
    for f in IDENTITY_FIELDS:
        payload = {"canonical_field": f, "coverage_ratio": 0.99, "confidence": 0.999}
        assert _tier("new_field_binding", payload, fields=True) == "analyst_gated", f


def test_structural_low_or_missing_coverage_is_gated():
    below = {
        "canonical_field": "geo_country",
        "coverage_ratio": COVERAGE_FLOOR - 0.01,
        "confidence": FLOOR + 0.1,
    }
    assert _tier("new_field_binding", below, fields=True) == "analyst_gated"
    missing = {"canonical_field": "geo_country", "confidence": FLOOR + 0.1}
    assert _tier("new_field_binding", missing, fields=True) == "analyst_gated"


def test_structural_additive_binding_clears_every_gate():
    event = {"class_key": "x", "discriminator_field": "eventType", "confidence": FLOOR + 0.1}
    assert _tier("new_event_binding", event, classes={"x"}, disc_fields={"eventType"}) == "auto_publishable"
    field = {
        "canonical_field": "geo_country",
        "coverage_ratio": COVERAGE_FLOOR + 0.1,
        "confidence": FLOOR + 0.1,
    }
    assert _tier("new_field_binding", field, fields=True) == "auto_publishable"


def test_structural_confidence_floor_still_applies():
    payload = {"class_key": "x", "discriminator_field": "eventType", "confidence": FLOOR}
    assert _tier("new_event_binding", payload, classes={"x"}, disc_fields={"eventType"}) == "analyst_gated"


# ── review lanes (drift-guard for the migration's review_lane CHECK) ────────


def test_lane_table():
    assert publisher.review_lane("new_event_binding", {"passed": True}, auto=True) == "auto_published"
    assert publisher.review_lane("new_event_class", {"passed": False}, auto=False) == "concept"
    assert publisher.review_lane("reverify_drift", None, auto=False) == "drift"
    assert publisher.review_lane("outcome_low", None, auto=False) == "outcome"
    assert (
        publisher.review_lane(
            "new_field_binding",
            {"passed": False, "conflicts": True, "checks": {"grounded": True}},
            auto=False,
        )
        == "conflict"
    )
    # grounded but never probed → still a human decision, not a failed check
    assert (
        publisher.review_lane(
            "new_event_binding",
            {"passed": False, "conflicts": False, "checks": {"grounded": True, "live": None}},
            auto=False,
        )
        == "mapping"
    )
    assert (
        publisher.review_lane(
            "new_event_binding",
            {"passed": False, "conflicts": False, "checks": {"grounded": False}},
            auto=False,
        )
        == "failed_checks"
    )
    assert (
        publisher.review_lane(
            "new_event_binding",
            {"passed": False, "conflicts": False, "checks": {"grounded": True, "live": False}},
            auto=False,
        )
        == "failed_checks"
    )
    assert (
        publisher.review_lane(
            "new_field_binding",
            {"passed": True, "conflicts": False, "checks": {"grounded": True}},
            auto=False,
        )
        == "mapping"
    )


def test_lane_statuses_and_constants():
    assert publisher.status_for_lane("auto_published") == "auto_published"
    assert publisher.status_for_lane("failed_checks") == "pending_validation"
    for lane in publisher.HUMAN_LANES:
        assert publisher.status_for_lane(lane) == "pending_review"
    assert set(publisher.HUMAN_LANES) < set(publisher.LANES)
    migration = (
        Path(__file__).resolve().parents[1] / "migrations" / "versions" / "0003_proposals_usage_identity.py"
    )
    text = migration.read_text()
    for lane in publisher.LANES:
        assert f'"{lane}"' in text


# ── write_and_publish ─────────────────────────────────────────────────────────


class _Ctx:
    def __init__(self, value=None):
        self._value = value

    async def __aenter__(self):
        return self._value

    async def __aexit__(self, *args):
        return False


class FakeConn:
    def __init__(self, *, binding_ids=None, release_id=900):
        self.binding_ids = list(binding_ids) if binding_ids is not None else None
        self.release_id = release_id
        self.fetchvals: list[tuple[str, tuple]] = []
        self.executed: list[tuple[str, tuple]] = []

    async def fetchval(self, query, *args):
        self.fetchvals.append((query, args))
        if "INSERT INTO ontology.releases" in query:
            return self.release_id
        if "INSERT INTO ontology.event_bindings" in query or "INSERT INTO ontology.field_bindings" in query:
            if self.binding_ids is not None:
                return self.binding_ids.pop(0) if self.binding_ids else None
            return "b-new"
        return None

    async def execute(self, query, *args):
        self.executed.append((query, args))
        return "INSERT 1"

    def transaction(self):
        return _Ctx()


class FakePool:
    def __init__(self, conn):
        self._conn = conn

    def acquire(self):
        return _Ctx(self._conn)


def _prop(ptype, payload, *, passed=True, conflicts=False, checks=None, dedupe=None, rationale="r"):
    return {
        "proposal_type": ptype,
        "payload": payload,
        "rationale": rationale,
        "validation": {"passed": passed, "conflicts": conflicts, "checks": checks or {}},
        "dedupe": dedupe or {},
    }


def _write(conn, proposals, *, asset_state=((), (), False), policy="confidence_only", **kwargs):
    with (
        patch.object(publisher, "get_pool", AsyncMock(return_value=FakePool(conn))),
        patch.object(
            publisher,
            "_asset_published_state",
            AsyncMock(return_value=(set(asset_state[0]), set(asset_state[1]), asset_state[2])),
        ),
        patch.object(publisher, "AUTO_PUBLISH_POLICY", policy),
    ):
        return asyncio.run(publisher.write_and_publish("splunk:idp", proposals, "run-1", **kwargs))


def test_dedupe_drops_without_touching_the_database():
    conn = FakeConn()
    out = _write(conn, [_prop("new_event_binding", {"confidence": 0.99}, dedupe={"already_published": True})])
    assert out == {"auto_published": 0, "queued_for_review": 0, "dropped_duplicates": 1, "release_id": None}
    assert conn.fetchvals == [] and conn.executed == []


def test_auto_publishable_publishes_then_links_the_proposal_row():
    conn = FakeConn(binding_ids=["b-1"])
    proposals = [
        _prop(
            "new_event_binding",
            {
                "discriminator_field": "eventType",
                "discriminator_value": "v",
                "class_key": "x",
                "confidence": FLOOR + 0.1,
            },
        )
    ]
    out = _write(conn, proposals)
    assert out["auto_published"] == 1 and out["queued_for_review"] == 0 and out["release_id"] == 900
    insert_binding = next(a for q, a in conn.fetchvals if "INSERT INTO ontology.event_bindings" in q)
    assert insert_binding[-1] == 900  # published_in_release
    proposal_insert = next(a for q, a in conn.executed if "INSERT INTO ontology.change_proposals" in q)
    assert proposal_insert[7] == "auto_publishable"  # risk_tier column
    assert proposal_insert[9] == "auto_published"  # status column
    assert proposal_insert[2] == "event_bindings" and proposal_insert[3] == "b-1"  # target_table / target_id


def test_gated_proposal_is_queued_without_a_binding_write():
    conn = FakeConn()
    proposals = [_prop("new_event_binding", {"confidence": 0.1})]
    out = _write(conn, proposals)
    assert out == {"auto_published": 0, "queued_for_review": 1, "dropped_duplicates": 0, "release_id": None}
    assert not any("INSERT INTO ontology.event_bindings" in q for q, _ in conn.fetchvals)
    proposal_insert = next(a for q, a in conn.executed if "INSERT INTO ontology.change_proposals" in q)
    assert proposal_insert[9] == "pending_review"


def test_binding_conflict_at_publish_time_drops_the_proposal_row():
    """A published truth for the same fact appeared concurrently: binding_id
    comes back None, and the proposal is dropped rather than queued under a
    tier that no longer describes what happened."""
    conn = FakeConn(binding_ids=[None])
    proposals = [
        _prop(
            "new_event_binding",
            {
                "discriminator_field": "eventType",
                "discriminator_value": "v",
                "class_key": "x",
                "confidence": FLOOR + 0.1,
            },
        )
    ]
    out = _write(conn, proposals)
    assert out["auto_published"] == 0 and out["dropped_duplicates"] == 1
    assert not any("INSERT INTO ontology.change_proposals" in q for q, _ in conn.executed)


def test_value_format_is_normalized_before_it_reaches_evidence_and_the_binding():
    conn = FakeConn(binding_ids=["b-1"])
    proposals = [
        _prop(
            "new_field_binding",
            {
                "canonical_field": "geo_country",
                "source_path": "a.b",
                "value_format": "iso-3166-alpha2",
                "confidence": FLOOR + 0.1,
            },
        )
    ]
    _write(conn, proposals)
    insert_binding = next(a for q, a in conn.fetchvals if "INSERT INTO ontology.field_bindings" in q)
    assert insert_binding[4] == "iso3166_alpha2"  # normalized before publish_field_binding
    proposal_insert = next(a for q, a in conn.executed if "INSERT INTO ontology.change_proposals" in q)
    stored_payload = json.loads(proposal_insert[4])
    assert stored_payload["value_format"] == "iso3166_alpha2"
    assert stored_payload["value_format_raw"] == "iso-3166-alpha2"


def test_one_release_is_shared_across_a_batch():
    conn = FakeConn(binding_ids=["b-1", "b-2"])
    proposals = [
        _prop(
            "new_event_binding",
            {
                "discriminator_field": "eventType",
                "discriminator_value": "a",
                "class_key": "x",
                "confidence": FLOOR + 0.1,
            },
        ),
        _prop(
            "new_event_binding",
            {
                "discriminator_field": "eventType",
                "discriminator_value": "b",
                "class_key": "y",
                "confidence": FLOOR + 0.1,
            },
        ),
    ]
    out = _write(conn, proposals)
    assert out["auto_published"] == 2
    assert sum(1 for q, _ in conn.fetchvals if "INSERT INTO ontology.releases" in q) == 1
    assert out["release_id"] == 900


def test_defaults_are_discovery_llm_and_discovery_origin():
    conn = FakeConn(binding_ids=["b-1"])
    proposals = [
        _prop(
            "new_event_binding",
            {
                "discriminator_field": "eventType",
                "discriminator_value": "v",
                "class_key": "x",
                "confidence": FLOOR + 0.1,
            },
        )
    ]
    _write(conn, proposals)
    insert_binding = next(a for q, a in conn.fetchvals if "INSERT INTO ontology.event_bindings" in q)
    evidence = json.loads(insert_binding[6])
    assert evidence["origin"] == "discovery"
    assert insert_binding[5] == "discovery_llm"  # provenance
    assert insert_binding[7] == "discovery_llm"  # proposed_by
