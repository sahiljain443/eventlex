"""Deterministic proposal validation — the gate between a model's proposals and the review queue.

An LLM's claim about a mapping is only as good as the real data behind it. Every proposal is
checked for:

  - grounded: the discriminator value / field path literally occurred in the profiled samples (a
    value the model invented but never actually saw dies here);
  - live: a fresh probe against the source adapter returns more than zero events for the shape,
    right now (bounded, best-effort — the adapter's ``None`` means inconclusive, and inconclusive
    NEVER counts as passing; the probe's raw count and an explanatory note are kept alongside the
    boolean so an inconclusive probe stays visibly distinct from a confirmed zero);
  - conflict: no differing published binding already exists for the same fact;
  - dedupe: an identical published binding, or an open proposal for the same key, already exists —
    the proposal is redundant, not wrong.

Validation only annotates; a separate publisher decides what happens with the annotation. Nothing
here writes to the database except the reads the conflict/dedupe checks need.
"""

from __future__ import annotations

import asyncio
from typing import Any

from eventlex import plain
from eventlex.db import fetchrow
from eventlex.logging import get_logger
from eventlex.sources import Asset, adapter_for

log = get_logger(__name__)

MAX_LIVE_PROBES_PER_ASSET = 10
PROBE_HOURS = 24


async def _event_conflict(asset_id: str, disc_field: str, value: str, class_key: str) -> dict[str, Any]:
    row = await fetchrow(
        "SELECT class_key FROM ontology.event_bindings WHERE asset_id = $1 "
        "AND discriminator_field = $2 AND discriminator_value = $3 AND status = 'published'",
        asset_id,
        disc_field,
        value,
    )
    if row is None:
        return {"already_published": False, "conflicts": False}
    return {
        "already_published": row["class_key"] == class_key,
        "conflicts": row["class_key"] != class_key,
        "published_class": row["class_key"],
    }


async def _field_conflict(asset_id: str, canonical_field: str, source_path: str) -> dict[str, Any]:
    row = await fetchrow(
        "SELECT source_path FROM ontology.field_bindings WHERE asset_id = $1 "
        "AND class_key IS NULL AND canonical_field = $2 AND status = 'published'",
        asset_id,
        canonical_field,
    )
    if row is None:
        return {"already_published": False, "conflicts": False}
    return {
        "already_published": row["source_path"] == source_path,
        "conflicts": row["source_path"] != source_path,
        "published_path": row["source_path"],
    }


async def _open_proposal(asset_id: str, ptype: str, key: str, value: str) -> bool:
    # `key` is always one of a small set of literals this module passes in (never external
    # input), so interpolating the JSON key name here is safe despite the string-built query.
    row = await fetchrow(
        f"""
        SELECT 1 FROM ontology.change_proposals
        WHERE asset_id = $1 AND proposal_type = $2
          AND payload->>'{key}' = $3
          AND status IN ('pending_validation', 'validated', 'pending_review')
        LIMIT 1
        """,  # noqa: S608
        asset_id,
        ptype,
        value,
    )
    return bool(row)


async def validate_proposals(
    *,
    asset: Asset,
    families: list[dict[str, Any]],
    overall_stats: dict[str, dict[str, Any]],
    event_proposals: list[dict[str, Any]],
    field_proposals: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Return publisher-ready proposal dicts with validation + dedupe blocks.

    ``families`` come from the profiler: ``[{family, discriminator_field, shapes}]``. An event
    proposal is grounded only when its (discriminator_field, value) pair was literally observed in
    one family's shapes; the live probe is then scoped to that same family when the adapter
    supports one.
    """
    asset_id = asset.asset_id
    adapter = adapter_for(asset)
    out: list[dict[str, Any]] = []
    probes_left = MAX_LIVE_PROBES_PER_ASSET

    shape_index: dict[tuple[str, str], dict[str, Any]] = {}
    for fam in families:
        for s in fam.get("shapes", []):
            shape_index[(fam["discriminator_field"], s["value"])] = {"family": fam.get("family"), **s}
    default_field = families[0]["discriminator_field"] if len(families) == 1 else None

    for p in event_proposals:
        value = str(p.get("discriminator_value", ""))
        discriminator = p.get("discriminator_field") or default_field
        checks: dict[str, Any] = {}
        shape = shape_index.get((discriminator, value)) if discriminator else None
        checks["grounded"] = bool(discriminator) and shape is not None
        payload = {
            "discriminator_field": discriminator,
            "discriminator_value": value,
            "class_key": p.get("class_key"),
            "confidence": p.get("confidence"),
            "analyst_terms": p.get("analyst_terms") or [],
            **({"plain": p["plain"]} if plain.is_plain(p.get("plain")) else {}),
        }
        dedupe = {"already_published": False, "open_proposal": False}
        conflicts = False
        if discriminator and checks["grounded"]:
            conflict = await _event_conflict(asset_id, discriminator, value, str(p.get("class_key")))
            dedupe["already_published"] = conflict["already_published"]
            conflicts = conflict["conflicts"]
            checks["conflict"] = conflict
            dedupe["open_proposal"] = await _open_proposal(
                asset_id, "new_event_binding", "discriminator_value", value
            )
            shape_expr = adapter.shape_expr(discriminator, value)
            if shape_expr and probes_left > 0 and not dedupe["already_published"]:
                probes_left -= 1
                family_expr = adapter.family_expr(shape.get("family")) if shape else None
                count = await asyncio.to_thread(
                    adapter.count, asset, adapter.and_expr(family_expr, shape_expr), PROBE_HOURS
                )
                checks["live_count_24h"] = count
                # None is inconclusive, never absence: an unknown probe can neither publish nor
                # condemn a proposal.
                checks["live"] = None if count is None else count > 0
                if count is None:
                    checks["note"] = "live probe inconclusive (source timeout)"
            else:
                checks["live"] = None
                if not dedupe["already_published"]:
                    checks["note"] = (
                        "live probe not run (per-asset probe budget exhausted)"
                        if probes_left <= 0
                        else "live probe not run (value not expressible for this source)"
                    )
        passed = bool(
            checks.get("grounded") and discriminator and checks.get("live") is True and not conflicts
        )
        out.append(
            {
                "proposal_type": "new_event_binding",
                "payload": payload,
                "rationale": p.get("rationale") or "",
                "validation": {"passed": passed, "conflicts": conflicts, "checks": checks},
                "dedupe": dedupe,
            }
        )

    for p in field_proposals:
        path = str(p.get("source_path", ""))
        canonical = str(p.get("canonical_field", ""))
        st = overall_stats.get(path)
        checks = {
            "grounded": st is not None,
            "coverage": (st or {}).get("coverage"),
            "observed_type": (st or {}).get("type"),
        }
        payload = {
            "canonical_field": canonical,
            "source_path": path,
            "value_format": p.get("value_format"),
            "observed_type": (st or {}).get("type") or p.get("observed_type"),
            "coverage_ratio": (st or {}).get("coverage"),
            "confidence": p.get("confidence"),
            **({"plain": p["plain"]} if plain.is_plain(p.get("plain")) else {}),
        }
        dedupe = {"already_published": False, "open_proposal": False}
        conflicts = False
        if st is not None:
            conflict = await _field_conflict(asset_id, canonical, path)
            dedupe["already_published"] = conflict["already_published"]
            conflicts = conflict["conflicts"]
            checks["conflict"] = conflict
            dedupe["open_proposal"] = await _open_proposal(
                asset_id, "new_field_binding", "canonical_field", canonical
            )
        passed = bool(checks["grounded"] and not conflicts)
        out.append(
            {
                "proposal_type": "new_field_binding",
                "payload": payload,
                "rationale": p.get("rationale") or "",
                "validation": {"passed": passed, "conflicts": conflicts, "checks": checks},
                "dedupe": dedupe,
            }
        )

    return out


def class_suggestions_to_proposals(suggestions: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """New-class suggestions are never validated against data (they're concepts, not paths) and
    never auto-publish — straight to the analyst-gated queue."""
    out = []
    for s in suggestions:
        out.append(
            {
                "proposal_type": "new_event_class",
                "payload": {
                    "class_key": str(s.get("suggested_key", "")).strip(),
                    "category": s.get("category") or "uncategorized",
                    "description": s.get("description") or "",
                    "matching_discriminator_values": s.get("matching_discriminator_values") or [],
                    "confidence": None,
                    **(
                        {"plain": plain.normalize_plain(s["plain"], "new_event_class")}
                        if plain.is_plain(s.get("plain"))
                        else {}
                    ),
                },
                "rationale": s.get("rationale") or "",
                "validation": {
                    "passed": False,
                    "conflicts": False,
                    "checks": {"note": "new concepts are always analyst-gated"},
                },
                "dedupe": {"already_published": False, "open_proposal": False},
            }
        )
    return out
