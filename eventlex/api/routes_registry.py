"""The scope registry — feeds a consumer's source-picker UI (autocomplete over configured scopes
for one source adapter)."""

# ruff: noqa: B008 — Depends()/require_role() in argument defaults is FastAPI's dependency-
# injection idiom, not the mutable-default-argument bug B008 exists to catch.
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query

from eventlex.api.auth import CurrentUser, require_role
from eventlex.sources.base import registered
from eventlex.sources.scopes import load_scopes

router = APIRouter(tags=["registry"])


@router.get("/registry/scopes")
async def registry_scopes(
    source: str = Query(...), user: CurrentUser = Depends(require_role("viewer"))
) -> list[dict[str, Any]]:
    """The configured scope list for one currently-registered source adapter."""
    valid = registered()
    if source not in valid:
        raise HTTPException(
            400, f"source must be one of {', '.join(valid) or '(no source adapters registered)'}"
        )
    scopes = [s for s in load_scopes() if s["source"] == source]
    return [
        {
            "scope": s["scope"],
            "selector": s.get("selector"),
            "description": s.get("description"),
            "identity_realm": s.get("identity_realm"),
            "sensitivity": s.get("sensitivity"),
        }
        for s in sorted(scopes, key=lambda s: s["scope"])
    ]
