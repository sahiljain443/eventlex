"""Tests for eventlex.normalize — jsonpath resolution, mapping-file loading, canonical-column
derivation (field authority order: published bindings -> mapping file -> built-in default), and the
normalizer's published-bindings loader / cache.
"""

from __future__ import annotations

import asyncio
import sys
import types
from pathlib import Path

import pytest

from eventlex.normalize import bindings as fb
from eventlex.normalize.derive import (
    derive_columns,
    derive_columns_with_provenance,
    mapping_provenance,
    normalize_country,
    parse_ip,
)
from eventlex.normalize.jsonpath import resolve_first, resolve_jsonpath
from eventlex.normalize.mappings import field_paths, has_mapping, load_mapping, value_formats

REPO_ROOT = Path(__file__).resolve().parents[1]
EXAMPLE_MAPPINGS_DIR = REPO_ROOT / "mappings"


@pytest.fixture(autouse=True)
def _mappings_dir(monkeypatch):
    monkeypatch.setenv("EVENTLEX_MAPPINGS_DIR", str(EXAMPLE_MAPPINGS_DIR))


# ── jsonpath ──────────────────────────────────────────────────────────────────


class TestJsonpath:
    def test_dotted_path(self):
        assert resolve_jsonpath({"a": {"b": {"c": 1}}}, "a.b.c") == 1
        assert resolve_jsonpath({"a": {"b": None}}, "a.b.c") is None
        assert resolve_jsonpath({"a": 1}, "a.b") is None
        assert resolve_jsonpath({}, "") is None

    def test_array_traversal(self):
        obj = {"target": [{"alternateId": "a@example.com"}, {"alternateId": "b@example.com"}]}
        assert resolve_jsonpath(obj, "target[].alternateId") == ["a@example.com", "b@example.com"]
        assert resolve_jsonpath({"target": "not-a-list"}, "target[].alternateId") is None
        assert resolve_jsonpath({"other": []}, "target[].alternateId") is None

    def test_array_traversal_with_no_remaining_path_returns_the_array(self):
        obj = {"events": [{"name": "edit"}, {"name": "view"}]}
        assert resolve_jsonpath(obj, "events[]") == obj["events"]

    def test_resolve_first_takes_first_non_empty(self):
        raw = {"user": "", "user_name": "alice", "src": "10.0.0.1"}
        assert resolve_first(raw, ["user", "user_name"]) == "alice"
        assert resolve_first(raw, "src") == "10.0.0.1"
        assert resolve_first(raw, ["nope", "missing"]) is None
        assert resolve_first(raw, []) is None


# ── mapping-file loading ─────────────────────────────────────────────────────


class TestMappingsLoader:
    def test_load_mapping_by_asset_id(self):
        doc = load_mapping("splunk:idp_okta")
        assert doc["dispatch_key"] == "eventType"
        assert doc["activity_map"]["user.session.start"]["class_key"] == "authentication.session_start"

    def test_has_mapping(self):
        assert has_mapping("splunk:idp_auth0")
        assert not has_mapping("splunk:does_not_exist")

    def test_unknown_asset_raises_keyerror(self):
        with pytest.raises(KeyError, match="does_not_exist"):
            load_mapping("splunk:does_not_exist")

    def test_field_paths_and_value_formats(self):
        paths = field_paths("splunk:idp_auth0")
        assert paths["actor_user"] == "data.user_name"
        assert paths["geo_country"] == "data.location_info.country_code"
        formats = value_formats("splunk:idp_auth0")
        assert formats["geo_country"] == "iso3166_alpha2"
        assert "actor_user" not in formats


# ── derive: bindings outrank the mapping file, which outranks the default ───


class TestBindingsFirst:
    RAW = {
        "data": {
            "type": "s",
            "ip": "1.2.3.4",
            "user_name": "alice@example.com",
            "location_info": {"country_code": "US", "country_name": "United States"},
        },
        "identity": {"login": "alice.alt"},
    }

    def test_binding_outranks_mapping_and_is_recorded(self):
        cols, via = derive_columns_with_provenance(
            "splunk:idp_auth0",
            self.RAW,
            bindings={"actor_user": {"source_path": "identity.login", "value_format": "email"}},
        )
        assert cols["actor_user"] == "alice.alt" and via["actor_user"] == "binding"
        assert cols["src_ip"] == "1.2.3.4" and via["src_ip"] == "mapping"

    def test_unresolved_binding_falls_through_to_mapping(self):
        cols, via = derive_columns_with_provenance(
            "splunk:idp_auth0", self.RAW, bindings={"actor_user": "not.here"}
        )
        assert cols["actor_user"] == "alice@example.com" and via["actor_user"] == "mapping"

    def test_binding_adds_a_column_the_mapping_file_lacks(self):
        cols, via = derive_columns_with_provenance(
            "splunk:app_access_log",
            {"remote_addr": "9.9.9.9", "endpoint": "/x"},
            bindings={"geo_country": "geo.cc"},
        )
        assert "geo_country" in cols and cols["geo_country"] is None  # declared but absent on this event
        assert "geo_country" not in via

    def test_default_asset_provenance(self):
        cols, via = derive_columns_with_provenance("splunk:unknown_scope_x", {"user": "u", "src": "10.0.0.1"})
        assert cols["actor_user"] == "u" and cols["src_ip"] == "10.0.0.1"
        assert via == {"actor_user": "default", "src_ip": "default"}

    def test_mapping_provenance_summary(self):
        prov = mapping_provenance(
            "splunk:idp_auth0", bindings={"geo_country": "data.location_info.country_code"}
        )
        assert prov["binding"] == ["geo_country"]
        assert "actor_user" in prov["mapping"]
        assert prov["default"] == []

        prov = mapping_provenance("splunk:unknown_scope_x")
        assert prov["mapping"] == []
        assert "actor_user" in prov["default"]


# ── value normalization ───────────────────────────────────────────────────────


class TestValueNormalization:
    def test_country_names_and_codes(self):
        assert normalize_country("United States") == "US"
        assert normalize_country("us") == "US"
        assert normalize_country("Russian Federation") == "RU"
        assert normalize_country("India") == "IN"
        assert normalize_country("Atlantis") == "Atlantis"
        assert normalize_country("") is None

    def test_geo_country_normalized_regardless_of_source_shape(self):
        # Okta-shaped raw: full country name -> ISO code.
        okta = {
            "eventType": "user.session.start",
            "actor": {"alternateId": "a"},
            "client": {"ipAddress": "10.1.1.1", "geographicalContext": {"country": "United States"}},
        }
        assert derive_columns("splunk:idp_okta", okta)["geo_country"] == "US"

        # Auth0-shaped raw: ISO code passes through unchanged.
        auth0 = {"data": {"type": "s", "location_info": {"country_code": "IN"}}}
        assert derive_columns("splunk:idp_auth0", auth0)["geo_country"] == "IN"

    def test_ip_port_and_brackets_stripped(self):
        assert parse_ip("10.0.0.1:443") == "10.0.0.1"
        assert parse_ip("[2001:db8::1]:8443") == "2001:db8::1"
        assert parse_ip("not an ip") is None


# ── published bindings loader (eventlex.normalize.bindings) ──────────────────


class TestPublishedBindingsLoader:
    def _stub_db(self, rows, calls):
        async def fetch(sql, *args):
            calls.append((sql, args))
            return rows

        return types.SimpleNamespace(fetch=fetch)

    def test_loads_asset_wide_published_bindings_and_caches(self, monkeypatch):
        fb.clear_cache()
        calls: list = []
        rows = [
            {
                "binding_id": "b1",
                "canonical_field": "geo_country",
                "source_path": "data.location_info.country_code",
                "value_format": "iso3166_alpha2",
            },
            {
                "binding_id": "b2",
                "canonical_field": "geo_country",
                "source_path": "dup.path",
                "value_format": None,
            },
        ]
        monkeypatch.setitem(sys.modules, "eventlex.db", self._stub_db(rows, calls))
        out = asyncio.run(fb.load_published("splunk:idp_auth0", now=1000.0))
        assert out == {
            "geo_country": {
                "source_path": "data.location_info.country_code",
                "value_format": "iso3166_alpha2",
                "binding_id": "b1",
            }
        }
        assert "status = 'published' AND class_key IS NULL" in calls[0][0]
        assert calls[0][1] == ("splunk:idp_auth0",)
        # cached within the TTL, refetched after it
        asyncio.run(fb.load_published("splunk:idp_auth0", now=1200.0))
        assert len(calls) == 1
        asyncio.run(fb.load_published("splunk:idp_auth0", now=1000.0 + fb.CACHE_TTL_S + 1))
        assert len(calls) == 2

    def test_db_failure_is_empty_and_briefly_cached(self, monkeypatch):
        fb.clear_cache()
        calls: list = []

        async def boom(sql, *args):
            calls.append(sql)
            raise RuntimeError("relation ontology.field_bindings does not exist")

        monkeypatch.setitem(sys.modules, "eventlex.db", types.SimpleNamespace(fetch=boom))
        assert asyncio.run(fb.load_published("datadog:auth0", now=10.0)) == {}
        assert asyncio.run(fb.load_published("datadog:auth0", now=20.0)) == {}
        assert len(calls) == 1
        assert asyncio.run(fb.load_published("datadog:auth0", now=10.0 + fb.ERROR_TTL_S + 1)) == {}
        assert len(calls) == 2

    def test_flag_gates_bindings_for(self, monkeypatch):
        fb.clear_cache()
        monkeypatch.delenv("EVENTLEX_NORMALIZER_BINDINGS_ENABLED", raising=False)
        assert asyncio.run(fb.bindings_for("splunk", "auth0")) == {}
        monkeypatch.setenv("EVENTLEX_NORMALIZER_BINDINGS_ENABLED", "true")
        calls: list = []
        monkeypatch.setitem(sys.modules, "eventlex.db", self._stub_db([], calls))
        assert asyncio.run(fb.bindings_for("splunk", "auth0")) == {}
        assert calls and calls[0][1] == ("splunk:idp_auth0",)

    def test_asset_id_helper(self):
        assert fb.asset_id("splunk", "auth0") == "splunk:idp_auth0"
