"""Published ontology field bindings for the normalizer.

A published ``field_bindings`` row is the platform's most trustworthy statement of where a
canonical field lives on an asset: it was measured against live events and is re-verified on a
schedule. This module is how a normalizer reads them, so an approved mapping actually changes what
gets staged instead of only living in the review UI: per asset, it loads the asset's published,
asset-wide bindings (a 5-minute in-process cache) and hands them to
:mod:`eventlex.normalize.derive`, where they outrank the mapping file.

Fail-open: any database trouble yields ``{}`` (mapping-file-only staging — the same behaviour as
before this module existed) and is cached briefly so a broken ontology schema cannot add a query
per event. Gated by ``EVENTLEX_NORMALIZER_BINDINGS_ENABLED``.
"""

from __future__ import annotations

import os
import time
from typing import Any

from eventlex.logging import get_logger

log = get_logger(__name__)

CACHE_TTL_S = 300
ERROR_TTL_S = 60
_CACHE: dict[str, tuple[float, dict[str, dict[str, Any]]]] = {}


def enabled() -> bool:
    return os.environ.get("EVENTLEX_NORMALIZER_BINDINGS_ENABLED", "").lower() in ("1", "true", "yes")


def asset_id(source: str, scope: str) -> str:
    return f"{source}:{scope}"


def clear_cache() -> None:
    _CACHE.clear()


async def load_published(asset: str, *, now: float | None = None) -> dict[str, dict[str, Any]]:
    """``{canonical_field: {"source_path", "value_format", "binding_id"}}`` for the asset's
    published, asset-wide bindings (``class_key IS NULL`` — a class-scoped binding applies to one
    event class, not a column rule)."""
    t = now if now is not None else time.monotonic()
    hit = _CACHE.get(asset)
    if hit and hit[0] > t:
        return hit[1]
    try:
        from eventlex.db import fetch  # lazy: keeps this module importable without a pool

        rows = await fetch(
            """
            SELECT binding_id, canonical_field, source_path, value_format
              FROM ontology.field_bindings
             WHERE asset_id = $1 AND status = 'published' AND class_key IS NULL
            """,
            asset,
        )
    except Exception as e:  # noqa: BLE001 — fail-open to mapping-file-only staging
        log.warning(
            "published field bindings unavailable — staging with mapping files only",
            extra={"asset_id": asset, "error": f"{type(e).__name__}: {e}"},
        )
        _CACHE[asset] = (t + ERROR_TTL_S, {})
        return {}
    out: dict[str, dict[str, Any]] = {}
    for r in rows:
        field = r["canonical_field"]
        path = r["source_path"]
        if field and path and field not in out:
            out[field] = {
                "source_path": str(path),
                "value_format": r["value_format"],
                "binding_id": str(r["binding_id"]),
            }
    _CACHE[asset] = (t + CACHE_TTL_S, out)
    return out


async def bindings_for(source: str, scope: str) -> dict[str, dict[str, Any]]:
    """The normalizer's entry point: ``{}`` when the flag is off."""
    if not enabled():
        return {}
    return await load_published(asset_id(source, scope))
