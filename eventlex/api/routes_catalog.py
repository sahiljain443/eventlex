"""Read-only catalog surfaces: event classes, the landing-page graph, imported knowledge, and the
application inventory."""

# ruff: noqa: B008 — Depends()/require_role() in argument defaults is FastAPI's dependency-
# injection idiom, not the mutable-default-argument bug B008 exists to catch.
from __future__ import annotations

import json
import re
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query

from eventlex import db
from eventlex.api.auth import CurrentUser, require_role
from eventlex.core import CANONICAL_FIELDS, FIELD_CROSSWALKS, IDENTITY_FIELDS

router = APIRouter(tags=["ontology"])

# Statuses that mean "nobody has ruled on this yet" — used by the graph's open-proposal count.
_OPEN_PROPOSAL_STATUSES = ("pending_validation", "validated", "pending_review")


def _external_refs(raw: Any) -> dict[str, Any]:
    return json.loads(raw) if isinstance(raw, str) else (raw or {})


@router.get("/ontology/classes")
async def list_classes(user: CurrentUser = Depends(require_role("viewer"))) -> list[dict[str, Any]]:
    rows = await db.fetch(
        """
        SELECT c.class_key, c.category, c.ocsf_class_uid, c.ocsf_activity_id,
               c.description, c.canonical_fields, c.analyst_terms, c.status,
               c.seeded, c.updated_at, c.risk_tier, c.external_refs,
               (SELECT count(*) FROM ontology.event_bindings eb
                 WHERE eb.class_key = c.class_key AND eb.status = 'published') AS published_bindings
          FROM ontology.event_classes c
      ORDER BY CASE c.risk_tier WHEN 'critical' THEN 0 WHEN 'high' THEN 1
                                WHEN 'medium' THEN 2 WHEN 'low' THEN 3 ELSE 4 END,
               c.category, c.class_key
        """,
    )
    out = []
    for r in rows:
        d = dict(r)
        d["canonical_fields"] = (
            json.loads(d["canonical_fields"])
            if isinstance(d["canonical_fields"], str)
            else d["canonical_fields"]
        )
        refs = _external_refs(d.get("external_refs"))
        d["external_refs"] = refs
        d["crosswalks"] = refs.get("crosswalks") or {}
        out.append(d)
    return out


@router.get("/ontology/graph")
async def graph(user: CurrentUser = Depends(require_role("viewer"))) -> dict[str, Any]:
    """Everything the ontology landing page's hub-and-spoke map needs, in one read: registry
    assets, active event classes, PUBLISHED event and field bindings, published identity joins, the
    recorded knowledge gaps, and the shared vocabulary.

    Published-only by design — the map shows what a consumer can lean on today; everything still in
    flight belongs to the review docket. Discovered-only assets are left out unless something has
    been published on them, so a long tail of zero-signal census rows does not crowd the ring.
    """
    release_id = await db.fetchval("SELECT max(release_id) FROM ontology.releases")
    assets = await db.fetch(
        """
        SELECT a.asset_id, a.source, a.scope, a.registry_status, a.identity_realm,
               a.sensitivity, a.selector, a.profile_priority,
               (SELECT count(*) FROM ontology.change_proposals cp
                 WHERE cp.asset_id = a.asset_id AND cp.status = ANY($1::text[])) AS open_proposals
          FROM ontology.telemetry_assets a
         WHERE a.registry_status <> 'discovered'
            OR EXISTS (SELECT 1 FROM ontology.event_bindings b
                        WHERE b.asset_id = a.asset_id AND b.status = 'published')
            OR EXISTS (SELECT 1 FROM ontology.field_bindings b
                        WHERE b.asset_id = a.asset_id AND b.status = 'published')
      ORDER BY a.source, a.scope
        """,
        list(_OPEN_PROPOSAL_STATUSES),
    )
    classes = await db.fetch(
        """
        SELECT class_key, category, risk_tier, description, seeded, external_refs
          FROM ontology.event_classes
         WHERE status = 'active'
      ORDER BY class_key
        """
    )
    event_bindings = await db.fetch(
        """
        SELECT b.asset_id, b.class_key, b.discriminator_field, b.discriminator_value,
               b.confidence, b.provenance, b.evidence->>'caveat' AS caveat
          FROM ontology.event_bindings b
         WHERE b.status = 'published'
      ORDER BY b.asset_id, b.class_key, b.discriminator_value
        """
    )
    field_bindings = await db.fetch(
        """
        SELECT b.asset_id, b.class_key, b.canonical_field, b.source_path, b.value_format,
               b.coverage_ratio, b.confidence, b.provenance, b.evidence->>'caveat' AS caveat
          FROM ontology.field_bindings b
         WHERE b.status = 'published'
      ORDER BY b.asset_id, b.canonical_field, b.class_key NULLS FIRST
        """
    )
    identity_links = await db.fetch(
        """
        SELECT link_id, from_asset_id, from_canonical_field, to_asset_id, to_canonical_field,
               provenance, confidence
          FROM ontology.identity_key_bindings
         WHERE status = 'published'
      ORDER BY from_asset_id, from_canonical_field
        """
    )
    gaps = await db.fetch(
        """
        SELECT a.asset_id,
               COALESCE(g->>'concept', g->>'source_key', 'coverage_gap') AS concept,
               COALESCE(g->>'reason', g->>'summary') AS reason
          FROM ontology.telemetry_assets a,
               jsonb_array_elements(COALESCE(a.profile_notes->'knowledge_gaps', '[]'::jsonb)) g
      ORDER BY a.asset_id, COALESCE(g->>'concept', g->>'source_key', 'coverage_gap')
        """
    )
    classes_out = []
    for r in classes:
        d = dict(r)
        refs = _external_refs(d.pop("external_refs"))
        d["crosswalks"] = refs.get("crosswalks") or {}
        classes_out.append(d)
    return {
        "release_id": release_id,
        "assets": [dict(r) for r in assets],
        "classes": classes_out,
        "event_bindings": [dict(r) for r in event_bindings],
        "field_bindings": [dict(r) for r in field_bindings],
        "identity_links": [{**dict(r), "link_id": str(r["link_id"])} for r in identity_links],
        "gaps": [dict(r) for r in gaps],
        "canonical_fields": list(CANONICAL_FIELDS),
        "identity_fields": sorted(IDENTITY_FIELDS),
        "field_crosswalk": {
            field: "; ".join(f"{label} {name}" for label, name in sorted(labels.items()))
            for field, labels in FIELD_CROSSWALKS.items()
        },
    }


@router.get("/ontology/knowledge")
async def knowledge(user: CurrentUser = Depends(require_role("viewer"))) -> dict[str, Any]:
    """What the ontology has imported, from which source of record, and where the knowledge
    outruns the current coverage: which sources were imported and how much they back; which
    behaviours have a definition but no source bound to them; and which log sources a discovery
    run has flagged as unregistered altogether."""
    sources = await db.fetch(
        """
        SELECT ks.source_key, ks.kind, ks.locator, ks.title, ks.purpose, ks.status,
               ks.revision, ks.fetched_at, ks.last_imported_at, ks.facts, ks.notes,
               (SELECT count(*) FROM ontology.event_bindings b
                 WHERE b.status = 'published'
                   AND (b.evidence->'refs'->>'source_key' = ks.source_key
                        OR COALESCE(b.evidence->'refs'->'source_keys', '[]'::jsonb) ? ks.source_key)) AS event_bindings,
               (SELECT count(*) FROM ontology.field_bindings b
                 WHERE b.status = 'published'
                   AND (b.evidence->'refs'->>'source_key' = ks.source_key
                        OR COALESCE(b.evidence->'refs'->'source_keys', '[]'::jsonb) ? ks.source_key)) AS field_bindings,
               (SELECT count(*) FROM ontology.event_classes c
                 WHERE COALESCE(c.external_refs->'source_keys', '[]'::jsonb) ? ks.source_key) AS event_classes
          FROM ontology.knowledge_sources ks
      ORDER BY (ks.status = 'active') DESC, ks.source_key
        """
    )
    gaps = await db.fetch(
        """
        SELECT a.asset_id,
               COALESCE(g->>'concept', g->>'source_key', 'coverage_gap') AS concept,
               COALESCE(g->>'reason', g->>'summary') AS reason,
               COALESCE(
                   g->'source_keys',
                   CASE WHEN g ? 'source_key' THEN jsonb_build_array(g->>'source_key') ELSE '[]'::jsonb END
               ) AS source_keys
          FROM ontology.telemetry_assets a,
               jsonb_array_elements(COALESCE(a.profile_notes->'knowledge_gaps', '[]'::jsonb)) g
      ORDER BY a.asset_id, COALESCE(g->>'concept', g->>'source_key', 'coverage_gap')
        """
    )
    unregistered = await db.fetch(
        """
        SELECT DISTINCT g->>'concept' AS concept, g->>'reason' AS reason
          FROM ontology.discovery_runs r,
               jsonb_array_elements(COALESCE(r.budget_used->'unregistered_source_gaps', '[]'::jsonb)) g
         WHERE r.run_type = 'knowledge_import'
      ORDER BY 1
        """
    )
    unbound = await db.fetch(
        """
        SELECT c.class_key, c.category, c.risk_tier, c.description
          FROM ontology.event_classes c
         WHERE c.status = 'active'
           AND NOT EXISTS (SELECT 1 FROM ontology.event_bindings b
                            WHERE b.class_key = c.class_key AND b.status = 'published')
      ORDER BY CASE c.risk_tier WHEN 'critical' THEN 0 WHEN 'high' THEN 1
                                WHEN 'medium' THEN 2 ELSE 3 END, c.class_key
        """
    )
    last_run = await db.fetchrow(
        """
        SELECT run_id, status, started_at, finished_at, assets_touched,
               proposals_created, error
          FROM ontology.discovery_runs
         WHERE run_type = 'knowledge_import'
      ORDER BY started_at DESC LIMIT 1
        """
    )
    out_sources = []
    for r in sources:
        d = dict(r)
        d["purpose"] = " ".join((d.get("purpose") or "").split())
        d["facts"] = json.loads(d["facts"]) if isinstance(d.get("facts"), str) else (d.get("facts") or {})
        out_sources.append(d)
    return {
        "sources": out_sources,
        "asset_gaps": [dict(r) for r in gaps],
        "unregistered_source_gaps": [dict(r) for r in unregistered],
        "classes_without_bindings": [dict(r) for r in unbound],
        "last_import": dict(last_run) if last_run else None,
    }


@router.get("/ontology/applications")
async def list_applications(user: CurrentUser = Depends(require_role("viewer"))) -> list[dict[str, Any]]:
    """The application inventory: one row per application with its tier, exposure and compliance,
    plus how many of its services were observed logging live."""
    rows = await db.fetch(
        """
        SELECT a.app_id, a.name, a.parent_app_id, a.is_subsection, a.tier, a.exposure,
               a.category, a.business_unit, a.audiences, a.data_sensitivity, a.compliance,
               a.lifecycle, a.owner, a.description, a.updated_at,
               (SELECT count(*) FROM ontology.application_services s
                 WHERE s.app_id = a.app_id) AS services,
               (SELECT count(*) FROM ontology.application_services s
                 WHERE s.app_id = a.app_id AND s.source_patterns <> '{}') AS services_logging
          FROM ontology.applications a
      ORDER BY a.is_subsection, a.name
        """
    )
    return [dict(r) for r in rows]


@router.get("/ontology/applications/{app_id}")
async def application_detail(
    app_id: str, user: CurrentUser = Depends(require_role("viewer"))
) -> dict[str, Any]:
    app_row = await db.fetchrow("SELECT * FROM ontology.applications WHERE app_id = $1", app_id)
    if not app_row:
        raise HTTPException(404, f"unknown application {app_id}")
    services = await db.fetch(
        """
        SELECT service_id, name, repo, repo_url, group_name, service_type, tier,
               owner, contacts, department, artifact_type, lifecycle, compliance,
               source_patterns, live_source
          FROM ontology.application_services
         WHERE app_id = $1
      ORDER BY (source_patterns <> '{}') DESC, group_name NULLS LAST, name
        """,
        app_id,
    )
    out = dict(app_row)
    out["services"] = []
    for r in services:
        d = dict(r)
        d["live_source"] = (
            json.loads(d["live_source"])
            if isinstance(d.get("live_source"), str)
            else (d.get("live_source") or {})
        )
        d["contacts"] = (
            json.loads(d["contacts"]) if isinstance(d.get("contacts"), str) else (d.get("contacts") or {})
        )
        out["services"].append(d)
    return out


@router.get("/ontology/services/lookup")
async def service_lookup(
    source: str = Query(..., description="a log source value, e.g. a service tag or sourcetype"),
    user: CurrentUser = Depends(require_role("viewer")),
) -> dict[str, Any]:
    """Which application and team owns the service behind a log source.

    Each asset may carry a ``service_name_pattern`` (a regex with a ``(?P<service>...)`` group) in
    its ``profile_notes``, for scopes that multiplex many services behind one source value. When one
    matches, its captured group is the service stem; otherwise the raw source value is matched
    exactly against ``application_services.source_patterns``. Returns an empty match list rather
    than a guess.
    """
    raw = (source or "").strip()
    if not raw:
        raise HTTPException(422, "source is required")
    pattern_rows = await db.fetch(
        "SELECT profile_notes->>'service_name_pattern' AS pattern FROM ontology.telemetry_assets "
        "WHERE profile_notes ? 'service_name_pattern'"
    )
    stem = None
    for r in pattern_rows:
        pattern = r["pattern"]
        if not pattern:
            continue
        try:
            m = re.match(pattern, raw)
        except re.error:
            continue
        if m and "service" in (m.groupdict() or {}):
            stem = m.group("service")
            break
    stem = stem or raw
    rows = await db.fetch(
        """
        SELECT s.service_id, s.name, s.repo, s.tier, s.owner, s.contacts, s.department,
               s.lifecycle, s.compliance, s.source_patterns,
               a.app_id, a.name AS app_name, a.tier AS app_tier, a.exposure,
               a.compliance AS app_compliance
          FROM ontology.application_services s
          JOIN ontology.applications a ON a.app_id = s.app_id
         WHERE $1 = ANY(s.source_patterns) OR s.repo = $2
      ORDER BY ($1 = ANY(s.source_patterns)) DESC, s.name
         LIMIT 20
        """,
        raw,
        stem,
    )
    out = []
    for r in rows:
        d = dict(r)
        d["contacts"] = (
            json.loads(d["contacts"]) if isinstance(d.get("contacts"), str) else (d.get("contacts") or {})
        )
        out.append(d)
    return {"source": source, "service_stem": stem, "matches": out}
