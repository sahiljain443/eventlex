"""Tests for eventlex.discovery.knowledge — the vendor-documentation importer.

The contract under test, in the order it matters:

  1. CORPUS INTEGRITY. eventlex/knowledge/ is hand-curated, so a typo there is
     the most likely defect in the whole vertical: every candidate must cite a
     source that exists, use only real canonical fields / value formats, name
     only classes this project actually defines, and carry a public citation.
  2. HONEST PROBING. A candidate whose live probe found nothing must never be
     auto-publishable, and "not probed" must stay distinguishable from
     "probed and empty" — including the rare-but-real (24h miss, 168h hit)
     and genuinely-inconclusive (wide pass never completed) cases.
  3. NO SILENT OVERWRITES / NO INVENTED CLASSES. A value already published
     with the same class is skipped; a different class becomes an
     analyst-gated refinement; a class the catalog does not have is reported
     and dropped rather than created.
  4. SQL SHAPE REGRESSIONS. stamp_asset's WHERE guard and record_gaps' SET
     must keep the properties their docstrings promise.
"""

from __future__ import annotations

import asyncio
import json
from datetime import date
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
import yaml

from eventlex.core import vocab
from eventlex.discovery import knowledge as K
from eventlex.sources.base import Asset, BaseAdapter, NotSupported, register_adapter, unregister_all

_CORPUS_DIR = Path(K.__file__).resolve().parent.parent / "knowledge"

# The corpus may only name classes the shipped catalog defines.
_CATALOG = Path(__file__).resolve().parents[1] / "eventlex" / "catalog" / "event_classes.yaml"
with _CATALOG.open(encoding="utf-8") as _fh:
    ALLOWED_CLASS_KEYS = {c["class_key"] for c in yaml.safe_load(_fh)["classes"]}


@pytest.fixture(scope="module")
def corpus() -> dict[str, Any]:
    return K.load_corpus(dir=_CORPUS_DIR)


@pytest.fixture(autouse=True)
def _clean_adapter_registry():
    unregister_all()
    yield
    unregister_all()


# ── 1. shipped corpus integrity ───────────────────────────────────────────────


def test_corpus_files_are_present_and_non_empty(corpus):
    assert corpus["sources"]
    assert corpus["bindings"]


def test_every_source_has_a_public_https_locator(corpus):
    for s in corpus["sources"]:
        assert s["source_key"] and s["title"] and s["locator"]
        assert s["locator"].startswith("https://")
        assert s["kind"] in ("url", "file")
        assert s.get("status", "active") in ("active", "unadopted", "deprecated")
        assert len(" ".join(s["purpose"].split())) > 20, s["source_key"]


def test_every_corpus_fetched_at_parses(corpus):
    for s in corpus["sources"]:
        if s.get("fetched_at") is not None:
            assert K._as_date(s["fetched_at"]) is not None, s["source_key"]


def test_derive_candidates_accepts_the_shipped_corpus(corpus):
    bundles = K.derive_candidates(corpus)
    assert {b["asset_id"] for b in bundles} == {
        "splunk:idp_okta",
        "splunk:idp_auth0",
        "splunk:cloudtrail",
    }
    for b in bundles:
        assert b["event_candidates"] or b["field_candidates"]
        for c in b["event_candidates"]:
            assert 0 < c["confidence"] <= 1
            assert c["source_key"]
        for c in b["field_candidates"]:
            assert c["canonical_field"] in vocab.CANONICAL_FIELDS
            if c["value_format"]:
                assert vocab.normalize_value_format(c["value_format"])


def test_corpus_lint_every_candidate_is_cited_and_in_bounds(corpus):
    """The reason a corpus edit is safe to make: every class named is one the
    catalog actually defines, every source cited actually exists, every
    citation is a public URL, and low-confidence candidates explain why."""
    known_sources = {s["source_key"] for s in corpus["sources"]}
    assert known_sources
    bundles = K.derive_candidates(corpus)  # raises on bad canonical_field / value_format
    seen_classes: set[str] = set()
    for b in bundles:
        for c in b["event_candidates"]:
            assert c["class_key"] in ALLOWED_CLASS_KEYS, f"{b['asset_id']}/{c['discriminator_value']}"
            seen_classes.add(c["class_key"])
            assert c["source_key"] in known_sources
            assert c["citation"].startswith("https://")
            assert 0 < c["confidence"] <= 1
            if c["confidence"] < 0.7:
                assert c.get("caveat"), f"{b['asset_id']}/{c['discriminator_value']} needs a caveat"
        for c in b["field_candidates"]:
            assert c["canonical_field"] in vocab.CANONICAL_FIELDS
            if c.get("class_key"):
                assert c["class_key"] in ALLOWED_CLASS_KEYS
                seen_classes.add(c["class_key"])
            assert c["source_key"] in known_sources
            assert c["citation"].startswith("https://")
            assert 0 < c["confidence"] <= 1
            if c.get("value_format"):
                assert vocab.normalize_value_format(c["value_format"])
        for g in b["gaps"]:
            assert g["summary"]
            if g.get("source_key"):
                assert g["source_key"] in known_sources
    assert len(seen_classes) >= 15, "the corpus should use a healthy slice of the class vocabulary"


def test_low_confidence_candidates_carry_a_caveat(corpus):
    for b in K.derive_candidates(corpus):
        for c in b["event_candidates"]:
            if c["confidence"] < 0.7:
                assert c.get("caveat"), f"{b['asset_id']}/{c['discriminator_value']}"


# ── 2. derivation rejects bad corpus content ─────────────────────────────────


def test_unknown_canonical_field_in_binding_is_rejected():
    bad = {
        "bindings": [
            {
                "asset_id": "splunk:x",
                "field_candidates": [
                    {
                        "canonical_field": "not_a_field",
                        "source_path": "p",
                        "confidence": 0.9,
                        "source_key": "s",
                        "citation": "https://x",
                    }
                ],
            }
        ]
    }
    with pytest.raises(ValueError, match="unknown canonical_field"):
        K.derive_candidates(bad)


def test_unknown_value_format_in_binding_is_rejected():
    bad = {
        "bindings": [
            {
                "asset_id": "splunk:x",
                "field_candidates": [
                    {
                        "canonical_field": "src_ip",
                        "source_path": "p",
                        "confidence": 0.9,
                        "source_key": "s",
                        "citation": "https://x",
                        "value_format": "wingding",
                    }
                ],
            }
        ]
    }
    with pytest.raises(ValueError, match="unknown value_format"):
        K.derive_candidates(bad)


def test_value_format_normalization_stays_deliberately_fuzzy():
    assert vocab.normalize_value_format("ipv4-ish") == "ip_address"
    assert vocab.normalize_value_format("iso-3166-alpha2") == "iso3166_alpha2"
    assert vocab.normalize_value_format("wingding") is None


def test_split_unknown_classes_reports_and_drops_them():
    bundle = {
        "asset_id": "splunk:demo",
        "event_candidates": [
            {"discriminator_field": "op", "discriminator_value": "known", "class_key": "cloud.audit_tamper"},
            {"discriminator_field": "op", "discriminator_value": "unknown", "class_key": "not.a.real.class"},
        ],
        "field_candidates": [
            {"canonical_field": "src_ip", "source_path": "ip", "class_key": None},
            {"canonical_field": "actor_user", "source_path": "u", "class_key": "not.a.real.class"},
        ],
        "gaps": [],
    }
    filtered, unknown = K.split_unknown_classes(bundle, {"cloud.audit_tamper"})
    assert [c["discriminator_value"] for c in filtered["event_candidates"]] == ["known"]
    assert [c["canonical_field"] for c in filtered["field_candidates"]] == ["src_ip"]
    assert len(unknown) == 2
    assert {u["class_key"] for u in unknown} == {"not.a.real.class"}
    assert {u["kind"] for u in unknown} == {"event", "field"}


def test_known_class_keys_maps_risk_tiers():
    class FakeConn:
        async def fetch(self, query, *args):
            return [{"class_key": "a.b", "risk_tier": "high"}, {"class_key": "c.d", "risk_tier": None}]

    out = asyncio.run(K.known_class_keys(FakeConn()))
    assert out == {"a.b": "high", "c.d": None}


# ── 3. asyncpg date encoding ───────────────────────────────────────────────────


def test_fetched_at_is_converted_to_a_date_object():
    assert K._as_date("2025-01-15") == date(2025, 1, 15)
    assert K._as_date(date(2025, 1, 15)) == date(2025, 1, 15)
    assert K._as_date(None) is None
    assert K._as_date("not a date") is None


# ── 4. honest probing and proposal assembly ───────────────────────────────────


def _corpus_stub() -> dict[str, Any]:
    return {"sources": [{"source_key": "vendor_docs", "title": "Vendor Docs", "revision": "r1"}]}


def _bundle() -> dict[str, Any]:
    return {
        "asset_id": "splunk:demo",
        "event_candidates": [
            {
                "discriminator_field": "op",
                "discriminator_value": "hit",
                "class_key": "cloud.audit_tamper",
                "confidence": 0.95,
                "source_key": "vendor_docs",
                "citation": "https://vendor.example/docs",
                "caveat": None,
            },
            {
                "discriminator_field": "op",
                "discriminator_value": "miss",
                "class_key": "authorization.permission_change",
                "confidence": 0.95,
                "source_key": "vendor_docs",
                "citation": "https://vendor.example/docs",
                "caveat": None,
            },
        ],
        "field_candidates": [],
        "gaps": [],
    }


def _build(counts, existing=None, conflicts=False, wide_ok=True):
    """``wide_ok`` mirrors a completed 168h pass — see ``K._RARE_OK``.

    ``validator`` is written concurrently and imported LAZILY inside
    ``build_proposals``, per this module's contract — patch its real
    functions rather than injecting a fake module, so this test tracks
    whatever validator.py actually ends up shipping."""
    if wide_ok and counts:
        counts = {**counts, K._RARE_OK: 1}
    from eventlex.discovery import validator

    async def go():
        with (
            patch.object(K, "_published_class", AsyncMock(side_effect=lambda *a: existing)),
            patch.object(
                validator,
                "_event_conflict",
                AsyncMock(return_value={"conflicts": conflicts, "already_published": False}),
            ),
            patch.object(
                validator,
                "_field_conflict",
                AsyncMock(return_value={"conflicts": conflicts, "already_published": False}),
            ),
            patch.object(validator, "_open_proposal", AsyncMock(return_value=False)),
        ):
            return await K.build_proposals(
                _corpus_stub(),
                {"asset_id": "splunk:demo", "source": "fake"},
                _bundle(),
                counts,
                {},
                {"cloud.audit_tamper": "critical", "authorization.permission_change": "high"},
            )

    return asyncio.run(go())


def test_a_probe_that_found_nothing_cannot_auto_publish():
    props = _build({"hit": 42, "miss": 0})
    by_value = {p["payload"]["discriminator_value"]: p for p in props}
    assert by_value["hit"]["validation"]["passed"] is True
    assert by_value["hit"]["validation"]["checks"]["live"] is True
    miss = by_value["miss"]
    assert miss["validation"]["passed"] is False
    assert miss["validation"]["checks"]["live"] is False
    assert miss["validation"]["checks"]["live_count_24h"] == 0


def test_a_probe_that_found_nothing_agrees_with_the_publisher_gate():
    import eventlex.discovery.publisher as publisher

    miss = next(p for p in _build({"hit": 42, "miss": 0}) if p["payload"]["discriminator_value"] == "miss")
    assert (
        publisher.risk_tier(
            miss["proposal_type"],
            miss["payload"],
            asset_published_event_classes={"authorization.permission_change"},
            asset_published_disc_fields={"op"},
            asset_has_published_fields=True,
            conflicts=False,
            validation_passed=False,
        )
        == "analyst_gated"
    )


def test_unprobed_is_not_the_same_as_probed_empty():
    props = _build({})  # probe returned nothing at all
    for p in props:
        assert p["validation"]["checks"]["live"] is None
        assert p["validation"]["passed"] is False


def test_already_published_same_class_is_skipped():
    props = _build({"hit": 5, "miss": 5}, existing="cloud.audit_tamper")
    assert all(p["payload"]["discriminator_value"] != "hit" for p in props)


def test_different_published_class_becomes_a_gated_refinement():
    props = _build({"hit": 5, "miss": 5}, existing="authentication.logon_success")
    hit = next(p for p in props if p["payload"]["discriminator_value"] == "hit")
    assert hit["proposal_type"] == "update_event_binding"
    assert hit["payload"]["replaces_class_key"] == "authentication.logon_success"
    assert hit["validation"]["conflicts"] is True
    assert hit["validation"]["passed"] is False


def test_proposals_carry_their_citation_and_plain_language():
    from eventlex import plain

    hit = next(p for p in _build({"hit": 7, "miss": 1}) if p["payload"]["discriminator_value"] == "hit")
    assert "Vendor Docs" in hit["rationale"]
    assert "Vendor Docs" in hit["validation"]["checks"]["citation"]
    assert hit["payload"]["refs"] == {"source_key": "vendor_docs", "citation": "https://vendor.example/docs"}
    assert plain.is_plain(hit["payload"]["plain"])


def test_a_value_found_only_in_the_wider_window_counts_as_live():
    props = _build({"hit": 4, f"{K._RARE_PREFIX}miss": 7})
    miss = next(p for p in props if p["payload"]["discriminator_value"] == "miss")
    checks = miss["validation"]["checks"]
    assert checks["live"] is True
    assert checks["live_count_24h"] in (None, 0)
    assert checks["live_count_168h"] == 7
    assert checks["probe_window_h"] == K.PROBE_RARE_WINDOW_H
    assert "RARE" in miss["rationale"]


def test_wide_probe_failure_leaves_the_verdict_unknown():
    props = _build({"hit": 3}, wide_ok=False)
    miss = next(p for p in props if p["payload"]["discriminator_value"] == "miss")
    checks = miss["validation"]["checks"]
    assert checks["live"] is None, "an unmeasured value must not be called absent"
    assert checks["wide_probe_ran"] is False
    assert "inconclusive" in miss["rationale"]


def test_both_windows_running_and_finding_nothing_is_a_real_absence():
    props = _build({"hit": 3}, wide_ok=True)
    miss = next(p for p in props if p["payload"]["discriminator_value"] == "miss")
    assert miss["validation"]["checks"]["live"] is False
    assert miss["validation"]["checks"]["wide_probe_ran"] is True


# ── 5. plain language for cited imports ───────────────────────────────────────


def test_zero_match_plain_says_so_and_asks_for_review():
    from eventlex import plain

    b = plain.knowledge_plain(
        kind="event",
        subject="v",
        class_key="c",
        title="t",
        citation="cite",
        live_count=0,
        coverage=None,
        caveat=None,
        risk_tier="high",
    )
    assert plain.is_plain(b)
    assert b["suggested"] == "review"
    assert "NO matching events" in b["why"]


def test_critical_risk_plain_states_hunting_value():
    from eventlex import plain

    b = plain.knowledge_plain(
        kind="event",
        subject="v",
        class_key="cloud.audit_tamper",
        title="t",
        citation="cite",
        live_count=3,
        coverage=None,
        caveat=None,
        risk_tier="critical",
    )
    assert b["hunting_value"] == "yes"
    assert "critical" in b["hunting_reason"]
    assert b["suggested"] == "approve"


def test_caveat_forces_review_even_when_live():
    from eventlex import plain

    b = plain.knowledge_plain(
        kind="field",
        subject="c_ip",
        class_key="x",
        title="t",
        citation="cite",
        live_count=None,
        coverage=0.99,
        caveat="load-balancer address",
        risk_tier=None,
    )
    assert b["suggested"] == "review"
    assert "load-balancer" in b["why"]


def test_rare_plain_language_recommends_approval_not_review():
    from eventlex import plain

    b = plain.knowledge_plain(
        kind="event",
        subject="user.account.privilege.grant",
        class_key="authorization.permission_change",
        title="t",
        citation="cite",
        live_count=0,
        coverage=None,
        caveat=None,
        risk_tier="high",
        rare_count=2,
        rare_window_h=168,
    )
    assert plain.is_plain(b)
    assert b["suggested"] == "approve"
    assert "7 days" in b["suggested_reason"]
    assert "RARE but real" in b["why"]
    assert b["hunting_value"] == "yes"


def test_genuinely_absent_still_asks_for_review_and_names_the_window():
    from eventlex import plain

    b = plain.knowledge_plain(
        kind="event",
        subject="v",
        class_key="c",
        title="t",
        citation="cite",
        live_count=0,
        coverage=None,
        caveat=None,
        risk_tier="high",
        rare_count=None,
        rare_window_h=168,
        wide_probe_ran=True,
    )
    assert b["suggested"] == "review"
    assert "NO matching events in 7 days" in b["why"]


def test_high_risk_absence_is_framed_as_possibly_healthy():
    from eventlex import plain

    b = plain.knowledge_plain(
        kind="event",
        subject="DeleteTrail",
        class_key="cloud.audit_tamper",
        title="t",
        citation="cite",
        live_count=0,
        coverage=None,
        caveat=None,
        risk_tier="critical",
        rare_count=None,
        rare_window_h=168,
    )
    assert plain.is_plain(b)
    assert "healthy state" in b["why"]
    assert b["hunting_value"] == "yes"
    assert "BEFORE it fires" in b["suggested_reason"]


def test_inconclusive_plain_asks_for_a_re_run_not_a_verdict():
    from eventlex import plain

    b = plain.knowledge_plain(
        kind="event",
        subject="StopLogging",
        class_key="cloud.audit_tamper",
        title="t",
        citation="cite",
        live_count=0,
        coverage=None,
        caveat=None,
        risk_tier="critical",
        rare_count=None,
        rare_window_h=168,
        wide_probe_ran=False,
    )
    assert plain.is_plain(b)
    assert "did not" in b["why"] and "do not yet know" in b["why"]
    assert b["suggested"] == "review"
    assert "Re-run the import" in b["suggested_reason"]


# ── 6. probe query construction against a fake adapter ───────────────────────


class FakeAdapter(BaseAdapter):
    key = "fake"
    default_family_key = None

    def __init__(self, vc=None, fp=None):
        self._vc = vc or (lambda asset, field, values, hours: {})
        self._fp = fp or (lambda asset, family_expr, paths, sample: {})

    def shape_expr(self, field, value):
        return f'{field}="{value}"'

    def exists_expr(self, path):
        return f"{path}=*"

    def census(self, window_h=24):
        return []

    def sample(self, asset, expr, limit, *, window_h=24):
        return []

    def sample_stratified(self, asset, expr, per_bucket, *, buckets=6, window_h=24):
        return [], "x"

    def count(self, asset, expr, hours):
        return None

    def value_counts(self, asset, field, values, hours):
        return self._vc(asset, field, values, hours)

    def field_presence(self, asset, family_expr, paths, sample, *, window_h=24):
        return self._fp(asset, family_expr, paths, sample)


def _probe_bundle(values=("hit", "miss"), paths=()):
    return {
        "asset_id": "splunk:demo",
        "event_candidates": [
            {
                "discriminator_field": "op",
                "discriminator_value": v,
                "class_key": "x",
                "confidence": 0.9,
                "source_key": "s",
                "citation": "https://example.com",
                "caveat": None,
            }
            for v in values
        ],
        "field_candidates": [
            {
                "canonical_field": "src_ip",
                "source_path": p,
                "class_key": None,
                "value_format": None,
                "confidence": 0.9,
                "source_key": "s",
                "citation": "https://example.com",
                "caveat": None,
            }
            for p in paths
        ],
        "gaps": [],
    }


_ASSET = Asset(asset_id="splunk:demo", source="fake", scope="demo")


def test_rare_pass_only_runs_for_values_the_first_pass_missed():
    windows: list[tuple[int, tuple]] = []

    def vc(asset, field, values, hours):
        windows.append((hours, tuple(values)))
        return {"hit": 4} if hours == K.PROBE_WINDOW_H else {"miss": 9}

    register_adapter(FakeAdapter(vc=vc))
    counts, _, note = asyncio.run(K.probe_asset(_ASSET, _probe_bundle()))
    assert windows[0] == (K.PROBE_WINDOW_H, ("hit", "miss"))
    assert windows[1] == (K.PROBE_RARE_WINDOW_H, ("miss",)), "the wide pass must only re-probe the misses"
    assert counts["hit"] == 4
    assert counts[f"{K._RARE_PREFIX}miss"] == 9
    assert "found only in 168h" in note


def test_no_rare_pass_when_the_first_probe_failed_entirely():
    calls: list[int] = []

    def vc(asset, field, values, hours):
        calls.append(hours)
        return {}

    register_adapter(FakeAdapter(vc=vc))
    counts, _, _ = asyncio.run(K.probe_asset(_ASSET, _probe_bundle()))
    assert calls == [K.PROBE_WINDOW_H], "must not widen after a failed probe"
    assert counts == {}


def test_probe_note_says_when_the_wide_pass_was_inconclusive():
    def vc(asset, field, values, hours):
        return {"hit": 4} if hours == K.PROBE_WINDOW_H else {}

    register_adapter(FakeAdapter(vc=vc))
    counts, _, note = asyncio.run(K.probe_asset(_ASSET, _probe_bundle()))
    assert K._RARE_OK not in counts
    assert "inconclusive for 1" in note


def test_value_counts_are_batched():
    batches: list[int] = []

    def vc(asset, field, values, hours):
        batches.append(len(values))
        return {}

    register_adapter(FakeAdapter(vc=vc))
    bundle = _probe_bundle(values=[f"v{i}" for i in range(30)])
    asyncio.run(K.probe_asset(_ASSET, bundle))
    assert batches == [25, 5]


def test_field_presence_uses_the_discriminator_family():
    seen: dict[str, Any] = {}

    def fp(asset, family_expr, paths, sample):
        seen["family_expr"] = family_expr
        seen["paths"] = list(paths)
        return {"a.b": 0.5}

    register_adapter(FakeAdapter(fp=fp))
    counts, coverage, note = asyncio.run(K.probe_asset(_ASSET, _probe_bundle(paths=["a.b"])))
    assert seen["family_expr"] == "op=*"
    assert seen["paths"] == ["a.b"]
    assert coverage == {"a.b": 0.5}
    assert "1/1 paths" in note


def test_asset_without_a_registered_adapter_is_not_probed():
    asset = Asset(asset_id="splunk:demo", source="nope", scope="demo")
    counts, coverage, note = asyncio.run(K.probe_asset(asset, _probe_bundle()))
    assert (counts, coverage) == ({}, {})
    assert "no adapter registered" in note


def test_value_counts_not_supported_is_treated_as_inconclusive():
    class Unsupporting(FakeAdapter):
        def value_counts(self, asset, field, values, hours):
            raise NotSupported("nope")

    register_adapter(Unsupporting())
    counts, _, note = asyncio.run(K.probe_asset(_ASSET, _probe_bundle()))
    assert counts == {}
    assert "probed 0/2 values" in note


# ── 7. writers: SQL shape and behaviour ───────────────────────────────────────


class FakeConn:
    def __init__(self, fetchval_return: Any = 1):
        self.fetchval_calls: list[tuple[str, tuple]] = []
        self._ret = fetchval_return

    async def fetchval(self, query, *args):
        self.fetchval_calls.append((query, args))
        return self._ret

    async def fetch(self, query, *args):
        return []


def test_stamp_asset_unions_tags_and_sets_source_keys_wholesale():
    conn = FakeConn()
    n = asyncio.run(K.stamp_asset(conn, "splunk:demo", ["b_source", "a_source", "a_source"]))
    assert n == 1
    _, args = conn.fetchval_calls[0]
    assert args[0] == "splunk:demo"
    assert args[1] == ["knowledge_imported"]
    assert json.loads(args[2]) == ["a_source", "b_source"]


_KNOWLEDGE_SRC = Path(K.__file__).read_text()


def test_stamp_asset_scopes_its_update_to_one_asset():
    """``WHERE a AND b OR c`` parses as ``(a AND b) OR c``, which would let a
    truthy tag-or-notes branch stamp EVERY asset row. Every OR must sit inside
    the parenthesised group that follows the asset_id predicate."""
    body = _KNOWLEDGE_SRC[
        _KNOWLEDGE_SRC.index("async def stamp_asset") : _KNOWLEDGE_SRC.index("async def record_gaps")
    ]
    where = body[body.index("WHERE ta.asset_id = $1") : body.index("RETURNING 1")]
    assert "AND (" in where
    depth = 0
    depth_at_or: list[int] = []
    for i, ch in enumerate(where):
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        elif where[i : i + 3] == "OR " and (i == 0 or where[i - 1] in " \n"):
            depth_at_or.append(depth)
    assert depth_at_or, "expected OR branches in the guard"
    assert all(d >= 1 for d in depth_at_or), (
        f"an OR sits outside the asset_id group (depths {depth_at_or}) — this UPDATE would touch every asset"
    )


def test_record_gaps_writes_the_full_list_each_time():
    conn = FakeConn()
    gaps = [{"summary": "x", "source_key": "s", "citation": "https://example.com"}]
    n = asyncio.run(K.record_gaps(conn, "splunk:demo", gaps))
    assert n == 1
    _, args = conn.fetchval_calls[0]
    assert args[0] == "splunk:demo"
    assert json.loads(args[1]) == gaps


def test_record_gaps_is_a_wholesale_set_not_an_append():
    body = _KNOWLEDGE_SRC[_KNOWLEDGE_SRC.index("async def record_gaps") : _KNOWLEDGE_SRC.index("# ── action")]
    assert "jsonb_build_object('knowledge_gaps', $2::jsonb)" in body
    assert "- $2::text" not in body, "the broken array-dedupe pattern must not come back"
    assert "<> $2::jsonb" in body, "must no-op when the gap list is unchanged"


def test_supersede_stale_returns_the_affected_count():
    conn = FakeConn(fetchval_return=3)
    n = asyncio.run(K.supersede_stale(conn, "splunk:demo", "run-2"))
    assert n == 3
    _, args = conn.fetchval_calls[0]
    assert args == ("splunk:demo", "run-2")


def test_supersede_stale_is_narrowly_scoped():
    """Must reach only this importer's still-open rows: never a different
    job's proposal, never one an analyst already ruled on, never the current
    run's own output."""
    body = _KNOWLEDGE_SRC[
        _KNOWLEDGE_SRC.index("async def supersede_stale") : _KNOWLEDGE_SRC.index("async def upsert_sources")
    ]
    sql = body[body.index('"""', body.index('"""') + 3) :]
    assert "status = 'superseded'" in sql
    assert "'rejected'" not in sql, "superseding is not a judgment"
    assert "cp.asset_id = $1" in body
    assert "cp.status IN ('pending_validation', 'validated', 'pending_review')" in body
    assert "run_type = 'knowledge_import'" in body
    assert "cp.discovery_run_id <> $2::uuid" in body, "must not retire the current run's own rows"


def test_refresh_is_opt_in():
    assert 'if event.get("refresh"):' in _KNOWLEDGE_SRC


def test_upsert_sources_converts_fetched_at_and_counts_changes():
    conn = FakeConn(fetchval_return=1)
    corpus_in = {
        "sources": [
            {
                "source_key": "s1",
                "kind": "url",
                "locator": "https://example.com",
                "title": "T",
                "purpose": "  a   purpose  ",
                "status": "active",
                "fetched_at": "2025-01-15",
            },
        ]
    }
    n = asyncio.run(K.upsert_sources(conn, corpus_in, "run-1"))
    assert n == 1
    _, args = conn.fetchval_calls[0]
    assert args[7] == date(2025, 1, 15)
    assert args[4] == "a purpose"


def test_upsert_applications_counts_apps_and_services():
    conn = FakeConn(fetchval_return=1)
    corpus_in = {
        "applications": {
            "applications": [
                {"app_id": "a1", "name": "App One", "services": [{"service_id": "s1", "name": "Svc"}]},
            ]
        }
    }
    out = asyncio.run(K.upsert_applications(conn, corpus_in))
    assert out == {"applications": 1, "application_services": 1}
    app_call = next(a for q, a in conn.fetchval_calls if "INSERT INTO ontology.applications" in q)
    assert app_call[0] == "a1" and app_call[1] == "App One"
    svc_call = next(a for q, a in conn.fetchval_calls if "INSERT INTO ontology.application_services" in q)
    assert svc_call[0] == "s1" and svc_call[1] == "a1"


# ── 8. the dry-run action reads the corpus but never touches the database ────


def test_dry_run_reports_without_touching_the_db(monkeypatch):
    monkeypatch.setenv("EVENTLEX_KNOWLEDGE_DIR", str(_CORPUS_DIR))
    out = asyncio.run(K.run({"dry_run": True}))
    assert out["dry_run"] is True
    assert out["sources"] >= 3
    ids = {a["asset_id"] for a in out["assets"]}
    assert ids == {"splunk:idp_okta", "splunk:idp_auth0", "splunk:cloudtrail"}
    assert out["gaps"] >= 3


def test_dry_run_honours_asset_ids_filter(monkeypatch):
    monkeypatch.setenv("EVENTLEX_KNOWLEDGE_DIR", str(_CORPUS_DIR))
    out = asyncio.run(K.run({"dry_run": True, "asset_ids": ["splunk:idp_okta"]}))
    assert [a["asset_id"] for a in out["assets"]] == ["splunk:idp_okta"]
