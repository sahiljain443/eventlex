"""Tests for eventlex.resolver — the compiler-facing reads over the ontology.

Contract under test:
  - disambiguation_block: renders verified knowledge grouped by class, carries value_format
    warnings and risk/crosswalk tags, respects the truncation caps, and is "" whenever there is
    nothing trustworthy to say.
  - advisory_field_check: soft by contract — flags unknown discriminator values and value-format
    mismatches, and NEVER raises, even on malformed artifacts.
  - bindings_used: snapshots exactly the bindings the artifact leaned on.
  - fail-open: ontology_context / shadow_source_comparison / select_leg_source / pin_consumer /
    drift_for_consumer return None/[] on any DB failure instead of surfacing it to the consumer.
  - pick_source / pick_source_by_concepts / select_leg_source* are N-source: any number of
    candidate sources, an explicit list or the registered adapters.
  - record_binding_usage / pin_consumer / drift_for_consumer read/write ontology.consumer_pins and
    ontology.binding_usage through eventlex.db.
"""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta

import pytest

from eventlex import resolver
from eventlex.sources import BaseAdapter, register_adapter, unregister_all


@pytest.fixture(autouse=True)
def _clean_resolver_state():
    """Every test starts from a bare adapter registry and no facet override, and leaves one."""
    unregister_all()
    resolver.configure_override(None)
    yield
    unregister_all()
    resolver.configure_override(None)


def _ctx() -> dict:
    """A representative context: splunk:idp (external) + splunk:corp (internal) assets."""
    ts = datetime(2026, 1, 15, tzinfo=UTC)
    return {
        "release_id": 7,
        "assets": {
            "splunk:idp": {
                "identity_realm": "external",
                "last_verified_at": ts,
                "event_bindings": [
                    {
                        "binding_id": "eb-1",
                        "asset_id": "splunk:idp",
                        "discriminator_field": "data.type",
                        "discriminator_value": "s",
                        "class_key": "authentication.logon_success",
                        "confidence": 0.95,
                        "last_verified_at": ts,
                        "risk_tier": None,
                        "crosswalks": {},
                    },
                    {
                        "binding_id": "eb-2",
                        "asset_id": "splunk:idp",
                        "discriminator_field": "data.type",
                        "discriminator_value": "f",
                        "class_key": "authentication.logon_failure",
                        "confidence": 0.95,
                        "last_verified_at": ts,
                        "risk_tier": "high",
                        "crosswalks": {"peer_tool": "Suspicious Login"},
                    },
                    {
                        "binding_id": "eb-3",
                        "asset_id": "splunk:idp",
                        "discriminator_field": "data.type",
                        "discriminator_value": "fu",
                        "class_key": "authentication.logon_failure",
                        "confidence": 0.9,
                        "last_verified_at": ts,
                        "risk_tier": None,
                        "crosswalks": {},
                    },
                ],
                "field_bindings": [
                    {
                        "binding_id": "fb-1",
                        "asset_id": "splunk:idp",
                        "class_key": None,
                        "canonical_field": "actor_user",
                        "source_path": "data.user_name",
                        "value_format": None,
                        "coverage_ratio": 1.0,
                        "confidence": 0.95,
                        "last_verified_at": ts,
                    },
                    {
                        "binding_id": "fb-2",
                        "asset_id": "splunk:idp",
                        "class_key": None,
                        "canonical_field": "geo_country",
                        "source_path": "data.geoip.country_code",
                        "value_format": "iso3166_alpha2",
                        "coverage_ratio": 0.92,
                        "confidence": 0.9,
                        "last_verified_at": ts,
                    },
                ],
            },
            "splunk:corp": {
                "identity_realm": "internal",
                "last_verified_at": ts,
                "event_bindings": [
                    {
                        "binding_id": "eb-4",
                        "asset_id": "splunk:corp",
                        "discriminator_field": "eventType",
                        "discriminator_value": "user.session.start",
                        "class_key": "authentication.logon_success",
                        "confidence": 0.95,
                        "last_verified_at": ts,
                        "risk_tier": None,
                        "crosswalks": {},
                    },
                ],
                "field_bindings": [
                    {
                        "binding_id": "fb-3",
                        "asset_id": "splunk:corp",
                        "class_key": None,
                        "canonical_field": "geo_country",
                        "source_path": "client.geographicalContext.country",
                        "value_format": "country_name",
                        "coverage_ratio": 0.8,
                        "confidence": 0.9,
                        "last_verified_at": ts,
                    },
                ],
            },
        },
    }


# ── disambiguation_block ─────────────────────────────────────────────────────


def test_block_groups_values_by_class_and_names_realm():
    block = resolver.disambiguation_block(_ctx())
    assert "release #7" in block
    assert "splunk:idp — identity realm: external" in block
    # Both logon_failure values grouped on one class line.
    assert 'authentication.logon_failure ← data.type IN ("f", "fu")' in block
    assert 'authentication.logon_success ← data.type IN ("s")' in block
    assert "actor_user → data.user_name" in block


def test_block_carries_value_format_warning():
    block = resolver.disambiguation_block(_ctx())
    assert "VALUE FORMAT: iso3166_alpha2" in block
    assert "VALUE FORMAT: country_name" in block


def test_block_renders_risk_tag_and_crosswalk_label():
    block = resolver.disambiguation_block(_ctx())
    assert '[risk high · peer_tool "Suspicious Login"]' in block
    assert "HIGH-RISK BEHAVIOURS on this source (per the class catalog's risk tiers)" in block
    assert 'A class tagged peer_tool "x" is the same behaviour' in block


def test_block_omits_crosswalk_note_when_none_present():
    ctx = _ctx()
    ctx["assets"]["splunk:idp"]["event_bindings"][1]["crosswalks"] = {}
    block = resolver.disambiguation_block(ctx)
    assert "A class tagged" not in block
    assert "HIGH-RISK BEHAVIOURS" in block  # risk tier alone still renders the generic line


def test_block_empty_for_none_or_bindingless_ctx():
    assert resolver.disambiguation_block(None) == ""
    empty = {
        "release_id": 3,
        "assets": {
            "splunk:idp": {
                "identity_realm": None,
                "last_verified_at": None,
                "event_bindings": [],
                "field_bindings": [],
            }
        },
    }
    assert resolver.disambiguation_block(empty) == ""


def test_block_truncates_field_bindings_and_says_so():
    ctx = _ctx()
    a = ctx["assets"]["splunk:idp"]
    a["field_bindings"] = [
        {
            "binding_id": f"fb-{i}",
            "asset_id": "splunk:idp",
            "class_key": None,
            "canonical_field": f"field_{i}",
            "source_path": f"data.f{i}",
            "value_format": None,
            "coverage_ratio": None,
            "confidence": None,
            "last_verified_at": None,
        }
        for i in range(resolver.MAX_FIELDS_PER_ASSET + 5)
    ]
    block = resolver.disambiguation_block(ctx)
    assert "5 more field bindings omitted" in block


# ── analyst knowledge: caveats, source notes, identity joins ─────────────────


def test_block_renders_field_caveat_asset_notes_and_identity_joins():
    ctx = _ctx()
    ctx["assets"]["splunk:hr_portal"] = {
        "identity_realm": "external",
        "last_verified_at": None,
        "analyst_notes": "c_ip is the load balancer, not the client.",
        "event_bindings": [],
        "field_bindings": [
            {
                "binding_id": "fb-9",
                "asset_id": "splunk:hr_portal",
                "class_key": None,
                "canonical_field": "src_ip",
                "source_path": "c_ip",
                "value_format": "ip_address",
                "coverage_ratio": 1.0,
                "confidence": 0.95,
                "last_verified_at": None,
                "caveat": "three fixed RFC1918 load-balancer nodes; never use for actor attribution",
            },
        ],
    }
    ctx["identity_links"] = [
        {
            "link_id": "l-1",
            "from_asset_id": "splunk:hr_portal",
            "from_canonical_field": "actor_user",
            "to_asset_id": "splunk:idp",
            "to_canonical_field": "actor_user",
            "confidence": 0.95,
            "rationale": "cs_username = data.user_name (email); 3 users spot-checked",
        },
    ]
    block = resolver.disambiguation_block(ctx)
    assert "=== splunk:hr_portal — identity realm: external ===" in block
    assert "Source notes" in block and "c_ip is the load balancer" in block
    assert "src_ip → c_ip" in block and "CAVEAT: three fixed RFC1918" in block
    assert "Cross-asset identity joins" in block
    assert "splunk:hr_portal.actor_user = splunk:idp.actor_user — cs_username = data.user_name" in block


def test_block_renders_asset_with_notes_but_no_bindings():
    ctx = {
        "release_id": 1,
        "assets": {
            "splunk:x": {
                "identity_realm": None,
                "last_verified_at": None,
                "analyst_notes": "read me first",
                "event_bindings": [],
                "field_bindings": [],
            }
        },
    }
    block = resolver.disambiguation_block(ctx)
    assert "=== splunk:x ===" in block and "read me first" in block


def test_block_ignores_blank_notes_caveats_and_missing_keys():
    ctx = _ctx()  # legacy shape: no notes / links keys at all
    assert "Source notes" not in resolver.disambiguation_block(ctx)
    ctx["assets"]["splunk:idp"]["analyst_notes"] = "   "
    ctx["assets"]["splunk:idp"]["field_bindings"][0]["caveat"] = ""
    ctx["identity_links"] = []
    block = resolver.disambiguation_block(ctx)
    assert "Source notes" not in block and "CAVEAT" not in block and "identity joins" not in block


def test_block_caps_notes_caveats_and_join_count():
    ctx = _ctx()
    ctx["assets"]["splunk:idp"]["analyst_notes"] = "n" * 5000
    ctx["assets"]["splunk:idp"]["field_bindings"][0]["caveat"] = "c" * 5000
    ctx["identity_links"] = [
        {
            "link_id": f"l-{i}",
            "from_asset_id": "splunk:a",
            "from_canonical_field": "actor_user",
            "to_asset_id": f"splunk:b{i}",
            "to_canonical_field": "actor_user",
            "confidence": 0.9,
            "rationale": None,
        }
        for i in range(resolver.MAX_IDENTITY_LINKS + 3)
    ]
    block = resolver.disambiguation_block(ctx)
    assert "n" * resolver.MAX_NOTES_CHARS in block and "n" * (resolver.MAX_NOTES_CHARS + 1) not in block
    assert "c" * resolver.MAX_CAVEAT_CHARS in block and "c" * (resolver.MAX_CAVEAT_CHARS + 1) not in block
    assert "3 more joins omitted" in block


# ── advisory_field_check: discriminator values ───────────────────────────────


def _artifact(
    fragment: str = "data.type=s", sql: str = "", scope: str = "idp", source: str = "splunk"
) -> dict:
    return {
        "scope_predicates": {source: {scope: fragment}},
        "candidate_sql": sql,
        "required_raw_paths": {},
    }


def test_known_discriminator_value_passes():
    issues = resolver.advisory_field_check(_artifact("data.type=s OR data.type=f"), _ctx())
    assert issues == []


def test_unknown_discriminator_value_flagged():
    issues = resolver.advisory_field_check(_artifact("data.type=slo"), _ctx())
    assert len(issues) == 1
    assert "ontology_unknown_event_type" in issues[0]
    assert "'slo'" in issues[0]


def test_in_list_values_checked():
    issues = resolver.advisory_field_check(_artifact("data.type IN (s, f, zzz)"), _ctx())
    assert len(issues) == 1 and "'zzz'" in issues[0]


def test_glob_values_skipped():
    issues = resolver.advisory_field_check(_artifact("data.type=gd_*"), _ctx())
    assert issues == []


def test_datadog_facet_syntax_checked():
    ctx = _ctx()
    ctx["assets"]["datadog:idp"] = ctx["assets"].pop("splunk:idp")
    for b in ctx["assets"]["datadog:idp"]["event_bindings"]:
        b["asset_id"] = "datadog:idp"
    issues = resolver.advisory_field_check(_artifact("@data.type:(s OR nope)", source="datadog"), ctx)
    assert len(issues) == 1 and "'nope'" in issues[0]


def test_unbound_scope_produces_no_advisory():
    # The rule targets a scope the ontology knows nothing about → silence.
    issues = resolver.advisory_field_check(_artifact("whatever=x", scope="billing"), _ctx())
    assert issues == []


# ── advisory_field_check: value formats (geo_country class of bug) ──────────


def test_iso_scope_with_full_name_literal_flagged():
    art = _artifact(sql="SELECT e.event_id FROM x WHERE e.geo_country = 'Russia'")
    issues = resolver.advisory_field_check(art, _ctx())
    fmt = [i for i in issues if "ontology_value_format_mismatch" in i]
    # splunk:idp carries ISO alpha-2 codes; 'Russia' can never match there.
    assert any("splunk:idp" in i and "'Russia'" in i for i in fmt)


def test_full_name_scope_with_iso_literal_flagged():
    art = _artifact(sql="SELECT e.event_id FROM x WHERE e.geo_country IN ('RU', 'IR')")
    issues = resolver.advisory_field_check(art, _ctx())
    fmt = [i for i in issues if "ontology_value_format_mismatch" in i]
    assert any("splunk:corp" in i and "'RU'" in i for i in fmt)


def test_cross_scope_format_divergence_flagged():
    # idp = iso3166_alpha2, corp = country_name → a single literal can't match both.
    art = _artifact(sql="SELECT e.event_id FROM x WHERE e.geo_country = 'RU'")
    issues = resolver.advisory_field_check(art, _ctx())
    assert any("ontology_value_format_divergence" in i for i in issues)


def test_matching_literal_not_flagged():
    ctx = _ctx()
    del ctx["assets"]["splunk:corp"]  # keep only the ISO-format scope
    art = _artifact(sql="SELECT e.event_id FROM x WHERE e.geo_country = 'RU'")
    issues = resolver.advisory_field_check(art, ctx)
    assert not any("ontology_value_format" in i for i in issues)


def _single_field_ctx(canonical_field: str, value_format: str, asset_id: str = "splunk:host") -> dict:
    return {
        "release_id": 1,
        "assets": {
            asset_id: {
                "identity_realm": None,
                "last_verified_at": None,
                "event_bindings": [],
                "field_bindings": [
                    {
                        "binding_id": "fb-x",
                        "asset_id": asset_id,
                        "class_key": None,
                        "canonical_field": canonical_field,
                        "source_path": "raw.path",
                        "value_format": value_format,
                        "coverage_ratio": None,
                        "confidence": None,
                        "last_verified_at": None,
                    },
                ],
            }
        },
    }


def test_value_format_also_judges_ip_email_and_uuid():
    ip_ctx = _single_field_ctx("src_ip", "ip_address")
    bad = resolver.advisory_field_check(
        _artifact(sql="SELECT e.event_id FROM x WHERE e.src_ip = 'not-an-ip'"), ip_ctx
    )
    assert any("ontology_value_format_mismatch" in i for i in bad)
    ok = resolver.advisory_field_check(
        _artifact(sql="SELECT e.event_id FROM x WHERE e.src_ip = '10.0.0.5'"), ip_ctx
    )
    assert ok == []

    email_ctx = _single_field_ctx("actor_email", "email")
    bad = resolver.advisory_field_check(
        _artifact(sql="SELECT e.event_id FROM x WHERE e.actor_email = 'not-an-email'"), email_ctx
    )
    assert any("ontology_value_format_mismatch" in i for i in bad)
    ok = resolver.advisory_field_check(
        _artifact(sql="SELECT e.event_id FROM x WHERE e.actor_email = 'user@example.com'"), email_ctx
    )
    assert ok == []

    uuid_ctx = _single_field_ctx("session_id", "uuid")
    bad = resolver.advisory_field_check(
        _artifact(sql="SELECT e.event_id FROM x WHERE e.session_id = 'not-a-uuid'"), uuid_ctx
    )
    assert any("ontology_value_format_mismatch" in i for i in bad)
    ok = resolver.advisory_field_check(
        _artifact(sql="SELECT e.event_id FROM x WHERE e.session_id = 'a1b2c3d4-e5f6-4a1b-9c2d-3e4f5a6b7c8d'"),
        uuid_ctx,
    )
    assert ok == []


# ── advisory_field_check: never raises ───────────────────────────────────────


def test_advisory_never_raises_on_garbage():
    garbage_artifacts = [
        {},
        {"scope_predicates": "not a dict", "candidate_sql": 12},
        {"scope_predicates": {"splunk": "nope"}, "candidate_sql": None},
        {"scope_predicates": {"splunk": {"idp": ["list?!"]}}},
    ]
    for art in garbage_artifacts:
        assert isinstance(resolver.advisory_field_check(art, _ctx()), list)
    assert resolver.advisory_field_check({"scope_predicates": {}}, None) == []


def test_advisory_output_capped():
    ctx = _ctx()
    frag = " OR ".join(f"data.type=bogus{i}" for i in range(30))
    issues = resolver.advisory_field_check(_artifact(frag), ctx)
    assert len(issues) == resolver.MAX_ADVISORY_ISSUES + 1
    assert "ontology_advisory_truncated" in issues[-1]


# ── bindings_used ────────────────────────────────────────────────────────────


def test_bindings_used_matches_fragment_sql_and_raw_paths():
    art = {
        "scope_predicates": {"splunk": {"idp": "data.type=s OR data.type=fu"}},
        "candidate_sql": (
            "SELECT e.event_id, e.actor_user FROM events.events_staging e "
            "WHERE e.raw#>>'{data,user_name}' IS NOT NULL"
        ),
        "required_raw_paths": {"idp": ["data.user_name"]},
    }
    used = resolver.bindings_used(art, _ctx())
    ids = {u["binding_id"] for u in used}
    assert "eb-1" in ids  # data.type=s in fragment
    assert "eb-3" in ids  # data.type=fu in fragment
    assert "eb-2" not in ids  # 'f' alone: substring of 'fu' would be wrong…
    assert "fb-1" in ids  # required_raw_paths + e.actor_user in SQL
    assert "fb-2" not in ids  # geo_country never referenced
    assert "eb-4" not in ids  # corp bindings untouched by this artifact
    for u in used:
        assert u["kind"] in ("event", "field") and u["fact"]


def test_bindings_used_fail_open_on_garbage():
    assert resolver.bindings_used({}, _ctx()) == []
    assert resolver.bindings_used({"candidate_sql": 5, "scope_predicates": 7}, _ctx()) == []
    assert resolver.bindings_used({"candidate_sql": "x"}, None) == []


# ── ontology_context ─────────────────────────────────────────────────────────

NOW = datetime(2026, 1, 15, tzinfo=UTC)


def test_ontology_context_fail_open(monkeypatch):
    async def boom(*_a, **_k):
        raise RuntimeError("no pool in unit tests")

    monkeypatch.setattr(resolver._db, "fetchval", boom)
    monkeypatch.setattr(resolver._db, "fetch", boom)
    assert asyncio.run(resolver.ontology_context([("splunk", "idp")])) is None
    assert asyncio.run(resolver.ontology_context([])) is None


def test_ontology_context_accepts_tuples_and_strings():
    async def fake_fetchval(*_a, **_k):
        return 1

    async def fake_fetch(query, *_a):
        if "telemetry_assets" in query:
            return [
                {
                    "asset_id": "splunk:idp",
                    "identity_realm": None,
                    "last_verified_at": None,
                    "analyst_notes": None,
                }
            ]
        return []

    import pytest as _pytest

    mp = _pytest.MonkeyPatch()
    try:
        mp.setattr(resolver._db, "fetchval", fake_fetchval)
        mp.setattr(resolver._db, "fetch", fake_fetch)
        ctx1 = asyncio.run(resolver.ontology_context([("splunk", "idp")]))
        assert ctx1 is not None and "splunk:idp" in ctx1["assets"]
        ctx2 = asyncio.run(resolver.ontology_context(["splunk:idp"]))
        assert ctx2 is not None and "splunk:idp" in ctx2["assets"]
        assert asyncio.run(resolver.ontology_context([])) is None
        # A tuple with a falsy element contributes no wanted id → short-circuits to None.
        assert asyncio.run(resolver.ontology_context([("", "idp")])) is None
    finally:
        mp.undo()


def test_ontology_context_none_when_no_matching_assets(monkeypatch):
    async def fake_fetchval(*_a, **_k):
        return 1

    async def fake_fetch(*_a, **_k):
        return []

    monkeypatch.setattr(resolver._db, "fetchval", fake_fetchval)
    monkeypatch.setattr(resolver._db, "fetch", fake_fetch)
    assert asyncio.run(resolver.ontology_context(["splunk:idp"])) is None


def test_ontology_context_shapes_risk_tier_and_crosswalks(monkeypatch):
    async def fake_fetchval(*_a, **_k):
        return 9

    async def fake_fetch(query, *_a):
        if "telemetry_assets" in query:
            return [
                {
                    "asset_id": "splunk:idp",
                    "identity_realm": "external",
                    "last_verified_at": NOW,
                    "analyst_notes": None,
                }
            ]
        if "event_bindings" in query:
            return [
                {
                    "binding_id": "eb-1",
                    "asset_id": "splunk:idp",
                    "discriminator_field": "data.type",
                    "discriminator_value": "f",
                    "class_key": "authentication.logon_failure",
                    "confidence": 0.9,
                    "last_verified_at": NOW,
                    "risk_tier": "high",
                    "crosswalks": '{"peer_tool": "Suspicious Login"}',
                },
            ]
        if "field_bindings" in query:
            return [
                {
                    "binding_id": "fb-1",
                    "asset_id": "splunk:idp",
                    "class_key": None,
                    "canonical_field": "actor_user",
                    "source_path": "data.user_name",
                    "value_format": None,
                    "coverage_ratio": 1.0,
                    "confidence": 0.9,
                    "last_verified_at": NOW,
                    "caveat": None,
                },
            ]
        return []  # identity_key_bindings

    monkeypatch.setattr(resolver._db, "fetchval", fake_fetchval)
    monkeypatch.setattr(resolver._db, "fetch", fake_fetch)
    ctx = asyncio.run(resolver.ontology_context(["splunk:idp"]))
    assert ctx["release_id"] == 9
    eb = ctx["assets"]["splunk:idp"]["event_bindings"][0]
    assert eb["risk_tier"] == "high"
    assert eb["crosswalks"] == {"peer_tool": "Suspicious Login"}
    assert ctx["identity_links"] == []


def test_ontology_context_tolerates_missing_crosswalks(monkeypatch):
    async def fake_fetchval(*_a, **_k):
        return 1

    async def fake_fetch(query, *_a):
        if "telemetry_assets" in query:
            return [
                {
                    "asset_id": "splunk:idp",
                    "identity_realm": None,
                    "last_verified_at": None,
                    "analyst_notes": None,
                }
            ]
        if "event_bindings" in query:
            return [
                {
                    "binding_id": "eb-1",
                    "asset_id": "splunk:idp",
                    "discriminator_field": "data.type",
                    "discriminator_value": "s",
                    "class_key": "authentication.logon_success",
                    "confidence": 0.9,
                    "last_verified_at": None,
                    "risk_tier": None,
                    "crosswalks": None,
                },
            ]
        return []

    monkeypatch.setattr(resolver._db, "fetchval", fake_fetchval)
    monkeypatch.setattr(resolver._db, "fetch", fake_fetch)
    ctx = asyncio.run(resolver.ontology_context(["splunk:idp"]))
    eb = ctx["assets"]["splunk:idp"]["event_bindings"][0]
    assert eb["crosswalks"] == {}


# ── shadow_source_comparison ──────────────────────────────────────────────────


def test_shadow_comparison_fail_open(monkeypatch):
    async def boom(*_a, **_k):
        raise RuntimeError("no pool in unit tests")

    monkeypatch.setattr(resolver._db, "fetch", boom)
    out = asyncio.run(
        resolver.shadow_source_comparison([("leg_1", "splunk", "idp")], sources=["splunk", "datadog"])
    )
    assert out is None
    assert asyncio.run(resolver.shadow_source_comparison([], sources=["splunk", "datadog"])) is None


# ── pick_source: two-source special case (drift-guard) ───────────────────────

_LADDER_NOW = datetime(2026, 9, 1, tzinfo=UTC)


def _stats(eb: int, fb: int, verified_days_ago: int | None):
    ts = None
    if verified_days_ago is not None:
        ts = _LADDER_NOW - timedelta(days=verified_days_ago)
    return {"event_bindings": eb, "field_bindings": fb, "last_verified_at": ts}


def test_pick_silent_when_ontology_knows_nothing_two_source():
    assert resolver.pick_source({}, now=_LADDER_NOW) is None
    assert (
        resolver.pick_source({"splunk": _stats(0, 0, None), "datadog": _stats(0, 0, None)}, now=_LADDER_NOW)
        is None
    )


def test_pick_one_sided_knowledge_wins_two_source():
    out = resolver.pick_source({"splunk": _stats(0, 0, None), "datadog": _stats(5, 3, 1)}, now=_LADDER_NOW)
    assert out["chosen"] == "datadog"
    assert "none for" in out["reason"] and "splunk" in out["reason"]


def test_pick_binding_dominance_needs_2x_two_source():
    # 10 vs 4 → dominance (≥2×) → splunk.
    out = resolver.pick_source({"splunk": _stats(7, 3, 20), "datadog": _stats(3, 1, 1)}, now=_LADDER_NOW)
    assert out["chosen"] == "splunk"
    # 6 vs 4 → comparable, both recently verified → too close to call.
    assert (
        resolver.pick_source({"splunk": _stats(4, 2, 1), "datadog": _stats(3, 1, 1)}, now=_LADDER_NOW) is None
    )


def test_pick_freshness_breaks_comparable_tie_two_source():
    out = resolver.pick_source({"splunk": _stats(4, 2, 30), "datadog": _stats(3, 2, 2)}, now=_LADDER_NOW)
    assert out["chosen"] == "datadog"
    assert "stale" in out["reason"]
    # Never-verified side loses to a fresh side.
    out = resolver.pick_source({"splunk": _stats(4, 2, None), "datadog": _stats(3, 2, 2)}, now=_LADDER_NOW)
    assert out["chosen"] == "datadog"


def test_pick_no_call_when_freshness_also_comparable_two_source():
    assert (
        resolver.pick_source({"splunk": _stats(4, 2, 9), "datadog": _stats(3, 2, 10)}, now=_LADDER_NOW)
        is None
    )


# ── pick_source: three-source generalization ─────────────────────────────────


def test_pick_dominance_three_source_ignores_weaker_third():
    out = resolver.pick_source(
        {"splunk": _stats(7, 3, 20), "datadog": _stats(3, 1, 5), "elastic": _stats(2, 1, 5)},
        now=_LADDER_NOW,
    )
    assert out["chosen"] == "splunk"


def test_pick_single_known_three_source():
    out = resolver.pick_source(
        {"splunk": _stats(0, 0, None), "datadog": _stats(0, 0, None), "elastic": _stats(4, 2, 3)},
        now=_LADDER_NOW,
    )
    assert out["chosen"] == "elastic"
    assert "none for" in out["reason"]
    assert "datadog" in out["reason"] and "splunk" in out["reason"]


def test_pick_freshness_tie_break_three_source():
    out = resolver.pick_source(
        {
            "splunk": _stats(4, 2, 30),  # stale
            "datadog": _stats(3, 2, 20),  # stale
            "elastic": _stats(3, 2, 2),  # fresh, uniquely so
        },
        now=_LADDER_NOW,
    )
    assert out["chosen"] == "elastic"
    assert "stale" in out["reason"]


def test_pick_tie_three_source_is_none():
    assert (
        resolver.pick_source(
            {"splunk": _stats(3, 2, 9), "datadog": _stats(3, 2, 9), "elastic": _stats(3, 2, 9)},
            now=_LADDER_NOW,
        )
        is None
    )


# ── select_leg_source / select_leg_source_by_needs: N-source plumbing ────────


def test_select_leg_source_fail_open(monkeypatch):
    async def boom(*_a, **_k):
        raise RuntimeError("no pool")

    monkeypatch.setattr(resolver._db, "fetch", boom)
    assert asyncio.run(resolver.select_leg_source("idp", sources=["splunk", "datadog"])) is None


def test_select_leg_source_none_with_fewer_than_two_candidates(monkeypatch):
    async def boom(*_a, **_k):
        raise AssertionError("must not query with fewer than two candidates")

    monkeypatch.setattr(resolver._db, "fetch", boom)
    assert asyncio.run(resolver.select_leg_source("idp", sources=["splunk"])) is None
    assert asyncio.run(resolver.select_leg_source("idp", sources=[])) is None


def test_select_leg_source_defaults_to_registered_adapters(monkeypatch):
    class _StubAdapter(BaseAdapter):
        def __init__(self, key):
            self.key = key

        def shape_expr(self, field, value):
            return None

        def exists_expr(self, path):
            return None

        def census(self, window_h=24):
            return []

        def sample(self, asset, expr, limit, *, window_h=24):
            return []

        def sample_stratified(self, asset, expr, per_bucket, *, buckets=6, window_h=24):
            return [], "x"

        def count(self, asset, expr, hours):
            return None

    register_adapter(_StubAdapter("splunk"))
    register_adapter(_StubAdapter("datadog"))

    async def fake_fetch(*_a, **_k):
        return [
            {
                "asset_id": "splunk:idp",
                "source": "splunk",
                "observed_volume_per_hour": None,
                "last_verified_at": None,
                "event_bindings": 0,
                "field_bindings": 0,
            },
            {
                "asset_id": "datadog:idp",
                "source": "datadog",
                "observed_volume_per_hour": None,
                "last_verified_at": None,
                "event_bindings": 6,
                "field_bindings": 4,
            },
        ]

    monkeypatch.setattr(resolver._db, "fetch", fake_fetch)
    out = asyncio.run(resolver.select_leg_source("idp"))  # no sources= → uses the registry
    assert out["chosen"] == "datadog"


def test_select_leg_source_by_needs_uses_concept_coverage_first(monkeypatch):
    async def fake_fetch(query, *_a):
        if "event_bindings" in query:
            return [{"asset_id": "datadog:idp", "class_key": "authentication.logon_success"}]
        if "field_bindings" in query:
            return [{"asset_id": "datadog:idp", "canonical_field": "geo_country", "class_key": None}]
        return []

    monkeypatch.setattr(resolver._db, "fetch", fake_fetch)
    needs = {"classes": set(), "fields": {"geo_country"}}
    out = asyncio.run(resolver.select_leg_source_by_needs("idp", needs, sources=["splunk", "datadog"]))
    assert out["chosen"] == "datadog"
    assert out["needs"] == {"classes": [], "fields": ["geo_country"]}


def test_select_leg_source_by_needs_falls_back_to_binding_ladder(monkeypatch):
    async def fake_fetch(query, *_a):
        if "telemetry_assets" in query:
            return [
                {
                    "asset_id": "splunk:idp",
                    "source": "splunk",
                    "observed_volume_per_hour": None,
                    "last_verified_at": None,
                    "event_bindings": 0,
                    "field_bindings": 0,
                },
                {
                    "asset_id": "datadog:idp",
                    "source": "datadog",
                    "observed_volume_per_hour": None,
                    "last_verified_at": None,
                    "event_bindings": 5,
                    "field_bindings": 3,
                },
            ]
        return []

    monkeypatch.setattr(resolver._db, "fetch", fake_fetch)
    out = asyncio.run(resolver.select_leg_source_by_needs("idp", None, sources=["splunk", "datadog"]))
    assert out["chosen"] == "datadog"
    assert "none for" in out["reason"] and "splunk" in out["reason"]


def test_select_leg_source_by_needs_none_with_fewer_than_two_candidates(monkeypatch):
    async def boom(*_a, **_k):
        raise AssertionError("must not query with fewer than two candidates")

    monkeypatch.setattr(resolver._db, "fetch", boom)
    needs = {"classes": {"authentication.logon_success"}, "fields": set()}
    assert asyncio.run(resolver.select_leg_source_by_needs("idp", needs, sources=["splunk"])) is None


# ── flags ────────────────────────────────────────────────────────────────────


def test_flags_default_true_and_parse_env(monkeypatch):
    monkeypatch.delenv("EVENTLEX_RESOLVER_DISAMBIGUATION", raising=False)
    monkeypatch.delenv("EVENTLEX_RESOLVER_VALIDATION", raising=False)
    monkeypatch.delenv("EVENTLEX_RESOLVER_SOURCE_SELECTION", raising=False)
    assert resolver.disambiguation_enabled()
    assert resolver.validation_enabled()
    assert resolver.source_selection_enabled()
    assert resolver.any_enabled()
    monkeypatch.setenv("EVENTLEX_RESOLVER_DISAMBIGUATION", "false")
    assert not resolver.disambiguation_enabled()
    assert resolver.validation_enabled()  # untouched facet keeps its default
    monkeypatch.setenv("EVENTLEX_RESOLVER_VALIDATION", "0")
    assert not resolver.validation_enabled()


# ── configure_override (no gate — always applies) ────────────────────────────


def test_configure_override_flips_facets_directly(monkeypatch):
    monkeypatch.setenv("EVENTLEX_RESOLVER_DISAMBIGUATION", "true")
    monkeypatch.setenv("EVENTLEX_RESOLVER_VALIDATION", "true")
    monkeypatch.delenv("EVENTLEX_RESOLVER_SOURCE_SELECTION", raising=False)
    eff = resolver.configure_override({"disambiguation": False, "source_selection": False, "junk": 1})
    assert eff == {"disambiguation": False, "source_selection": False}
    assert not resolver.disambiguation_enabled()
    assert resolver.validation_enabled()  # untouched facet follows env
    assert not resolver.source_selection_enabled()  # forced off
    assert resolver.any_enabled()  # validation still true
    # Clearing restores env/default behaviour.
    assert resolver.configure_override(None) is None
    assert resolver.disambiguation_enabled()
    assert resolver.source_selection_enabled()  # back to the true default


def test_configure_override_malformed_is_ignored():
    assert resolver.configure_override("off") is None
    assert resolver.configure_override({"nothing": True}) is None
    assert resolver.configure_override(None) is None


# ── concept-aware source selection ────────────────────────────────────────────

CATALOG = [
    {
        "class_key": "authentication.logon_success",
        "analyst_terms": ["successful login", "logon success", "sign-in", "user login"],
    },
    {
        "class_key": "authentication.logon_failure",
        "analyst_terms": [
            "failed login",
            "login failure",
            "bad password",
            "brute force",
            "credential stuffing",
        ],
    },
    {
        "class_key": "account_change.mfa_factor_change",
        "analyst_terms": ["MFA reset", "factor reset", "MFA factor change"],
    },
    {"class_key": "authentication.token_grant", "analyst_terms": ["token grant", "refresh token"]},
]


def test_infer_leg_needs_from_text():
    needs = resolver.infer_leg_needs(
        "successful login from a country the user has never logged in from", CATALOG
    )
    assert needs["classes"] == {"authentication.logon_success"}
    assert "geo_country" in needs["fields"]
    assert "src_ip" not in needs["fields"]  # 'ip' is not in this sentence
    needs2 = resolver.infer_leg_needs("failed logins from one IP for many users", CATALOG)
    assert needs2["classes"] == {"authentication.logon_failure"}
    assert "src_ip" in needs2["fields"]
    # "failed" is the CLASS, not a status field need.
    assert "status" not in needs2["fields"]


def test_leg_needs_prefers_model_declarations():
    leg = {
        "intent": "login from a new country",
        "judgment_criteria": "",
        "concepts": ["MFA reset"],
        "needed_fields": ["session_id", "not_a_field"],
    }
    needs = resolver.leg_needs(leg, CATALOG)
    assert needs["classes"] == {"account_change.mfa_factor_change"}  # declared, not inferred
    assert needs["fields"] == {"session_id"}  # bogus field dropped
    needs2 = resolver.leg_needs({"intent": "login from a new country"}, CATALOG)
    assert "geo_country" in needs2["fields"] and "authentication.logon_success" in needs2["classes"]


def _cov(classes, fields):
    return {"classes": set(classes), "fields": {f: set(scopes) for f, scopes in fields.items()}}


def test_concept_coverage_respects_class_scoping():
    needs = {"classes": {"authentication.logon_success"}, "fields": {"geo_country", "src_ip"}}
    cov = _cov(
        {"authentication.logon_success"},
        {
            "geo_country": {"authentication.logon_failure"},  # scoped to a class we don't need
            "src_ip": {None},
        },
    )
    c = resolver.concept_coverage(needs, cov)
    assert c["fields_covered"] == {"src_ip"}
    assert c["fields_missing"] == {"geo_country"}
    assert c["classes_covered"] == {"authentication.logon_success"}


def test_pick_by_concepts_routes_geo_hunt_to_the_source_with_geo_country():
    needs = {"classes": {"authentication.logon_success"}, "fields": {"geo_country", "actor_user"}}
    splunk = _cov(
        {"authentication.logon_success", "authentication.logon_failure"},
        {"actor_user": {None}, "src_ip": {None}},
    )
    datadog = _cov({"authentication.logon_success"}, {"actor_user": {None}, "geo_country": {None}})
    pick = resolver.pick_source_by_concepts(needs, {"splunk": splunk, "datadog": datadog})
    assert pick["chosen"] == "datadog"
    assert "geo_country" in pick["reason"] and "splunk has no published mapping" in pick["reason"]
    assert pick["coverage"]["splunk"]["missing"] == ["geo_country"]


def test_pick_by_concepts_prefers_class_coverage_over_field_count():
    needs = {"classes": {"account_change.mfa_factor_change"}, "fields": {"geo_country", "src_ip"}}
    splunk = _cov({"account_change.mfa_factor_change"}, {})
    datadog = _cov(set(), {"geo_country": {None}, "src_ip": {None}})
    assert (
        resolver.pick_source_by_concepts(needs, {"splunk": splunk, "datadog": datadog})["chosen"] == "splunk"
    )


def test_pick_by_concepts_silent_on_tie_or_no_needs():
    needs = {"classes": {"authentication.logon_success"}, "fields": set()}
    same = _cov({"authentication.logon_success"}, {})
    assert resolver.pick_source_by_concepts(needs, {"splunk": same, "datadog": same}) is None
    assert resolver.pick_source_by_concepts({"classes": set(), "fields": set()}, {"splunk": same}) is None
    assert resolver.pick_source_by_concepts(needs, {"splunk": None, "datadog": None}) is None


def test_pick_by_concepts_unique_max_among_three_sources():
    needs = {"classes": {"authentication.logon_success"}, "fields": {"geo_country", "actor_user"}}
    splunk = _cov(
        {"authentication.logon_success", "authentication.logon_failure"},
        {"actor_user": {None}, "src_ip": {None}},
    )
    datadog = _cov({"authentication.logon_success"}, {"actor_user": {None}, "geo_country": {None}})
    elastic = _cov({"authentication.logon_success"}, {"actor_user": {None}})
    pick = resolver.pick_source_by_concepts(needs, {"splunk": splunk, "datadog": datadog, "elastic": elastic})
    assert pick["chosen"] == "datadog"
    assert pick["coverage"]["elastic"]["missing"] == ["geo_country"]


def test_pick_by_concepts_three_way_tie_is_none():
    needs = {"classes": {"authentication.logon_success"}, "fields": set()}
    same = _cov({"authentication.logon_success"}, {})
    assert resolver.pick_source_by_concepts(needs, {"splunk": same, "datadog": same, "elastic": same}) is None


def test_pick_by_concepts_all_unknown_three_source_is_none():
    needs = {"classes": {"authentication.logon_success"}, "fields": {"geo_country"}}
    assert resolver.pick_source_by_concepts(needs, {"splunk": None, "datadog": None, "elastic": None}) is None


def test_concept_advisories_fail_open_and_silent_for_unknown_assets(monkeypatch):
    async def boom(*_a, **_k):
        raise RuntimeError("no pool")

    monkeypatch.setattr(resolver._db, "fetch", boom)
    out = asyncio.run(
        resolver.concept_advisories(
            [("leg_1", "splunk", "idp", {"classes": set(), "fields": {"geo_country"}})]
        )
    )
    assert out == []
    assert asyncio.run(resolver.concept_advisories([("leg_1", "splunk", "idp", {})])) == []


def test_concept_advisory_names_sibling_source(monkeypatch):
    async def fake_fetch(query, *_a):
        if "event_bindings" in query:
            return [
                {"asset_id": "splunk:idp", "class_key": "authentication.logon_success"},
                {"asset_id": "datadog:idp", "class_key": "authentication.logon_success"},
            ]
        return [
            {"asset_id": "splunk:idp", "canonical_field": "actor_user", "class_key": None},
            {"asset_id": "datadog:idp", "canonical_field": "geo_country", "class_key": None},
        ]

    monkeypatch.setattr(resolver._db, "fetch", fake_fetch)
    out = asyncio.run(
        resolver.concept_advisories(
            [
                (
                    "leg_1",
                    "splunk",
                    "idp",
                    {"classes": {"authentication.logon_success"}, "fields": {"geo_country"}},
                )
            ],
            sources=["splunk", "datadog"],
        )
    )
    assert len(out) == 1
    assert "ontology_missing_concept" in out[0] and "geo_country" in out[0]
    assert "datadog:idp does carry geo_country" in out[0]


def test_normalize_and_merge_needs():
    n = resolver.normalize_needs(
        {"classes": {"authentication.logon_failure"}, "fields": {"activity", "status", "src_ip"}}
    )
    assert n == {"classes": {"authentication.logon_failure"}, "fields": {"src_ip"}}
    # status survives when no outcome-bearing class is involved
    n2 = resolver.normalize_needs({"classes": set(), "fields": {"status", "target"}})
    assert n2["fields"] == {"status", "target"}
    merged = resolver.merge_needs(
        [
            {"classes": {"authentication.logon_failure"}, "fields": {"src_ip", "status"}},
            {"classes": {"authentication.logon_success"}, "fields": {"actor_user", "activity"}},
            {},
        ]
    )
    assert merged["classes"] == {"authentication.logon_failure", "authentication.logon_success"}
    assert merged["fields"] == {"src_ip", "actor_user"}


def test_leg_needs_drops_status_for_outcome_classes():
    leg = {
        "intent": "failed login",
        "concepts": ["failed login"],
        "needed_fields": ["status", "src_ip", "activity"],
    }
    needs = resolver.leg_needs(leg, CATALOG)
    assert needs["classes"] == {"authentication.logon_failure"}
    assert needs["fields"] == {"src_ip"}


# ── consumer pins + usage ────────────────────────────────────────────────────


class _AcquireCtx:
    def __init__(self, value=None):
        self._value = value

    async def __aenter__(self):
        return self._value

    async def __aexit__(self, *_a):
        return False


class _TxnCtx:
    async def __aenter__(self):
        return None

    async def __aexit__(self, *_a):
        return False


class FakeConn:
    """Scripted asyncpg connection: records every statement, no real transaction semantics."""

    def __init__(self):
        self.executed: list[tuple[str, tuple]] = []

    async def execute(self, query, *args):
        self.executed.append((query, args))
        return "INSERT 0 1"

    def transaction(self):
        return _TxnCtx()


class FakePool:
    def __init__(self, conn):
        self._conn = conn

    def acquire(self):
        return _AcquireCtx(self._conn)


def test_record_binding_usage_inserts_one_row_per_binding(monkeypatch):
    calls: list[tuple[str, tuple]] = []

    async def fake_execute(query, *args):
        calls.append((query, args))

    monkeypatch.setattr(resolver._db, "execute", fake_execute)
    used = [
        {"binding_id": "eb-1", "kind": "event"},
        {"binding_id": "fb-1", "kind": "field"},
    ]
    asyncio.run(resolver.record_binding_usage("rule", "r-1", "v3", used))
    assert len(calls) == 2
    q0, a0 = calls[0]
    assert "INSERT INTO ontology.binding_usage" in q0 and "ON CONFLICT DO NOTHING" in q0
    assert a0 == ("event_bindings", "eb-1", "rule", "r-1", "v3")
    _, a1 = calls[1]
    assert a1 == ("field_bindings", "fb-1", "rule", "r-1", "v3")


def test_record_binding_usage_fail_open_stops_on_error(monkeypatch):
    calls: list[tuple] = []

    async def flaky_execute(_query, *args):
        calls.append(args)
        raise RuntimeError("db down")

    monkeypatch.setattr(resolver._db, "execute", flaky_execute)
    used = [{"binding_id": "eb-1", "kind": "event"}, {"binding_id": "fb-1", "kind": "field"}]
    asyncio.run(resolver.record_binding_usage("rule", "r-1", "v3", used))  # must not raise
    assert len(calls) == 1  # a failed insert stops the batch rather than raising


def test_pin_consumer_writes_pin_and_usage_rows_in_one_transaction(monkeypatch):
    conn = FakeConn()
    pool = FakePool(conn)

    async def fake_get_pool():
        return pool

    monkeypatch.setattr(resolver._db, "get_pool", fake_get_pool)
    ctx = {"release_id": 9}
    used = [
        {"binding_id": "eb-1", "kind": "event", "fact": "x"},
        {"binding_id": "fb-1", "kind": "field", "fact": "y"},
    ]
    out = asyncio.run(resolver.pin_consumer("rule", "r-1", "v3", ctx, used))
    assert out == {
        "consumer_kind": "rule",
        "consumer_id": "r-1",
        "consumer_version": "v3",
        "release_id": 9,
        "bindings_used": 2,
    }
    queries = [q for q, _ in conn.executed]
    assert any("INSERT INTO ontology.consumer_pins" in q for q in queries)
    assert any("ON CONFLICT (consumer_kind, consumer_id, consumer_version) DO UPDATE" in q for q in queries)
    pin_args = next(a for q, a in conn.executed if "ontology.consumer_pins" in q)
    assert pin_args[:4] == ("rule", "r-1", "v3", 9)
    assert json.loads(pin_args[4]) == used
    usage_args = [a for q, a in conn.executed if "ontology.binding_usage" in q]
    assert usage_args == [
        ("event_bindings", "eb-1", "rule", "r-1", "v3"),
        ("field_bindings", "fb-1", "rule", "r-1", "v3"),
    ]


def test_pin_consumer_fail_open_returns_none(monkeypatch):
    async def boom():
        raise RuntimeError("no pool")

    monkeypatch.setattr(resolver._db, "get_pool", boom)
    assert asyncio.run(resolver.pin_consumer("rule", "r-1", "v3", {"release_id": 1}, [])) is None


def test_drift_for_consumer_queries_pins_newest_first(monkeypatch):
    captured = {}

    async def fake_fetch(query, *args):
        captured["query"] = query
        captured["args"] = args
        return [
            {
                "consumer_kind": "rule",
                "consumer_id": "r-1",
                "consumer_version": "v3",
                "release_id": 9,
                "pinned_at": NOW,
                "drift_detected_at": NOW,
                "bindings_used": 2,
            },
        ]

    monkeypatch.setattr(resolver._db, "fetch", fake_fetch)
    out = asyncio.run(resolver.drift_for_consumer("rule", "r-1"))
    assert len(out) == 1 and out[0]["release_id"] == 9
    assert "ontology.consumer_pins" in captured["query"]
    assert "ORDER BY drift_detected_at DESC" in captured["query"]
    assert captured["args"] == ("rule", "r-1", None)

    async def fake_fetch_versioned(_query, *args):
        captured["args2"] = args
        return []

    monkeypatch.setattr(resolver._db, "fetch", fake_fetch_versioned)
    asyncio.run(resolver.drift_for_consumer("rule", "r-1", "v3"))
    assert captured["args2"] == ("rule", "r-1", "v3")


def test_drift_for_consumer_fail_open_returns_empty_list(monkeypatch):
    async def boom(*_a, **_k):
        raise RuntimeError("db down")

    monkeypatch.setattr(resolver._db, "fetch", boom)
    assert asyncio.run(resolver.drift_for_consumer("rule", "r-1")) == []
