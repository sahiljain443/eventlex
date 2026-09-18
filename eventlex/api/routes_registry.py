"""The scope registry — the configured scopes per registered source adapter (feeds source pickers)."""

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
    source: str | None = Query(None, description="restrict to one registered source; omit for all"),
    user: CurrentUser = Depends(require_role("viewer")),
) -> list[dict[str, Any]]:
    """The configured scope list for the registered source adapters (or one of them)."""
    valid = registered()
    if source is not None and source not in valid:
        raise HTTPException(
            400, f"source must be one of {', '.join(valid) or '(no source adapters registered)'}"
        )
    wanted = {source} if source else set(valid)
    scopes = [s for s in load_scopes() if s["source"] in wanted]
    return [
        {
            "source": s["source"],
            "scope": s["scope"],
            "asset_id": s["asset_id"],
            "selector": s.get("selector"),
            "description": s.get("description"),
            "identity_realm": s.get("identity_realm"),
            "sensitivity": s.get("sensitivity"),
        }
        for s in sorted(scopes, key=lambda s: (s["source"], s["scope"]))
    ]
