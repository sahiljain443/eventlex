"""Telemetry assets: the registry browse surface, vocab, and the admin asset/binding-creation
surface (direct corrections that do not need a proposal)."""

# ruff: noqa: B008 — Depends()/require_role() in argument defaults is FastAPI's dependency-
# injection idiom, not the mutable-default-argument bug B008 exists to catch.
from __future__ import annotations

import json
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request

from eventlex import db
from eventlex.api.audit import audit
from eventlex.api.auth import CurrentUser, require_role
from eventlex.api.schemas import OntologyAssetUpdate, OntologyBindingCreate
from eventlex.core import (
    ANALYST_SESSION_SUMMARY,
    ASSET_REALMS,
    ASSET_SENSITIVITIES,
    ASSET_STATUSES_SETTABLE,
    CANONICAL_FIELDS,
    REALM_DESCRIPTIONS,
    RISK_TIERS,
    VALUE_FORMATS,
    ReleaseHandle,
    add_manual_binding,
    normalize_realm,
)

router = APIRouter(tags=["ontology"])


@router.get("/ontology/assets")
async def list_assets(
    source: str | None = Query(None),
    registry_status: str | None = Query(None),
    identity_realm: str | None = Query(None),
    user: CurrentUser = Depends(require_role("viewer")),
) -> list[dict[str, Any]]:
    rows = await db.fetch(
        """
        SELECT a.asset_id, a.source, a.scope, a.registry_status, a.identity_realm,
               a.sensitivity, a.selector, a.observed_volume_per_hour,
               a.observed_freshness_minutes, a.last_verified_at,
               a.published_in_release, a.created_at, a.updated_at,
               a.profile_priority, a.reverify_suspect_until,
               (a.profile_notes ? 'no_discriminator') AS no_discriminator,
               (a.profile_notes ? 'feed_low_volume') AS feed_low_volume,
               (SELECT count(*) FROM ontology.event_bindings eb
                 WHERE eb.asset_id = a.asset_id AND eb.status = 'published') AS event_bindings,
               (SELECT count(*) FROM ontology.field_bindings fb
                 WHERE fb.asset_id = a.asset_id AND fb.status = 'published') AS field_bindings,
               (SELECT count(*) FROM ontology.change_proposals cp
                 WHERE cp.asset_id = a.asset_id
                   AND cp.status IN ('pending_validation', 'validated', 'pending_review')) AS open_proposals
          FROM ontology.telemetry_assets a
         WHERE ($1::text IS NULL OR a.source = $1)
           AND ($2::text IS NULL OR a.registry_status = $2)
           AND ($3::text IS NULL OR a.identity_realm = $3)
      ORDER BY a.source, a.scope
        """,
        source,
        registry_status,
        identity_realm,
    )
    return [dict(r) for r in rows]


@router.get("/ontology/assets/{asset_id}")
async def asset_detail(asset_id: str, user: CurrentUser = Depends(require_role("viewer"))) -> dict[str, Any]:
    row = await db.fetchrow("SELECT * FROM ontology.telemetry_assets WHERE asset_id = $1", asset_id)
    if not row:
        raise HTTPException(404, "unknown asset")
    d = dict(row)
    notes = d.get("profile_notes")
    if isinstance(notes, str):
        d["profile_notes"] = json.loads(notes)
    return d


def _load_evidence(rows: list[Any]) -> list[dict[str, Any]]:
    out = []
    for r in rows:
        d = dict(r)
        if d.get("evidence"):
            d["evidence"] = json.loads(d["evidence"]) if isinstance(d["evidence"], str) else d["evidence"]
        out.append(d)
    return out


@router.get("/ontology/assets/{asset_id}/bindings")
async def asset_bindings(
    asset_id: str,
    status: str | None = Query(None, description="lifecycle filter; default published"),
    user: CurrentUser = Depends(require_role("viewer")),
) -> dict[str, Any]:
    """Event + field bindings for one asset, event bindings joined to their class for the browse
    UI. Defaults to published-only; pass status= to inspect earlier lifecycle states."""
    lifecycle = status or "published"
    event_rows = await db.fetch(
        """
        SELECT b.binding_id, b.discriminator_field, b.discriminator_value,
               b.class_key, c.category, c.description AS class_description,
               b.status, b.confidence, b.outcome_score, b.provenance,
               b.evidence, b.last_verified_at, b.published_in_release,
               b.drift_streak, b.created_at, b.updated_at
          FROM ontology.event_bindings b
          JOIN ontology.event_classes c ON c.class_key = b.class_key
         WHERE b.asset_id = $1 AND b.status = $2
      ORDER BY c.category, b.class_key, b.discriminator_value
        """,
        asset_id,
        lifecycle,
    )
    field_rows = await db.fetch(
        """
        SELECT binding_id, class_key, canonical_field, source_path, value_format,
               observed_type, coverage_ratio, baseline_coverage, drift_streak,
               status, confidence, outcome_score,
               provenance, evidence, last_verified_at, published_in_release,
               created_at, updated_at
          FROM ontology.field_bindings
         WHERE asset_id = $1 AND status = $2
      ORDER BY canonical_field
        """,
        asset_id,
        lifecycle,
    )
    # Cross-asset identity joins touching this asset, either direction. Only published ones are
    # knowledge; the lifecycle filter does not apply.
    link_rows = await db.fetch(
        """
        SELECT link_id, from_asset_id, from_canonical_field, to_asset_id, to_canonical_field,
               provenance, status, confidence, evidence, created_at, updated_at
          FROM ontology.identity_key_bindings
         WHERE status = 'published' AND (from_asset_id = $1 OR to_asset_id = $1)
      ORDER BY from_asset_id, from_canonical_field, to_asset_id, to_canonical_field
        """,
        asset_id,
    )
    return {
        "event_bindings": _load_evidence(event_rows),
        "field_bindings": _load_evidence(field_rows),
        "identity_links": _load_evidence(link_rows),
    }


@router.post("/ontology/assets/{asset_id}/profile", status_code=202)
async def request_profile(
    asset_id: str,
    request: Request,
    user: CurrentUser = Depends(require_role("admin")),
) -> dict[str, Any]:
    """Ask the nightly profiling job to prioritize this asset next run — stamps
    profile_requested_at; it does not itself run a profile (see POST /ontology/discovery/run for
    an on-demand profile_asset job)."""
    row = await db.fetchrow(
        "UPDATE ontology.telemetry_assets SET profile_requested_at = now() "
        "WHERE asset_id = $1 RETURNING asset_id, profile_requested_at",
        asset_id,
    )
    if not row:
        raise HTTPException(404, "unknown asset")
    await audit(user, "ontology.asset_profile_request", "ontology_asset", asset_id, request=request)
    return dict(row)


@router.get("/ontology/vocab")
async def vocab(user: CurrentUser = Depends(require_role("viewer"))) -> dict[str, Any]:
    """Fixed vocabularies the admin UI renders as selects — served from the Python constants so the
    UI cannot drift from the CHECK constraints."""
    classes = await db.fetch(
        "SELECT class_key, external_refs FROM ontology.event_classes WHERE status = 'active' ORDER BY class_key"
    )
    crosswalk_labels: set[str] = set()
    for c in classes:
        refs = c["external_refs"]
        refs = json.loads(refs) if isinstance(refs, str) else (refs or {})
        crosswalk_labels.update((refs.get("crosswalks") or {}).keys())
    return {
        "value_formats": list(VALUE_FORMATS),
        "canonical_fields": list(CANONICAL_FIELDS),
        "sensitivities": list(ASSET_SENSITIVITIES),
        "realms": REALM_DESCRIPTIONS,
        "settable_statuses": list(ASSET_STATUSES_SETTABLE),
        "class_keys": [r["class_key"] for r in classes],
        "risk_tiers": list(RISK_TIERS),
        "crosswalk_labels": sorted(crosswalk_labels),
    }


@router.patch("/ontology/assets/{asset_id}")
async def update_asset(
    asset_id: str,
    payload: OntologyAssetUpdate,
    request: Request,
    user: CurrentUser = Depends(require_role("admin")),
) -> dict[str, Any]:
    before = await db.fetchrow(
        "SELECT sensitivity, identity_realm, registry_status, profile_priority "
        "FROM ontology.telemetry_assets WHERE asset_id = $1",
        asset_id,
    )
    if not before:
        raise HTTPException(404, "unknown asset")
    sent = payload.model_fields_set
    sets: list[str] = []
    args: list[Any] = [asset_id]
    if "sensitivity" in sent:
        if payload.sensitivity not in ASSET_SENSITIVITIES:
            raise HTTPException(422, f"sensitivity must be one of {', '.join(ASSET_SENSITIVITIES)}")
        args.append(payload.sensitivity)
        sets.append(f"sensitivity = ${len(args)}")
    if "identity_realm" in sent:
        realm = None
        if payload.identity_realm is not None:
            realm = normalize_realm(payload.identity_realm)
            if realm is None:
                raise HTTPException(422, f"identity_realm must be one of {', '.join(ASSET_REALMS)} or null")
        args.append(realm)
        sets.append(f"identity_realm = ${len(args)}")
    if "registry_status" in sent:
        if payload.registry_status not in ASSET_STATUSES_SETTABLE:
            raise HTTPException(422, f"registry_status must be one of {', '.join(ASSET_STATUSES_SETTABLE)}")
        if before["registry_status"] == "curated" and payload.registry_status == "registered":
            raise HTTPException(409, "a curated asset cannot be demoted to registered")
        args.append(payload.registry_status)
        sets.append(f"registry_status = ${len(args)}")
    if "profile_priority" in sent:
        if payload.profile_priority is not None and not (1 <= payload.profile_priority <= 99):
            raise HTTPException(422, "profile_priority must be 1..99 or null")
        args.append(payload.profile_priority)
        sets.append(f"profile_priority = ${len(args)}")
    notes_expr = "profile_notes"
    notes_patch: dict[str, Any] = {"admin_update_by": user.email}
    if "notes" in sent:
        text = (payload.notes or "").strip()
        if len(text) > 2000:
            raise HTTPException(422, "notes must be 2000 characters or fewer")
        if text:
            notes_patch.update({"analyst_notes": text, "analyst_notes_by": user.email})
            notes_expr = "profile_notes || jsonb_build_object('analyst_notes_at', now())"
        else:
            notes_expr = "(profile_notes - 'analyst_notes' - 'analyst_notes_by' - 'analyst_notes_at')"
    if not sets and "notes" not in sent:
        raise HTTPException(422, "nothing to update")
    args.append(json.dumps(notes_patch))
    sets.append(f"profile_notes = {notes_expr} || ${len(args)}::jsonb")
    row = await db.fetchrow(
        f"UPDATE ontology.telemetry_assets SET {', '.join(sets)}, updated_at = now() "  # noqa: S608 — sets is a fixed allowlist of column exprs built above
        f"WHERE asset_id = $1 RETURNING sensitivity, identity_realm, registry_status, profile_priority, "
        f"profile_notes->>'analyst_notes' AS analyst_notes",
        *args,
    )
    await audit(
        user,
        "ontology.asset_update",
        "ontology_asset",
        asset_id,
        before=dict(before),
        after=dict(row),
        request=request,
    )
    return {"asset_id": asset_id, **dict(row)}


@router.post("/ontology/assets/{asset_id}/bindings", status_code=201)
async def create_binding(
    asset_id: str,
    payload: OntologyBindingCreate,
    request: Request,
    user: CurrentUser = Depends(require_role("admin")),
) -> dict[str, Any]:
    if not await db.fetchval("SELECT 1 FROM ontology.telemetry_assets WHERE asset_id = $1", asset_id):
        raise HTTPException(404, "unknown asset")
    if not (payload.rationale or "").strip():
        raise HTTPException(422, "rationale is required — say how you verified the mapping")
    if payload.class_key and not await db.fetchval(
        "SELECT 1 FROM ontology.event_classes WHERE class_key = $1 AND status = 'active'",
        payload.class_key,
    ):
        raise HTTPException(422, f"unknown event class {payload.class_key!r}")
    pool = await db.get_pool()
    binding_id = None
    release = None
    async with pool.acquire() as conn:
        async with conn.transaction():
            release = ReleaseHandle(
                conn, f"{ANALYST_SESSION_SUMMARY} ({user.email})", user.email, session=True
            )
            try:
                binding_id = await add_manual_binding(
                    conn,
                    release,
                    asset_id=asset_id,
                    kind=payload.kind,
                    by=user.email,
                    rationale=payload.rationale.strip(),
                    discriminator_field=payload.discriminator_field,
                    discriminator_value=payload.discriminator_value,
                    class_key=payload.class_key,
                    canonical_field=payload.canonical_field,
                    source_path=payload.source_path,
                    value_format=payload.value_format,
                    caveat=payload.caveat,
                )
            except ValueError as e:
                raise HTTPException(422, str(e)) from e
    if binding_id is None:
        raise HTTPException(409, "a published mapping for that fact already exists")
    after = {"binding_id": binding_id, **payload.model_dump(exclude_none=True)}
    await audit(user, "ontology.binding_add", "ontology_binding", binding_id, after=after, request=request)
    return {"binding_id": binding_id, "release_id": release.release_id}
