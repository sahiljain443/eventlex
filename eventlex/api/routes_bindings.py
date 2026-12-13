"""Direct binding corrections (retire / edit) and cross-asset identity links — admin surface that
does not go through a proposal."""

# ruff: noqa: B008 — Depends()/require_role() in argument defaults is FastAPI's dependency-
# injection idiom, not the mutable-default-argument bug B008 exists to catch.
from __future__ import annotations

import json
import uuid
from typing import Any

from fastapi import APIRouter, Body, Depends, HTTPException, Request

from eventlex import db
from eventlex.api.audit import audit
from eventlex.api.auth import CurrentUser, require_role
from eventlex.api.schemas import (
    OntologyBindingEdit,
    OntologyBindingRetire,
    OntologyIdentityLinkCreate,
)
from eventlex.core import (
    ANALYST_SESSION_SUMMARY,
    BINDING_TABLES,
    ReleaseHandle,
    add_identity_link,
    edit_binding,
    retire_binding,
    revoke_identity_link,
)

router = APIRouter(tags=["ontology"])


def _binding_table(table: str) -> str:
    if table not in BINDING_TABLES:
        raise HTTPException(400, f"table must be one of {', '.join(BINDING_TABLES)}")
    return table


def _parse_uuid(raw: str, label: str) -> uuid.UUID:
    try:
        return uuid.UUID(raw)
    except ValueError as e:
        raise HTTPException(422, f"{label} must be a UUID") from e


@router.post("/ontology/bindings/{table}/{binding_id}/retire")
async def retire_binding_route(
    table: str,
    binding_id: str,
    request: Request,
    payload: OntologyBindingRetire = Body(default=OntologyBindingRetire()),
    user: CurrentUser = Depends(require_role("admin")),
) -> dict[str, Any]:
    table = _binding_table(table)
    bid = _parse_uuid(binding_id, "binding_id")
    before = await db.fetchrow(
        f"SELECT asset_id, status, provenance FROM ontology.{table} WHERE binding_id = $1::uuid",  # noqa: S608 — table validated against a fixed allowlist above
        bid,
    )
    if not before:
        raise HTTPException(404, "unknown binding")
    if before["status"] != "published":
        raise HTTPException(409, f"binding is {before['status']}, not published")
    pool = await db.get_pool()
    async with pool.acquire() as conn:
        async with conn.transaction():
            release = ReleaseHandle(
                conn, f"{ANALYST_SESSION_SUMMARY} ({user.email})", user.email, session=True
            )
            ok = await retire_binding(conn, release, table, bid, user.email, payload.reason)
    if not ok:
        raise HTTPException(409, "binding was not published (changed underneath you)")
    await audit(
        user,
        "ontology.binding_retire",
        "ontology_binding",
        binding_id,
        before=dict(before),
        after={"status": "deprecated", "reason": payload.reason},
        request=request,
    )
    return {"binding_id": binding_id, "status": "deprecated", "release_id": release.release_id}


@router.patch("/ontology/bindings/{table}/{binding_id}")
async def edit_binding_route(
    table: str,
    binding_id: str,
    payload: OntologyBindingEdit,
    request: Request,
    user: CurrentUser = Depends(require_role("admin")),
) -> dict[str, Any]:
    table = _binding_table(table)
    bid = _parse_uuid(binding_id, "binding_id")
    sent = payload.model_fields_set
    kwargs: dict[str, Any] = {}
    if "value_format" in sent:
        if table != "field_bindings":
            raise HTTPException(422, "value_format applies to field bindings only")
        kwargs["value_format"] = payload.value_format
    if "class_key" in sent:
        if table != "event_bindings":
            raise HTTPException(422, "class_key applies to event bindings only")
        if not payload.class_key or not await db.fetchval(
            "SELECT 1 FROM ontology.event_classes WHERE class_key = $1 AND status = 'active'",
            payload.class_key,
        ):
            raise HTTPException(422, f"unknown event class {payload.class_key!r}")
        kwargs["class_key"] = payload.class_key
    if "confidence" in sent:
        if payload.confidence is None or not (0 <= payload.confidence <= 1):
            raise HTTPException(422, "confidence must be between 0 and 1")
        kwargs["confidence"] = payload.confidence
    if not kwargs:
        raise HTTPException(422, "nothing to update")
    pool = await db.get_pool()
    async with pool.acquire() as conn:
        async with conn.transaction():
            release = ReleaseHandle(
                conn, f"{ANALYST_SESSION_SUMMARY} ({user.email})", user.email, session=True
            )
            try:
                result = await edit_binding(conn, release, table, bid, user.email, **kwargs)
            except ValueError as e:
                raise HTTPException(422, str(e)) from e
    if result is None:
        raise HTTPException(404, "unknown or unpublished binding")
    await audit(user, "ontology.binding_edit", "ontology_binding", binding_id, after=result, request=request)
    return {"binding_id": binding_id, **result, "release_id": release.release_id}


@router.get("/ontology/identity-links")
async def list_identity_links(
    asset_id: str | None = None,
    status: str | None = None,
    user: CurrentUser = Depends(require_role("viewer")),
) -> list[dict[str, Any]]:
    """Cross-asset identity joins ("field X on asset A names the same identity as field Y on asset
    B"), optionally narrowed to one asset (either side)."""
    clauses = ["status = $1"]
    args: list[Any] = [status or "published"]
    if asset_id:
        args.append(asset_id)
        clauses.append(f"(from_asset_id = ${len(args)} OR to_asset_id = ${len(args)})")
    rows = await db.fetch(
        f"""
        SELECT link_id, from_asset_id, from_canonical_field, to_asset_id, to_canonical_field,
               provenance, status, confidence, evidence, created_at, updated_at
          FROM ontology.identity_key_bindings
         WHERE {" AND ".join(clauses)}
      ORDER BY from_asset_id, from_canonical_field, to_asset_id, to_canonical_field
        """,  # noqa: S608 — clauses are fixed strings, values are bound
        *args,
    )
    out = []
    for r in rows:
        d = dict(r)
        if d.get("evidence"):
            d["evidence"] = json.loads(d["evidence"]) if isinstance(d["evidence"], str) else d["evidence"]
        out.append(d)
    return out


@router.post("/ontology/identity-links", status_code=201)
async def create_identity_link(
    payload: OntologyIdentityLinkCreate,
    request: Request,
    user: CurrentUser = Depends(require_role("admin")),
) -> dict[str, Any]:
    if not (payload.rationale or "").strip():
        raise HTTPException(422, "rationale is required — say how you verified the join")
    for aid in (payload.from_asset_id, payload.to_asset_id):
        if not await db.fetchval("SELECT 1 FROM ontology.telemetry_assets WHERE asset_id = $1", aid):
            raise HTTPException(404, f"unknown asset {aid!r}")
    pool = await db.get_pool()
    async with pool.acquire() as conn:
        async with conn.transaction():
            try:
                link_id = await add_identity_link(
                    conn,
                    from_asset_id=payload.from_asset_id,
                    from_canonical_field=payload.from_canonical_field,
                    to_asset_id=payload.to_asset_id,
                    to_canonical_field=payload.to_canonical_field,
                    by=user.email,
                    rationale=payload.rationale,
                    confidence=payload.confidence,
                )
            except ValueError as e:
                raise HTTPException(422, str(e)) from e
    if link_id is None:
        raise HTTPException(409, "a published join for that pair already exists")
    after = {"link_id": link_id, **payload.model_dump(exclude_none=True)}
    await audit(
        user, "ontology.identity_link_add", "ontology_identity_link", link_id, after=after, request=request
    )
    return {"link_id": link_id}


@router.post("/ontology/identity-links/{link_id}/revoke")
async def revoke_identity_link_route(
    link_id: str,
    request: Request,
    payload: OntologyBindingRetire = Body(default=OntologyBindingRetire()),
    user: CurrentUser = Depends(require_role("admin")),
) -> dict[str, Any]:
    lid = _parse_uuid(link_id, "link_id")
    before = await db.fetchrow(
        "SELECT from_asset_id, from_canonical_field, to_asset_id, to_canonical_field, status "
        "FROM ontology.identity_key_bindings WHERE link_id = $1",
        lid,
    )
    if not before:
        raise HTTPException(404, "unknown link")
    pool = await db.get_pool()
    async with pool.acquire() as conn:
        ok = await revoke_identity_link(conn, lid, user.email, payload.reason)
    if not ok:
        raise HTTPException(409, "link is already revoked")
    await audit(
        user,
        "ontology.identity_link_revoke",
        "ontology_identity_link",
        link_id,
        before=dict(before),
        after={"status": "revoked", "reason": payload.reason},
        request=request,
    )
    return {"link_id": link_id, "status": "revoked"}
