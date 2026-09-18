"""Scope registry — the hand-curated list of assets a deployment wants profiled.

A scopes file (one per source adapter) lives in the directory named by ``EVENTLEX_SCOPES_DIR``::

    version: 1
    source: splunk
    scopes:
      idp:
        description: "Workforce identity provider system log"
        selector: "index=idp"
        family_key: sourcetype           # optional; adapter default when omitted
        identity_realm: internal         # optional; from the realms catalog
        sensitivity: medium              # low | medium | high | restricted (default high)
        profile_priority: 1              # lower = sooner in the nightly profile plan
        tags: [identity]
        service_name_pattern: null       # regex with a (?P<service>...) group for multiplexed scopes

``sync_registry`` upserts these as ``registry_status='registered'`` assets. Census-discovered
assets are never overwritten by it, and nothing in a scopes file is inferred — it is configuration.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import yaml

from eventlex.core.vocab import ASSET_SENSITIVITIES, normalize_realm
from eventlex.logging import get_logger
from eventlex.sources.safety import safe_name

log = get_logger(__name__)


def scopes_dir() -> Path | None:
    raw = os.environ.get("EVENTLEX_SCOPES_DIR")
    if not raw:
        return None
    p = Path(raw).expanduser()
    return p if p.is_dir() else None


def load_scopes(directory: Path | None = None) -> list[dict[str, Any]]:
    """Return one normalized entry per scope across every ``*.yaml`` in the directory."""
    directory = directory or scopes_dir()
    if directory is None:
        return []
    out: list[dict[str, Any]] = []
    for path in sorted(directory.glob("*.yaml")) + sorted(directory.glob("*.yml")):
        with path.open("r", encoding="utf-8") as fh:
            doc = yaml.safe_load(fh) or {}
        source = str(doc.get("source") or "").strip()
        if not source:
            log.warning("scopes file has no source; skipped", extra={"file": path.name})
            continue
        for scope, cfg in (doc.get("scopes") or {}).items():
            cfg = cfg or {}
            if not safe_name(scope):
                log.warning("scope name rejected", extra={"file": path.name, "scope": str(scope)})
                continue
            sensitivity = str(cfg.get("sensitivity") or "high").lower()
            if sensitivity not in ASSET_SENSITIVITIES:
                sensitivity = "high"
            realm = normalize_realm(cfg.get("identity_realm"))
            out.append(
                {
                    "asset_id": f"{source}:{scope}",
                    "source": source,
                    "scope": str(scope),
                    "description": cfg.get("description"),
                    "selector": cfg.get("selector"),
                    "family_key": cfg.get("family_key"),
                    "identity_realm": realm,
                    "sensitivity": sensitivity,
                    "profile_priority": cfg.get("profile_priority"),
                    "tags": [str(t) for t in (cfg.get("tags") or [])],
                    "service_name_pattern": cfg.get("service_name_pattern"),
                }
            )
    return out


async def sync_registry(conn: Any, entries: list[dict[str, Any]] | None = None) -> dict[str, int]:
    """Upsert scope entries as registered assets. Existing rows keep their registry_status when it
    is already curated/disabled; discovered/catalogued rows are promoted to registered."""
    entries = load_scopes() if entries is None else entries
    inserted = updated = 0
    for e in entries:
        row = await conn.fetchrow(
            """
            INSERT INTO ontology.telemetry_assets
                (asset_id, source, scope, registry_status, selector, family_key, identity_realm,
                 sensitivity, profile_priority, tags, profile_notes)
            VALUES ($1, $2, $3, 'registered', $4, $5, $6, $7, $8, $9::text[],
                    jsonb_build_object('description', $10::text, 'service_name_pattern', $11::text))
            ON CONFLICT (asset_id) DO UPDATE SET
                registry_status = CASE WHEN ontology.telemetry_assets.registry_status IN ('curated', 'disabled')
                                       THEN ontology.telemetry_assets.registry_status ELSE 'registered' END,
                selector = COALESCE(EXCLUDED.selector, ontology.telemetry_assets.selector),
                family_key = COALESCE(EXCLUDED.family_key, ontology.telemetry_assets.family_key),
                identity_realm = COALESCE(EXCLUDED.identity_realm, ontology.telemetry_assets.identity_realm),
                sensitivity = EXCLUDED.sensitivity,
                profile_priority = COALESCE(EXCLUDED.profile_priority, ontology.telemetry_assets.profile_priority),
                tags = EXCLUDED.tags,
                profile_notes = ontology.telemetry_assets.profile_notes || EXCLUDED.profile_notes,
                updated_at = now()
            RETURNING (xmax = 0) AS inserted
            """,
            e["asset_id"],
            e["source"],
            e["scope"],
            e.get("selector"),
            e.get("family_key"),
            e.get("identity_realm"),
            e.get("sensitivity", "high"),
            e.get("profile_priority"),
            e.get("tags") or [],
            e.get("description"),
            e.get("service_name_pattern"),
        )
        if row and row["inserted"]:
            inserted += 1
        else:
            updated += 1
    return {"inserted": inserted, "updated": updated, "entries": len(entries)}
