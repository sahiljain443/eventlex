"""Knowledge import — vendor documentation, turned into cited ontology proposals.

WHY THIS EXISTS
    Discovery normally learns by guessing: an adapter samples a source, an LLM
    proposes what a value might mean, and an analyst approves or rejects each
    guess. That is slow, and it re-derives facts the vendor already published.
    Okta, Auth0 and AWS all document their own event catalogs; this importer
    reads a small, hand-curated corpus of that documentation (see
    ``eventlex/knowledge/``, overridable via ``EVENTLEX_KNOWLEDGE_DIR``) and
    turns it into proposals that carry their citation. Analyst effort moves
    from "is this guess right?" to "the vendor says X — do we agree, and does
    our own data actually show it?".

TRUST RULES (the same ones the rest of discovery obeys)
    A citation is evidence about the VENDOR's product, not about this
    deployment's data. Every candidate is LIVE-PROBED against the registered
    source adapter before it can publish, and the probe result travels with
    it. A confident, correctly-transcribed vendor fact can still describe a
    value this deployment's feed spells differently, filters out, or has never
    emitted — a candidate whose probe finds nothing is queued saying so,
    never published on citation alone.

    Publishing goes through ``publisher.write_and_publish``, so an import obeys
    whatever the deployment's current auto-publish policy is rather than a
    second copy of it. Provenance is ``imported_knowledge`` — stronger than an
    LLM guess grounded only in a sample, weaker than an analyst's own word.

    Re-runs are idempotent: already-published facts dedupe out, open proposals
    are not re-opened, and a binding an analyst has since corrected is never
    clobbered (the publisher's partial unique index makes a second published
    truth structurally impossible). ``refresh: true`` opts into superseding
    this importer's own still-open proposals first, for when the corpus or the
    probe itself improved and a stale verdict would otherwise be deduped away
    forever.

WHAT IT WRITES
    ontology.knowledge_sources     one row per cited source, with revision
    ontology.applications /
    ontology.application_services  an optional, generic application inventory
    ontology.change_proposals      cited candidates, probed and tiered

    Event classes are NOT created here — the catalog owns that vocabulary. A
    candidate naming a class_key the catalog does not have is reported under
    ``unknown_classes`` and skipped rather than invented.
"""

from __future__ import annotations

import asyncio
import json
import os
from datetime import date
from pathlib import Path
from typing import Any

import yaml

from eventlex import plain
from eventlex.core.vocab import CANONICAL_FIELDS, KNOWLEDGE_PROVENANCE, normalize_value_format
from eventlex.db import execute, fetch, fetchval, get_pool
from eventlex.logging import get_logger
from eventlex.sources.base import Asset, NotSupported, adapter_for

log = get_logger(__name__)

# Probe budget. One batched query per discriminator field per window keeps a
# handful of candidates inside a couple of queries; a per-candidate probe
# would not scale and would abuse a source that runs hot.
PROBE_WINDOW_H = 24
# Second pass over the misses only. A behaviour absent from 24h of traffic is
# not necessarily absent from the deployment — an audit-tamper action or a
# privilege grant can be genuinely rare and still be exactly the highest-value
# thing worth naming. Treating a 24h zero as a real absence would push the
# highest-value candidates toward rejection.
PROBE_RARE_WINDOW_H = 168
# Rare hits ride back in the same counts dict under a reserved key prefix so
# the probe keeps one return shape; build_proposals unpacks it.
_RARE_PREFIX = "\x00rare\x00"
# Set only when the wide pass actually completed. Without it, a probe that
# failed to run is indistinguishable from "genuinely absent for a week", and a
# proposal would assert an absence nothing measured.
_RARE_OK = "\x00rare_ok\x00"
PROBE_VALUE_BATCH = 25
PROBE_PRESENCE_SAMPLE = 2000
MAX_ASSETS_PER_RUN = 25


def _as_date(raw: Any) -> Any:
    """YAML dates arrive as strings; asyncpg needs a real ``date`` object — it
    picks an encoder from the Python type before the statement's ``::date``
    cast is ever applied, so a string raises DataError. Unparseable input
    becomes NULL rather than failing the whole import over a cosmetic field."""
    if raw is None or isinstance(raw, date):
        return raw
    try:
        return date.fromisoformat(str(raw).strip())
    except ValueError:
        log.warning("unparseable fetched_at in corpus", extra={"value": str(raw)[:40]})
        return None


def _knowledge_dir() -> Path:
    raw = os.environ.get("EVENTLEX_KNOWLEDGE_DIR")
    if raw:
        return Path(raw).expanduser()
    return Path(__file__).resolve().parent.parent / "knowledge"


def load_corpus(dir: Path | None = None) -> dict[str, Any]:  # noqa: A002 - matches the public shape
    """Read the vendored corpus: ``sources.yaml``, one asset per file under
    ``bindings/*.yaml``, and the optional ``applications.yaml``. A missing
    optional file is absent, not fatal — a checkout with only the
    hand-curated sources still imports what it has."""
    base = dir or _knowledge_dir()
    out: dict[str, Any] = {"sources": [], "bindings": [], "applications": {}}

    sources_path = base / "sources.yaml"
    if sources_path.is_file():
        with sources_path.open(encoding="utf-8") as f:
            out["sources"] = (yaml.safe_load(f) or {}).get("sources") or []
    else:
        log.warning("knowledge corpus file missing", extra={"corpus_file": "sources.yaml"})

    bindings_dir = base / "bindings"
    if bindings_dir.is_dir():
        for path in sorted(bindings_dir.glob("*.yaml")):
            with path.open(encoding="utf-8") as f:
                doc = yaml.safe_load(f) or {}
            if doc.get("asset_id"):
                out["bindings"].append(doc)
            else:
                log.warning("binding file missing asset_id", extra={"corpus_file": path.name})
    else:
        log.warning("knowledge corpus directory missing", extra={"corpus_file": "bindings/"})

    apps_path = base / "applications.yaml"
    if apps_path.is_file():
        with apps_path.open(encoding="utf-8") as f:
            out["applications"] = yaml.safe_load(f) or {}

    return out


# ── citations ─────────────────────────────────────────────────────────────


def _sources_by_key(corpus: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {s["source_key"]: s for s in corpus.get("sources") or []}


def _source_title(corpus: dict[str, Any], source_key: str | None) -> str:
    src = _sources_by_key(corpus).get(source_key or "")
    return (src or {}).get("title") or source_key or "a cited source"


def _citation_text(corpus: dict[str, Any], source_key: str | None, url: str | None) -> str:
    """Human-readable citation for the rationale / plain-language block."""
    src = _sources_by_key(corpus).get(source_key or "")
    if not src:
        return url or source_key or "uncited"
    rev = src.get("revision")
    label = f"{src['title']} ({rev})" if rev else src["title"]
    return f"{label} — {url}" if url else label


# ── pure derivation ──────────────────────────────────────────────────────────


def derive_candidates(corpus: dict[str, Any]) -> list[dict[str, Any]]:
    """Per-asset candidate bundles, in the shape probe/publish expect.

    Every candidate carries its own ``source_key`` and ``citation`` URL, so a
    published fact can always answer "which document, exactly, said so"
    without a second lookup beyond ``sources.yaml``."""
    out: list[dict[str, Any]] = []
    for a in corpus.get("bindings") or []:
        asset_id = a["asset_id"]
        events: list[dict[str, Any]] = []
        for b in a.get("event_candidates") or []:
            events.append(
                {
                    "discriminator_field": b["discriminator_field"],
                    "discriminator_value": str(b["discriminator_value"]),
                    "class_key": b["class_key"],
                    "confidence": float(b["confidence"]),
                    "source_key": b["source_key"],
                    "citation": b["citation"],
                    "caveat": b.get("caveat"),
                }
            )
        fields: list[dict[str, Any]] = []
        for b in a.get("field_candidates") or []:
            if b["canonical_field"] not in CANONICAL_FIELDS:
                raise ValueError(f"{asset_id}: unknown canonical_field {b['canonical_field']!r}")
            fmt = b.get("value_format")
            if fmt is not None and normalize_value_format(fmt) is None:
                raise ValueError(f"{asset_id}: unknown value_format {fmt!r}")
            fields.append(
                {
                    "canonical_field": b["canonical_field"],
                    "source_path": b["source_path"],
                    "class_key": b.get("class_key"),
                    "value_format": fmt,
                    "confidence": float(b["confidence"]),
                    "source_key": b["source_key"],
                    "citation": b["citation"],
                    "caveat": b.get("caveat"),
                }
            )
        gaps = [
            {
                "summary": " ".join(str(g["summary"]).split()),
                "source_key": g.get("source_key"),
                "citation": g.get("citation"),
            }
            for g in a.get("gaps") or []
        ]
        out.append(
            {
                "asset_id": asset_id,
                "event_candidates": events,
                "field_candidates": fields,
                "gaps": gaps,
            }
        )
    return out


def split_unknown_classes(
    bundle: dict[str, Any], known: set[str]
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """The catalog owns class creation, not this importer. A candidate whose
    ``class_key`` the catalog does not (yet) have is not ours to invent — split
    it out so the caller can report it and skip it instead of failing the
    whole asset over one corpus/catalog mismatch."""
    unknown: list[dict[str, Any]] = []
    events = []
    for c in bundle["event_candidates"]:
        if c["class_key"] in known:
            events.append(c)
        else:
            unknown.append(
                {
                    "asset_id": bundle["asset_id"],
                    "kind": "event",
                    "discriminator_value": c["discriminator_value"],
                    "class_key": c["class_key"],
                }
            )
    fields = []
    for c in bundle["field_candidates"]:
        if c.get("class_key") and c["class_key"] not in known:
            unknown.append(
                {
                    "asset_id": bundle["asset_id"],
                    "kind": "field",
                    "source_path": c["source_path"],
                    "class_key": c["class_key"],
                }
            )
        else:
            fields.append(c)
    return {**bundle, "event_candidates": events, "field_candidates": fields}, unknown


async def known_class_keys(conn: Any) -> dict[str, str | None]:
    """{class_key: risk_tier} for every active class in the catalog."""
    rows = await conn.fetch("SELECT class_key, risk_tier FROM ontology.event_classes WHERE status = 'active'")
    return {r["class_key"]: r["risk_tier"] for r in rows}


# ── live probing ─────────────────────────────────────────────────────────────


async def _value_counts(
    adapter: Any, asset: Asset, field: str, values: list[str], hours: int
) -> dict[str, int]:
    try:
        return await asyncio.to_thread(adapter.value_counts, asset, field, values, hours) or {}
    except NotSupported:
        return {}


async def _field_presence(
    adapter: Any, asset: Asset, family_expr: str | None, paths: list[str], sample: int
) -> dict[str, float]:
    try:
        return await asyncio.to_thread(adapter.field_presence, asset, family_expr, paths, sample) or {}
    except NotSupported:
        return {}


async def probe_asset(asset: Asset, bundle: dict[str, Any]) -> tuple[dict[str, int], dict[str, float], str]:
    """Probe one asset's candidates against its registered adapter. Returns
    (value counts, field coverage, a human-readable note).

    Batched per discriminator field, ``PROBE_VALUE_BATCH`` values per query, so
    a handful of candidates cost a query or two rather than one per value.
    Every 24h miss gets a second, wider look (``PROBE_RARE_WINDOW_H``); ``_RARE_OK``
    is only set once that wide pass actually ran, so a probe that failed to
    execute is never confused with a week of genuine silence."""
    try:
        adapter = adapter_for(asset)
    except KeyError:
        return {}, {}, f"not probed: no adapter registered for source {asset.source!r}"

    by_field: dict[str, list[str]] = {}
    for c in bundle["event_candidates"]:
        by_field.setdefault(c["discriminator_field"], []).append(c["discriminator_value"])

    counts: dict[str, int] = {}
    probed_any = False
    for field, values in by_field.items():
        for i in range(0, len(values), PROBE_VALUE_BATCH):
            got = await _value_counts(
                adapter, asset, field, values[i : i + PROBE_VALUE_BATCH], PROBE_WINDOW_H
            )
            probed_any = probed_any or bool(got)
            counts.update(got)

    # Widen only for the misses. A rare behaviour is not an absent one, and
    # the rare ones tend to carry the most detection value.
    rare: dict[str, int] = {}
    rare_ok = False
    total_missed = 0
    if probed_any:
        for field, values in by_field.items():
            missed = [v for v in values if not counts.get(v)]
            total_missed += len(missed)
            for i in range(0, len(missed), PROBE_VALUE_BATCH):
                batch = missed[i : i + PROBE_VALUE_BATCH]
                got = await _value_counts(adapter, asset, field, batch, PROBE_RARE_WINDOW_H)
                # An empty dict means the probe failed OR every value in the
                # batch is truly absent; value_counts cannot tell us which, so
                # a batch returning nothing at all counts as inconclusive.
                if got:
                    rare_ok = True
                    rare.update({k: v for k, v in got.items() if v})

    paths = [c["source_path"] for c in bundle["field_candidates"]]
    coverage: dict[str, float] = {}
    if paths:
        # Measure inside the discriminator's own family: the honest denominator.
        first_field = next(iter(by_field), None)
        family_expr = adapter.exists_expr(first_field) if first_field else None
        coverage = await _field_presence(adapter, asset, family_expr, paths, PROBE_PRESENCE_SAMPLE)

    total = sum(len(v) for v in by_field.values())
    matched = sum(1 for vs in by_field.values() for v in vs if counts.get(v))
    if rare:
        counts = {**counts, **{f"{_RARE_PREFIX}{k}": v for k, v in rare.items()}}
    if rare_ok:
        counts = {**counts, _RARE_OK: 1}
    note = (
        f"probed {matched}/{total} values in {PROBE_WINDOW_H}h"
        + (f", {len(rare)} more found only in {PROBE_RARE_WINDOW_H}h" if rare else "")
        + (
            ""
            if rare_ok or not total_missed
            else f", {PROBE_RARE_WINDOW_H}h pass inconclusive for {total_missed}"
        )
        + f", {len(coverage)}/{len(paths)} paths"
    )
    return counts, coverage, note


# ── proposal assembly ────────────────────────────────────────────────────────


async def _published_class(asset_id: str, disc: str, value: str) -> str | None:
    return await fetchval(
        """
        SELECT class_key FROM ontology.event_bindings
         WHERE asset_id = $1 AND discriminator_field = $2
           AND discriminator_value = $3 AND status = 'published'
        """,
        asset_id,
        disc,
        value,
    )


async def build_proposals(
    corpus: dict[str, Any],
    asset: dict[str, Any],
    bundle: dict[str, Any],
    counts: dict[str, int],
    coverage: dict[str, float],
    class_tiers: dict[str, str | None],
) -> list[dict[str, Any]]:
    """Publisher-ready proposals with validation, dedupe and plain language.

    ``grounded`` is always True here — an uncited candidate cannot exist,
    ``derive_candidates`` raises on one. ``live`` is the probe's own verdict:
    None = inconclusive (never probed, or the wide pass didn't complete),
    True = the probe saw a matching event (in either window), False = both
    windows ran and found nothing. Only True may auto-publish; False keeps a
    candidate out of auto-publish without asserting the mapping is wrong.
    """
    from eventlex.discovery import validator  # written concurrently elsewhere; kept lazy on purpose

    asset_id = asset["asset_id"]
    out: list[dict[str, Any]] = []

    for c in bundle["event_candidates"]:
        value, disc = c["discriminator_value"], c["discriminator_field"]
        count = counts.get(value)
        rare_count = counts.get(f"{_RARE_PREFIX}{value}")
        if count or rare_count:
            live: bool | None = True
        elif not counts:
            live = None
        elif counts.get(_RARE_OK):
            live = False
        else:
            live = None
        existing = await _published_class(asset_id, disc, value)
        conflict = await validator._event_conflict(asset_id, disc, value, c["class_key"])
        if existing == c["class_key"]:
            continue  # already the published truth — nothing to say
        ptype = "update_event_binding" if existing else "new_event_binding"
        citation = _citation_text(corpus, c["source_key"], c["citation"])
        payload = {
            "discriminator_field": disc,
            "discriminator_value": value,
            "class_key": c["class_key"],
            "confidence": c["confidence"],
            "refs": {"source_key": c["source_key"], "citation": c["citation"]},
            "plain": plain.knowledge_plain(
                kind="event",
                subject=value,
                class_key=c["class_key"],
                title=_source_title(corpus, c["source_key"]),
                citation=citation,
                live_count=count,
                coverage=None,
                caveat=c.get("caveat"),
                risk_tier=class_tiers.get(c["class_key"]),
                rare_count=rare_count,
                rare_window_h=PROBE_RARE_WINDOW_H,
                wide_probe_ran=bool(counts.get(_RARE_OK)),
            ),
        }
        if c.get("caveat"):
            payload["caveat"] = c["caveat"]
        if existing:
            payload["replaces_class_key"] = existing
        checks = {
            "grounded": True,
            "live": live,
            "live_count_24h": count,
            "live_count_168h": rare_count,
            "wide_probe_ran": bool(counts.get(_RARE_OK)),
            "probe_window_h": PROBE_RARE_WINDOW_H if (rare_count and not count) else PROBE_WINDOW_H,
            "citation": citation,
        }
        out.append(
            {
                "proposal_type": ptype,
                "payload": payload,
                "rationale": (
                    f"{citation}. "
                    + (f"Refines the published mapping {existing} → {c['class_key']}. " if existing else "")
                    + (
                        f"Live probe: {count:,} events in {PROBE_WINDOW_H}h."
                        if count
                        else (
                            f"RARE: no events in {PROBE_WINDOW_H}h but {rare_count:,} in "
                            f"{PROBE_RARE_WINDOW_H}h."
                            if rare_count
                            else (
                                f"Live probe: 0 events in {PROBE_RARE_WINDOW_H}h."
                                if counts.get(_RARE_OK)
                                else "Live probe inconclusive."
                            )
                        )
                    )
                    + (f" CAVEAT: {c['caveat']}" if c.get("caveat") else "")
                ),
                "confidence": c["confidence"],
                "validation": {
                    "passed": bool(live) and not conflict["conflicts"] and not existing,
                    "conflicts": conflict["conflicts"] or bool(existing),
                    "checks": checks,
                },
                "dedupe": {
                    "already_published": False,
                    "open_proposal": await validator._open_proposal(
                        asset_id, ptype, "discriminator_value", value
                    ),
                },
            }
        )

    for c in bundle["field_candidates"]:
        path = c["source_path"]
        measured_now = coverage.get(path)
        cov = measured_now
        live = None if not coverage and measured_now is None else bool(measured_now)
        conflict = await validator._field_conflict(asset_id, c["canonical_field"], path)
        if conflict["already_published"]:
            continue
        citation = _citation_text(corpus, c["source_key"], c["citation"])
        payload = {
            "canonical_field": c["canonical_field"],
            "source_path": path,
            "class_key": c.get("class_key"),
            "value_format": c.get("value_format"),
            "coverage_ratio": cov,
            "confidence": c["confidence"],
            "refs": {"source_key": c["source_key"], "citation": c["citation"]},
            "plain": plain.knowledge_plain(
                kind="field",
                subject=path,
                class_key=c.get("class_key") or c["canonical_field"],
                title=_source_title(corpus, c["source_key"]),
                citation=citation,
                live_count=None,
                coverage=cov,
                caveat=c.get("caveat"),
                risk_tier=None,
            ),
        }
        if c.get("caveat"):
            payload["caveat"] = c["caveat"]
        out.append(
            {
                "proposal_type": "new_field_binding",
                "payload": payload,
                "rationale": (
                    f"{citation}. "
                    + (
                        f"Live presence probe: {cov * 100:.0f}% of sampled events."
                        if measured_now is not None
                        else "No coverage measurement."
                    )
                    + (f" CAVEAT: {c['caveat']}" if c.get("caveat") else "")
                ),
                "confidence": c["confidence"],
                "validation": {
                    "passed": bool(live) and not conflict["conflicts"],
                    "conflicts": conflict["conflicts"],
                    "checks": {"grounded": True, "live": live, "coverage": cov, "citation": citation},
                },
                "dedupe": {
                    "already_published": False,
                    "open_proposal": await validator._open_proposal(
                        asset_id, "new_field_binding", "source_path", path
                    ),
                },
            }
        )
    return out


# ── writers ──────────────────────────────────────────────────────────────────


async def supersede_stale(conn: Any, asset_id: str, run_id: str) -> int:
    """Retire this importer's own still-open proposals for one asset.

    Needed the moment the corpus or the probe improves: a plain re-run DEDUPES
    against open proposals (that is what keeps re-runs idempotent), so a
    corrected candidate would never reach an analyst — they would keep reading
    the stale verdict. Status ``superseded`` (not ``rejected``) because nobody
    judged the mapping wrong; a better-evidenced version of the same question
    is replacing it.

    Deliberately narrow. It touches ONLY rows that are still open AND were
    created by a knowledge_import run — never a proposal from a different
    discovery job, never one an analyst has already ruled on, and never the
    current run's own output."""
    return int(
        await conn.fetchval(
            """
        WITH stale AS (
            UPDATE ontology.change_proposals cp
               SET status = 'superseded', resolved_at = now(),
                   resolved_by = 'system:knowledge_import (re-probed)'
             WHERE cp.asset_id = $1
               AND cp.status IN ('pending_validation', 'validated', 'pending_review')
               AND cp.discovery_run_id IN (
                     SELECT run_id FROM ontology.discovery_runs
                      WHERE run_type = 'knowledge_import'
                   )
               AND cp.discovery_run_id <> $2::uuid
            RETURNING 1
        )
        SELECT count(*) FROM stale
        """,
            asset_id,
            run_id,
        )
        or 0
    )


async def upsert_sources(conn: Any, corpus: dict[str, Any], run_id: str) -> int:
    changed = 0
    for s in corpus.get("sources") or []:
        changed += (
            await conn.fetchval(
                """
            INSERT INTO ontology.knowledge_sources AS ks
                (source_key, kind, locator, title, purpose, status, revision,
                 fetched_at, last_imported_at, last_import_run_id, facts, notes)
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8::date, now(), $9::uuid, '{}'::jsonb, $10)
            ON CONFLICT (source_key) DO UPDATE SET
                kind = EXCLUDED.kind, locator = EXCLUDED.locator,
                title = EXCLUDED.title, purpose = EXCLUDED.purpose,
                status = EXCLUDED.status, revision = EXCLUDED.revision,
                fetched_at = EXCLUDED.fetched_at, last_imported_at = now(),
                last_import_run_id = EXCLUDED.last_import_run_id,
                notes = EXCLUDED.notes, updated_at = now()
            RETURNING 1
            """,
                s["source_key"],
                s["kind"],
                s["locator"],
                s["title"],
                " ".join((s.get("purpose") or "").split()),
                s.get("status", "active"),
                s.get("revision"),
                _as_date(s.get("fetched_at")),
                run_id,
                " ".join((s.get("notes") or "").split()) or None,
            )
        ) or 0
    return changed


async def upsert_applications(conn: Any, corpus: dict[str, Any]) -> dict[str, int]:
    """Optional, generic application inventory: which application a service
    belongs to, its criticality and compliance scope, and how to reach its
    owner. Nothing here is probed — it is configuration, recorded as given."""
    apps = corpus.get("applications") or {}
    n_apps = n_svc = 0
    for a in apps.get("applications") or []:
        n_apps += (
            await conn.fetchval(
                """
            INSERT INTO ontology.applications AS t
                (app_id, name, parent_app_id, is_subsection, tier, exposure, category,
                 business_unit, audiences, data_sensitivity, compliance, lifecycle,
                 owner, description, source_key, evidence)
            VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9::text[],$10::text[],$11::text[],
                    $12,$13,$14,$15,'{}'::jsonb)
            ON CONFLICT (app_id) DO UPDATE SET
                name = EXCLUDED.name, parent_app_id = EXCLUDED.parent_app_id,
                is_subsection = EXCLUDED.is_subsection, tier = EXCLUDED.tier,
                exposure = EXCLUDED.exposure, category = EXCLUDED.category,
                business_unit = EXCLUDED.business_unit, audiences = EXCLUDED.audiences,
                data_sensitivity = EXCLUDED.data_sensitivity, compliance = EXCLUDED.compliance,
                lifecycle = EXCLUDED.lifecycle, owner = EXCLUDED.owner,
                description = EXCLUDED.description, source_key = EXCLUDED.source_key,
                updated_at = now()
            RETURNING 1
            """,
                a["app_id"],
                a["name"],
                a.get("parent_app_id"),
                bool(a.get("is_subsection")),
                a.get("tier"),
                a.get("exposure"),
                a.get("category"),
                a.get("business_unit"),
                list(a.get("audiences") or []),
                list(a.get("data_sensitivity") or []),
                list(a.get("compliance") or []),
                a.get("lifecycle"),
                a.get("owner"),
                " ".join((a.get("description") or "").split()) or None,
                a.get("source_key"),
            )
        ) or 0

        for s in a.get("services") or []:
            n_svc += (
                await conn.fetchval(
                    """
                INSERT INTO ontology.application_services AS t
                    (service_id, app_id, name, repo, repo_url, group_name, service_type,
                     tier, owner, contacts, department, artifact_type, lifecycle,
                     compliance, source_patterns, live_source, evidence)
                VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10::jsonb,$11,$12,$13,
                        $14::text[],$15::text[],'{}'::jsonb,'{}'::jsonb)
                ON CONFLICT (service_id) DO UPDATE SET
                    app_id = EXCLUDED.app_id, name = EXCLUDED.name, repo = EXCLUDED.repo,
                    repo_url = EXCLUDED.repo_url, group_name = EXCLUDED.group_name,
                    service_type = EXCLUDED.service_type, tier = EXCLUDED.tier,
                    owner = EXCLUDED.owner, contacts = EXCLUDED.contacts,
                    department = EXCLUDED.department, artifact_type = EXCLUDED.artifact_type,
                    lifecycle = EXCLUDED.lifecycle, compliance = EXCLUDED.compliance,
                    source_patterns = EXCLUDED.source_patterns, updated_at = now()
                RETURNING 1
                """,
                    s["service_id"],
                    a["app_id"],
                    s["name"],
                    s.get("repo"),
                    s.get("repo_url"),
                    s.get("group_name"),
                    s.get("service_type"),
                    s.get("tier"),
                    s.get("owner"),
                    json.dumps(s.get("contacts") or {}),
                    s.get("department"),
                    s.get("artifact_type"),
                    s.get("lifecycle"),
                    list(s.get("compliance") or []),
                    list(s.get("source_patterns") or []),
                )
            ) or 0
    return {"applications": n_apps, "application_services": n_svc}


async def stamp_asset(conn: Any, asset_id: str, source_keys: list[str]) -> int:
    """Mark the asset as knowledge-imported and record which sources cited it.

    Both facts are written idempotently — a tag union (never removes a tag an
    analyst added by hand) and a wholesale SET of the citation list (so a
    source dropped from the corpus disappears here too, instead of merely
    never being re-added). The two conditions sit inside one guard scoped to
    this asset_id: every alternative must stay inside the parenthesised group
    that follows the asset predicate, or a truthy branch on one row's tags or
    notes would rewrite every asset in the table; a regression test keeps
    this file honest about that."""
    tag = ["knowledge_imported"]
    keys = json.dumps(sorted(set(source_keys)))
    return (
        await conn.fetchval(
            """
        UPDATE ontology.telemetry_assets AS ta
           SET tags = (SELECT ARRAY(SELECT DISTINCT unnest(ta.tags || $2::text[]))),
               profile_notes = COALESCE(ta.profile_notes, '{}'::jsonb)
                   || jsonb_build_object('knowledge_sources', $3::jsonb),
               updated_at = now()
         WHERE ta.asset_id = $1
           AND (
                NOT (ta.tags @> $2::text[])
             OR COALESCE(ta.profile_notes->'knowledge_sources', '[]'::jsonb) <> $3::jsonb
           )
        RETURNING 1
        """,
            asset_id,
            tag,
            keys,
        )
    ) or 0


async def record_gaps(conn: Any, asset_id: str, gaps: list[dict[str, Any]]) -> int:
    """Stated coverage gaps land on the asset as facts, not bindings — "the
    vendor documents this behaviour and we cannot see it here" is knowledge
    worth querying. SET wholesale (not appended): idempotent on a re-run, and
    a gap that disappeared from the corpus disappears here too."""
    entries = [
        {"summary": g["summary"], "source_key": g.get("source_key"), "citation": g.get("citation")}
        for g in gaps
    ]
    return (
        await conn.fetchval(
            """
        UPDATE ontology.telemetry_assets
           SET profile_notes = COALESCE(profile_notes, '{}'::jsonb)
               || jsonb_build_object('knowledge_gaps', $2::jsonb),
               updated_at = now()
         WHERE asset_id = $1
           AND COALESCE(profile_notes->'knowledge_gaps', '[]'::jsonb) <> $2::jsonb
        RETURNING 1
        """,
            asset_id,
            json.dumps(entries),
        )
    ) or 0


# ── action ───────────────────────────────────────────────────────────────────


async def _rehome_missing_assets(corpus: dict[str, Any], alias: dict[str, str]) -> None:
    """A corpus file names the asset its facts were written for (``splunk:idp_okta``). When that
    asset does not exist but exactly one registered asset has the same scope under another source
    (``postgres_json:idp_okta``), the facts are applied there — the vendor's log reaching you through
    a different store. Ambiguity (several candidates) is left alone and logged."""
    wanted = sorted({str(d.get("asset_id") or "") for d in corpus.get("bindings") or []})
    if not wanted:
        return
    try:
        rows = await fetch(
            "SELECT asset_id, scope FROM ontology.telemetry_assets WHERE registry_status <> 'disabled'"
        )
    except Exception as e:  # noqa: BLE001 — a lookup failure leaves the corpus as written
        log.warning("asset re-home lookup failed", extra={"error": f"{type(e).__name__}: {e}"})
        return
    present = {r["asset_id"] for r in rows}
    by_scope: dict[str, list[str]] = {}
    for r in rows:
        by_scope.setdefault(r["scope"], []).append(r["asset_id"])
    for doc in corpus.get("bindings") or []:
        aid = str(doc.get("asset_id") or "")
        if aid in present or aid in alias.values():
            continue
        candidates = by_scope.get(aid.partition(":")[2], [])
        if len(candidates) == 1:
            log.info("corpus asset re-homed", extra={"corpus_asset": aid, "asset_id": candidates[0]})
            doc["asset_id"] = candidates[0]
        elif candidates:
            log.warning(
                "corpus asset ambiguous; left as written",
                extra={"corpus_asset": aid, "candidates": candidates},
            )


async def run(event: dict[str, Any]) -> dict[str, Any]:
    """Action ``knowledge_import``.

    Optional event keys:
      asset_ids   restrict to these assets — the ids the corpus will be applied to,
                  after any alias / override / re-homing (default: every asset)
      skip_probe  true = derive and queue without live probing (offline/dry runs)
      dry_run     true = derive and report, write nothing
      refresh     true = supersede this importer's own still-open proposals for
                  the targeted assets first, so a corrected corpus or a better
                  probe actually reaches the analyst instead of being deduped
                  away. Never touches analyst-resolved rows or another job's
                  proposals.
      asset_alias {corpus asset_id: your asset_id} — apply the corpus's facts to
                  an asset under a different id (the same vendor's log reaching
                  you through another store).
      source_override  a source key; every corpus asset id is re-homed under it
                  (``splunk:idp_okta`` → ``<source>:idp_okta``). Paths must
                  still be valid for that adapter — this fits stores that keep
                  the vendor's raw JSON shape.
    """
    corpus = load_corpus()
    alias = {str(k): str(v) for k, v in (event.get("asset_alias") or {}).items()}
    override = str(event.get("source_override") or "").strip()
    for doc in corpus.get("bindings") or []:
        aid = str(doc.get("asset_id") or "")
        if aid in alias:
            doc["asset_id"] = alias[aid]
        elif override and ":" in aid:
            doc["asset_id"] = f"{override}:{aid.partition(':')[2]}"
    # A dry run reports the corpus as written and touches nothing, so re-homing (a lookup) is skipped.
    if not override and not event.get("dry_run"):
        await _rehome_missing_assets(corpus, alias)
    bundles = derive_candidates(corpus)
    only = set(event.get("asset_ids") or [])
    if only:
        bundles = [b for b in bundles if b["asset_id"] in only]
    bundles = bundles[:MAX_ASSETS_PER_RUN]

    if event.get("dry_run"):
        return {
            "dry_run": True,
            "sources": len(corpus.get("sources") or []),
            "assets": [
                {
                    "asset_id": b["asset_id"],
                    "events": len(b["event_candidates"]),
                    "fields": len(b["field_candidates"]),
                }
                for b in bundles
            ],
            "gaps": sum(len(b["gaps"]) for b in bundles),
        }

    from eventlex.discovery import publisher  # written concurrently elsewhere; kept lazy on purpose

    run_id = str(
        await fetchval(
            "INSERT INTO ontology.discovery_runs (run_type, status, triggered_by) "
            "VALUES ('knowledge_import', 'running', $1) RETURNING run_id",
            "on_demand" if event.get("triggered_by") == "on_demand" else "scheduled",
        )
    )

    result: dict[str, Any] = {"run_id": run_id, "assets": {}, "unknown_classes": []}
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            result["knowledge_sources"] = await upsert_sources(conn, corpus, run_id)
            result |= await upsert_applications(conn, corpus)
            class_tiers = await known_class_keys(conn)

        asset_rows = {
            r["asset_id"]: dict(r)
            for r in await fetch(
                """
                SELECT asset_id, source, scope, selector, family_key, sensitivity,
                       identity_realm, tags
                  FROM ontology.telemetry_assets
                 WHERE asset_id = ANY($1::text[])
                """,
                [b["asset_id"] for b in bundles],
            )
        }

        for bundle in bundles:
            row = asset_rows.get(bundle["asset_id"])
            if not row:
                result["assets"][bundle["asset_id"]] = {"skipped": "no asset row — register the asset first"}
                continue
            asset = Asset.from_row(row)

            bundle, unknown = split_unknown_classes(bundle, set(class_tiers))
            result["unknown_classes"].extend(unknown)

            counts, coverage, probe_note = (
                ({}, {}, "probe skipped by request")
                if event.get("skip_probe")
                else await probe_asset(asset, bundle)
            )
            superseded = 0
            async with pool.acquire() as conn:
                await stamp_asset(
                    conn,
                    bundle["asset_id"],
                    [c["source_key"] for c in bundle["event_candidates"] + bundle["field_candidates"]],
                )
                if event.get("refresh"):
                    superseded = await supersede_stale(conn, bundle["asset_id"], run_id)
                if bundle["gaps"]:
                    await record_gaps(conn, bundle["asset_id"], bundle["gaps"])

            proposals = await build_proposals(
                corpus,
                {"asset_id": asset.asset_id, "source": asset.source},
                bundle,
                counts,
                coverage,
                class_tiers,
            )
            published = await publisher.write_and_publish(
                bundle["asset_id"],
                proposals,
                run_id,
                provenance=KNOWLEDGE_PROVENANCE,
                origin="knowledge_import",
                proposed_by="system:knowledge_import",
                release_summary=f"knowledge import: {bundle['asset_id']}",
            )
            result["assets"][bundle["asset_id"]] = {
                "superseded_stale": superseded,
                "probe": probe_note,
                "values_matched": sum(1 for v in counts.values() if v),
                "values_probed": len(counts),
                "candidates": len(proposals),
                "unknown_classes": len(unknown),
                **published,
            }
            await execute(
                "UPDATE ontology.discovery_runs SET assets_touched = assets_touched + 1, "
                "proposals_created = proposals_created + $2 WHERE run_id = $1::uuid",
                run_id,
                published["auto_published"] + published["queued_for_review"],
            )

        await execute(
            "UPDATE ontology.discovery_runs SET status = 'complete', finished_at = now() "
            "WHERE run_id = $1::uuid",
            run_id,
        )
    except Exception as e:  # noqa: BLE001 — a failed import must be visible, not silent
        await execute(
            "UPDATE ontology.discovery_runs SET status = 'failed', finished_at = now(), "
            "error = $2 WHERE run_id = $1::uuid",
            run_id,
            f"{type(e).__name__}: {e}"[:2000],
        )
        log.error("knowledge import failed", extra={"error": f"{type(e).__name__}: {e}"})
        raise
    return result
