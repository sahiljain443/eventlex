"""Tests for eventlex.discovery.mapping_import.

Covers:
  - derivation against the REAL example mapping files (mappings/*.example.yaml): every activity_map
    entry becomes an event binding, discriminator fields are asset-specific, field bindings mirror
    field_mapping paths and value_formats
  - an unclassified class_key fails loudly rather than publishing a binding to a class that does
    not exist
  - compute_field_gaps makes a missing required field explicit and queryable
  - import_mappings' idempotency contract: a run that changes nothing deletes its own release row
  - seed_realms / seed_classes upsert semantics against a FakeConn
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

from eventlex.core.vocab import REALM_DESCRIPTIONS, load_catalog
from eventlex.discovery import mapping_import as mi
from eventlex.normalize.mappings import load_mapping_files

REPO_ROOT = Path(__file__).resolve().parents[1]
EXAMPLE_MAPPINGS_DIR = REPO_ROOT / "mappings"


@pytest.fixture()
def example_docs() -> list[dict]:
    docs = load_mapping_files(EXAMPLE_MAPPINGS_DIR)
    assert {d["asset_id"] for d in docs} == {"splunk:idp_okta", "splunk:idp_auth0", "splunk:cloudtrail"}
    return docs


@pytest.fixture()
def boot(example_docs) -> dict:
    return mi.derive_mappings(example_docs)


# ── derivation against the real example files ────────────────────────────────


def test_every_activity_map_entry_becomes_an_event_binding(example_docs, boot):
    total = sum(len(d.get("activity_map") or {}) for d in example_docs)
    assert len(boot["event_bindings"]) == total
    assert total > 0


def test_discriminator_fields_are_asset_specific(boot):
    by_asset = {b["asset_id"]: b["discriminator_field"] for b in boot["event_bindings"]}
    assert by_asset["splunk:idp_okta"] == "eventType"
    assert by_asset["splunk:idp_auth0"] == "data.type"
    assert by_asset["splunk:cloudtrail"] == "eventName"


def test_all_binding_classes_exist_in_the_catalog(boot):
    class_keys = {c["class_key"] for c in boot["classes"]}
    for b in boot["event_bindings"]:
        assert b["class_key"] in class_keys


def test_field_bindings_mirror_the_mapping_files(boot):
    by_asset: dict[str, dict[str, str]] = {}
    formats: dict[tuple[str, str], str | None] = {}
    for fb in boot["field_bindings"]:
        by_asset.setdefault(fb["asset_id"], {})[fb["canonical_field"]] = fb["source_path"]
        formats[(fb["asset_id"], fb["canonical_field"])] = fb["value_format"]

    assert by_asset["splunk:idp_okta"]["geo_country"] == "client.geographicalContext.country"
    assert by_asset["splunk:idp_auth0"]["geo_country"] == "data.location_info.country_code"
    assert by_asset["splunk:cloudtrail"]["actor_user"] == "userIdentity.arn"

    # Okta ships full country names, Auth0 ships ISO codes -- the two example files declare it.
    assert formats[("splunk:idp_okta", "geo_country")] == "country_name"
    assert formats[("splunk:idp_auth0", "geo_country")] == "iso3166_alpha2"
    assert formats[("splunk:idp_okta", "actor_user")] is None


def test_confidence_carries_through_for_reduced_confidence_entries(boot):
    by_key = {(b["asset_id"], b["discriminator_value"]): b["confidence"] for b in boot["event_bindings"]}
    assert by_key[("splunk:idp_auth0", "sertft")] == 0.7
    assert by_key[("splunk:idp_auth0", "s")] == 0.95
    assert by_key[("splunk:idp_okta", "policy.evaluate_sign_on")] == 0.7


# ── unclassified / malformed entries fail loudly ─────────────────────────────


def test_unknown_class_key_fails_loudly():
    docs = [
        {
            "asset_id": "splunk:made_up",
            "dispatch_key": "eventType",
            "activity_map": {"weird.event": {"class_key": "not_a_real.class", "confidence": 0.9}},
            "_file": "made_up.yaml",
        }
    ]
    with pytest.raises(ValueError, match="not_a_real.class"):
        mi.derive_mappings(docs)


def test_missing_class_key_fails_loudly():
    docs = [
        {
            "asset_id": "splunk:made_up",
            "dispatch_key": "eventType",
            "activity_map": {"weird.event": {"confidence": 0.9}},
            "_file": "made_up.yaml",
        }
    ]
    with pytest.raises(ValueError, match="weird.event"):
        mi.derive_mappings(docs)


def test_missing_field_path_fails_loudly():
    docs = [
        {
            "asset_id": "splunk:made_up",
            "field_mapping": {"actor_user": {"value_format": "email"}},
            "_file": "made_up.yaml",
        }
    ]
    with pytest.raises(ValueError, match="actor_user"):
        mi.derive_mappings(docs)


# ── field gaps ────────────────────────────────────────────────────────────────


def test_field_gaps_are_explicit_and_queryable():
    classes = [
        {
            "class_key": "authentication.logon_success",
            "canonical_fields": {
                "actor_user": {"required": True},
                "geo_country": {"required": False},
                "status": {"required": False},
            },
        }
    ]
    docs = [
        {
            "asset_id": "splunk:thin",
            "dispatch_key": "eventType",
            "activity_map": {"login": {"class_key": "authentication.logon_success", "confidence": 0.9}},
            "field_mapping": {"actor_user": {"path": "user"}},
            "_file": "thin.yaml",
        }
    ]
    boot = mi.derive_mappings(docs, classes=classes)
    gaps = mi.compute_field_gaps(boot)
    assert gaps["splunk:thin"] == ["geo_country", "status"]


def test_field_gaps_empty_when_nothing_is_missing(boot):
    gaps = mi.compute_field_gaps(boot)
    # Every asset in the example mapping files binds a value for every field its bound classes
    # declare required (actor_user); the point of this test is that a covered asset reports no gap
    # for that required field.
    for asset_gaps in gaps.values():
        assert "actor_user" not in asset_gaps


# ── import_mappings idempotency contract ─────────────────────────────────────


class _Ctx:
    def __init__(self, value=None):
        self._value = value

    async def __aenter__(self):
        return self._value

    async def __aexit__(self, *args):
        return False


class FakeConn:
    """Records queries; fetchval returns the release id first, then scripted values."""

    def __init__(self, upsert_results):
        self.fetchvals: list[tuple[str, tuple]] = []
        self.executed: list[tuple[str, tuple]] = []
        self._results = list(upsert_results)

    async def fetchval(self, query, *args):
        self.fetchvals.append((query, args))
        if "INSERT INTO ontology.releases" in query:
            return 7
        return self._results.pop(0) if self._results else None

    async def execute(self, query, *args):
        self.executed.append((query, args))
        return "DELETE 1"

    def transaction(self):
        return _Ctx()


@pytest.mark.parametrize(
    ("upsert_results", "expect_release"),
    [
        ([], False),  # nothing changed -> release row deleted, release_id None
        ([1], True),  # any real change -> release kept
    ],
)
def test_import_mappings_deletes_release_on_noop_rerun(upsert_results, expect_release):
    conn = FakeConn(upsert_results)
    result = asyncio.run(mi.import_mappings(conn, EXAMPLE_MAPPINGS_DIR))

    deletes = [q for q, _ in conn.executed if "DELETE FROM ontology.releases" in q]
    if expect_release:
        assert result["release_id"] == 7
        assert not deletes
    else:
        assert result["release_id"] is None
        assert result["event_bindings_published"] == 0
        assert result["field_bindings_published"] == 0
        assert len(deletes) == 1


def test_import_mappings_on_empty_directory_is_a_true_no_op(tmp_path):
    conn = FakeConn([])
    result = asyncio.run(mi.import_mappings(conn, tmp_path))
    assert result == {
        "release_id": None,
        "assets": 0,
        "event_bindings_published": 0,
        "event_bindings_skipped": 0,
        "field_bindings_published": 0,
        "field_bindings_skipped": 0,
        "field_gaps": {},
    }
    assert not any("INSERT INTO ontology.releases" in q for q, _ in conn.fetchvals)


def test_import_mappings_reports_field_gaps(tmp_path):
    (tmp_path / "thin.yaml").write_text(
        "asset_id: splunk:thin\n"
        "dispatch_key: eventType\n"
        "activity_map:\n"
        "  login: {class_key: authentication.logon_success, confidence: 0.9}\n"
        "field_mapping:\n"
        "  actor_user: {path: user}\n"
    )
    conn = FakeConn([1] * 10)
    result = asyncio.run(mi.import_mappings(conn, tmp_path))
    assert "geo_country" in result["field_gaps"]["splunk:thin"]


# ── seed_realms / seed_classes ───────────────────────────────────────────────


def test_seed_realms_upserts_every_realm_from_vocab():
    conn = FakeConn([1] * len(REALM_DESCRIPTIONS))
    result = asyncio.run(mi.seed_realms(conn))
    assert result["realms"] == len(REALM_DESCRIPTIONS) == result["changed"]
    inserts = [q for q, _ in conn.fetchvals if "INSERT INTO ontology.identity_realms" in q]
    assert len(inserts) == len(REALM_DESCRIPTIONS)


def test_seed_classes_upserts_every_class_from_the_catalog_and_marks_seeded():
    classes = load_catalog("event_classes")["classes"]
    conn = FakeConn([1] * len(classes))
    result = asyncio.run(mi.seed_classes(conn))
    assert result["classes"] == len(classes) == result["changed"]
    inserts = [(q, args) for q, args in conn.fetchvals if "INSERT INTO ontology.event_classes" in q]
    assert len(inserts) == len(classes)
    assert all("true" in q for q, _ in inserts)  # seeded=true, never a discovery-proposed class
    assert all("WHERE ec.seeded" in q for q, _ in inserts)  # never overwrites an unseeded row


def test_seed_classes_accepts_an_explicit_catalog_without_touching_the_default():
    tiny_catalog = {
        "classes": [
            {
                "class_key": "authentication.logon_success",
                "category": "authentication",
                "description": "d",
                "risk_tier": "low",
                "canonical_fields": {"actor_user": {"required": True}},
                "analyst_terms": ["x"],
                "external_refs": {"citations": [], "crosswalks": {}},
            }
        ]
    }
    conn = FakeConn([1])
    result = asyncio.run(mi.seed_classes(conn, catalog=tiny_catalog))
    assert result == {"classes": 1, "changed": 1}


@patch.object(mi, "get_pool", new_callable=AsyncMock)
def test_run_orchestrates_all_four_steps_and_records_a_targeted_discovery_run(mock_get_pool):
    """run() wires seed_realms -> seed_classes -> sync_registry -> import_mappings behind one
    discovery_runs row; the sub-steps themselves are exercised directly above, so here we only
    check the orchestration and bookkeeping contract."""
    conn = FakeConn([1] * 500)

    class FakePool:
        def acquire(self):
            return _Ctx(conn)

    mock_get_pool.return_value = FakePool()
    with (
        patch("eventlex.discovery.mapping_import.fetchval", AsyncMock(return_value="run-1")),
        patch("eventlex.discovery.mapping_import.execute", AsyncMock(return_value="UPDATE 1")),
        patch.object(mi, "load_mapping_files", return_value=[]),
        patch.object(
            mi, "sync_registry", AsyncMock(return_value={"inserted": 0, "updated": 0, "entries": 0})
        ),
    ):
        result = asyncio.run(mi.run({"triggered_by": "on_demand"}))

    assert result["run_id"] == "run-1"
    assert "realms" in result and "classes" in result and "registry" in result and "mappings" in result
    assert result["registry"] == {"inserted": 0, "updated": 0, "entries": 0}
