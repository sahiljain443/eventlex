"""Security-standard exporters for eventlex:

1. **pySigma processing pipeline** (``export_sigma_pipeline`` / ``render_sigma_pipeline_yaml``):
   turns an asset's verified ``field_bindings`` (and ``event_bindings`` metadata) into a valid
   pySigma YAML pipeline so Sigma rules compile against real, live-measured field paths.

2. **MITRE ATT&CK Navigator telemetry-readiness layer** (``export_attack_navigator_layer``):
   extracts ATT&CK technique IDs (``Txxxx`` / ``Txxxx.xxx``) from ``event_classes`` citations and
   colours each technique by verified telemetry readiness (verified / drifted / candidate /
   unbound). Preserves honest epistemology: this measures *telemetry visibility*, never rule
   effectiveness.

Both exporters work against a live Postgres ontology (default) OR offline from the packaged
catalog + cited knowledge corpus (``from_catalog=True``).
"""

from __future__ import annotations

import json
import re
from collections import defaultdict
from typing import Any

import yaml

from eventlex.core.vocab import load_catalog
from eventlex.discovery.knowledge import derive_candidates, load_corpus

_ATTACK_URL_RE = re.compile(r"attack\.mitre\.org/techniques/(T\d{4})(?:/(\d{3}))?", re.IGNORECASE)

# Map eventlex canonical fields onto common Sigma generic field names where they differ, so
# exported pySigma pipelines translate community SigmaHQ rules cleanly.
_SIGMA_FIELD_ALIASES: dict[str, tuple[str, ...]] = {
    "actor_user": ("actor_user", "User", "TargetUserName"),
    "actor_email": ("actor_email", "UserEmail"),
    "src_ip": ("src_ip", "SourceIp", "IpAddress"),
    "dst_ip": ("dst_ip", "DestinationIp"),
    "host": ("host", "Computer", "Hostname"),
    "hostname": ("hostname", "Hostname"),
    "user_agent": ("user_agent", "UserAgent"),
    "geo_country": ("geo_country", "Country"),
    "process_name": ("process_name", "Image"),
    "process_pid": ("process_pid", "ProcessId"),
    "file_path": ("file_path", "TargetFilename"),
}


def extract_attack_techniques(citations: list[str] | None) -> list[str]:
    """Parse canonical ATT&CK technique IDs (e.g. ``T1098.005``, ``T1110``) from citation URLs."""
    found: set[str] = set()
    for url in citations or []:
        for m in _ATTACK_URL_RE.finditer(str(url)):
            tid = m.group(1).upper()
            sub = m.group(2)
            found.add(f"{tid}.{sub}" if sub else tid)
    return sorted(found)


def load_catalog_snapshot() -> dict[str, Any]:
    """Build an offline snapshot from the packaged event_classes catalog + knowledge corpus."""
    classes = []
    for c in load_catalog("event_classes").get("classes") or []:
        refs = c.get("external_refs") or {}
        classes.append(
            {
                "class_key": c["class_key"],
                "category": c["category"],
                "risk_tier": c.get("risk_tier"),
                "description": c.get("description", ""),
                "analyst_terms": list(c.get("analyst_terms") or []),
                "citations": list(refs.get("citations") or []),
                "crosswalks": dict(refs.get("crosswalks") or {}),
            }
        )
    assets: list[dict[str, Any]] = []
    event_bindings: list[dict[str, Any]] = []
    field_bindings: list[dict[str, Any]] = []
    gaps: list[dict[str, Any]] = []
    for bundle in derive_candidates(load_corpus()):
        aid = bundle["asset_id"]
        src, _, scope = aid.partition(":")
        assets.append(
            {
                "asset_id": aid,
                "source": src,
                "scope": scope,
                "selector": scope,
                "identity_realm": None,
                "registry_status": "candidate",
                "last_verified_at": None,
                "analyst_notes": None,
            }
        )
        for e in bundle["event_candidates"]:
            event_bindings.append(
                {
                    "asset_id": aid,
                    "discriminator_field": e["discriminator_field"],
                    "discriminator_value": e["discriminator_value"],
                    "class_key": e["class_key"],
                    "status": "candidate",
                    "confidence": e.get("confidence"),
                    "drift_streak": 0,
                    "caveat": e.get("caveat"),
                }
            )
        for f in bundle["field_candidates"]:
            field_bindings.append(
                {
                    "asset_id": aid,
                    "class_key": f.get("class_key"),
                    "canonical_field": f["canonical_field"],
                    "source_path": f["source_path"],
                    "value_format": f.get("value_format"),
                    "coverage_ratio": None,
                    "status": "candidate",
                    "confidence": f.get("confidence"),
                    "drift_streak": 0,
                    "caveat": f.get("caveat"),
                }
            )
        for g in bundle["gaps"]:
            gaps.append(
                {
                    "asset_id": aid,
                    "concept": g.get("source_key") or "coverage_gap",
                    "reason": g.get("summary") or "",
                }
            )
    return {
        "mode": "catalog",
        "release_id": None,
        "assets": assets,
        "classes": classes,
        "event_bindings": event_bindings,
        "field_bindings": field_bindings,
        "gaps": gaps,
    }


async def load_db_snapshot() -> dict[str, Any]:
    """Load the live published ontology snapshot from Postgres."""
    from eventlex import db

    release_id = await db.fetchval("SELECT max(release_id) FROM ontology.releases")
    class_rows = await db.fetch(
        """
        SELECT class_key, category, risk_tier, description, analyst_terms, external_refs
          FROM ontology.event_classes
         WHERE status = 'active'
      ORDER BY category, class_key
        """
    )
    asset_rows = await db.fetch(
        """
        SELECT asset_id, source, scope, selector, identity_realm, registry_status,
               last_verified_at, profile_notes->>'analyst_notes' AS analyst_notes,
               profile_notes->'knowledge_gaps' AS knowledge_gaps
          FROM ontology.telemetry_assets
         WHERE registry_status != 'disabled'
      ORDER BY asset_id
        """
    )
    event_rows = await db.fetch(
        """
        SELECT asset_id, discriminator_field, discriminator_value, class_key, status,
               confidence, COALESCE(drift_streak, 0) AS drift_streak,
               evidence->>'caveat' AS caveat
          FROM ontology.event_bindings
         WHERE status = 'published'
      ORDER BY asset_id, class_key, discriminator_field, discriminator_value
        """
    )
    field_rows = await db.fetch(
        """
        SELECT asset_id, class_key, canonical_field, source_path, value_format,
               coverage_ratio, status, confidence, COALESCE(drift_streak, 0) AS drift_streak,
               evidence->>'caveat' AS caveat
          FROM ontology.field_bindings
         WHERE status = 'published'
      ORDER BY asset_id, canonical_field, COALESCE(class_key, '')
        """
    )

    classes = []
    for r in class_rows:
        refs = r["external_refs"]
        refs = json.loads(refs) if isinstance(refs, str) else (refs or {})
        classes.append(
            {
                "class_key": r["class_key"],
                "category": r["category"],
                "risk_tier": r["risk_tier"],
                "description": r["description"] or "",
                "analyst_terms": list(r["analyst_terms"] or []),
                "citations": list(refs.get("citations") or []),
                "crosswalks": dict(refs.get("crosswalks") or {}),
            }
        )

    assets = []
    gaps = []
    for r in asset_rows:
        assets.append(
            {
                "asset_id": r["asset_id"],
                "source": r["source"],
                "scope": r["scope"],
                "selector": r["selector"],
                "identity_realm": r["identity_realm"],
                "registry_status": r["registry_status"],
                "last_verified_at": r["last_verified_at"].isoformat() if r["last_verified_at"] else None,
                "analyst_notes": r["analyst_notes"],
            }
        )
        raw_gaps = r["knowledge_gaps"]
        raw_gaps = json.loads(raw_gaps) if isinstance(raw_gaps, str) else (raw_gaps or [])
        for g in raw_gaps:
            if isinstance(g, dict):
                gaps.append(
                    {
                        "asset_id": r["asset_id"],
                        "concept": g.get("concept") or g.get("source_key") or "coverage_gap",
                        "reason": g.get("reason") or g.get("summary") or "",
                    }
                )

    return {
        "mode": "database",
        "release_id": int(release_id) if release_id is not None else None,
        "assets": assets,
        "classes": classes,
        "event_bindings": [dict(r) for r in event_rows],
        "field_bindings": [dict(r) for r in field_rows],
        "gaps": gaps,
    }


async def load_snapshot(*, from_catalog: bool = False) -> dict[str, Any]:
    return load_catalog_snapshot() if from_catalog else await load_db_snapshot()


# ── pySigma processing pipeline exporter ──────────────────────────────────────


def export_sigma_pipeline(
    snapshot: dict[str, Any], asset_id: str, *, include_sigma_aliases: bool = True
) -> dict[str, Any]:
    """Build a pySigma-compatible processing pipeline dict for one telemetry asset."""
    assets_by_id = {a["asset_id"]: a for a in snapshot.get("assets") or []}
    if asset_id not in assets_by_id:
        known = ", ".join(sorted(assets_by_id)) or "(none)"
        raise ValueError(f"unknown asset {asset_id!r}; available: {known}")
    asset = assets_by_id[asset_id]
    f_bindings = [b for b in (snapshot.get("field_bindings") or []) if b["asset_id"] == asset_id]
    e_bindings = [b for b in (snapshot.get("event_bindings") or []) if b["asset_id"] == asset_id]

    asset_wide_map: dict[str, str] = {}
    scoped_maps: dict[str, dict[str, str]] = defaultdict(dict)
    for b in f_bindings:
        canon, path = b["canonical_field"], b["source_path"]
        if b.get("class_key"):
            scoped_maps[str(b["class_key"])][canon] = path
        else:
            asset_wide_map[canon] = path
            if include_sigma_aliases:
                for alias in _SIGMA_FIELD_ALIASES.get(canon, ()):
                    asset_wide_map.setdefault(alias, path)

    transformations: list[dict[str, Any]] = []
    if asset_wide_map:
        transformations.append(
            {
                "id": f"eventlex_fields_{asset['scope']}",
                "type": "field_name_mapping",
                "mapping": dict(sorted(asset_wide_map.items())),
            }
        )
    for class_key, mapping in sorted(scoped_maps.items()):
        slug = re.sub(r"[^a-z0-9_]+", "_", class_key.lower()).strip("_")
        transformations.append(
            {
                "id": f"eventlex_class_{slug}",
                "type": "field_name_mapping",
                "mapping": dict(sorted(mapping.items())),
            }
        )

    release_tag = (
        f"release #{snapshot['release_id']}" if snapshot.get("release_id") is not None else "catalog corpus"
    )
    return {
        "name": f"eventlex — {asset_id} ({release_tag})",
        "priority": 20,
        "transformations": transformations,
        "_eventlex_meta": {
            "asset_id": asset_id,
            "source": asset["source"],
            "scope": asset["scope"],
            "selector": asset.get("selector"),
            "release_id": snapshot.get("release_id"),
            "mode": snapshot.get("mode"),
            "event_bindings": [
                {
                    "class_key": b["class_key"],
                    "discriminator_field": b["discriminator_field"],
                    "discriminator_value": b["discriminator_value"],
                    **({"caveat": b["caveat"]} if b.get("caveat") else {}),
                }
                for b in e_bindings
            ],
            "value_formats": {
                b["canonical_field"]: b["value_format"] for b in f_bindings if b.get("value_format")
            },
            "caveats": {b["canonical_field"]: b["caveat"] for b in f_bindings if b.get("caveat")},
        },
    }


def render_sigma_pipeline_yaml(
    snapshot: dict[str, Any], asset_id: str, *, include_sigma_aliases: bool = True
) -> str:
    """Render a pySigma processing pipeline as clean YAML with verified-binding header notes."""
    doc = export_sigma_pipeline(snapshot, asset_id, include_sigma_aliases=include_sigma_aliases)
    meta = doc.pop("_eventlex_meta")
    header = [
        f"# Generated by eventlex for {meta['asset_id']} (mode: {meta['mode']}, release: {meta['release_id']})",
    ]
    if meta.get("selector"):
        header.append(f"# Asset selector: {meta['selector']}")
    if meta["value_formats"]:
        fmts = ", ".join(f"{k}={v}" for k, v in sorted(meta["value_formats"].items()))
        header.append(f"# Measured value formats: {fmts}")
    for field, caveat in sorted(meta["caveats"].items()):
        header.append(f"# CAVEAT ({field}): {' '.join(str(caveat).split())}")
    if meta["event_bindings"]:
        header.append("# Verified event-type discriminators:")
        for eb in meta["event_bindings"]:
            header.append(f"#   {eb['class_key']}: {eb['discriminator_field']}={eb['discriminator_value']}")
    body = yaml.safe_dump(doc, sort_keys=False, allow_unicode=True)
    return "\n".join(header) + "\n" + body


# ── MITRE ATT&CK Navigator telemetry-readiness layer ─────────────────────────


def export_attack_navigator_layer(
    snapshot: dict[str, Any],
    *,
    name: str = "eventlex — Telemetry Readiness",
) -> dict[str, Any]:
    """Build a MITRE ATT&CK Navigator v4.5 JSON layer coloured by telemetry visibility."""
    by_class_bindings: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for b in snapshot.get("event_bindings") or []:
        by_class_bindings[b["class_key"]].append(b)

    by_tech: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for c in snapshot.get("classes") or []:
        for tid in extract_attack_techniques(c.get("citations")):
            by_tech[tid].append(c)

    techniques: list[dict[str, Any]] = []
    counts = {"verified": 0, "candidate": 0, "drifted": 0, "unbound": 0}
    for tid, cls_list in sorted(by_tech.items()):
        all_bindings = [b for c in cls_list for b in by_class_bindings.get(c["class_key"], [])]
        published = [b for b in all_bindings if b.get("status") == "published"]
        drifted = [b for b in published if int(b.get("drift_streak") or 0) > 0]
        healthy = [b for b in published if int(b.get("drift_streak") or 0) == 0]
        candidates = [b for b in all_bindings if b.get("status") != "published"]

        if healthy and not drifted:
            state, score, color = "verified", 100, "#2ca02c"
        elif drifted:
            state, score, color = "drifted", 40, "#f28e2b"
        elif candidates:
            state, score, color = "candidate", 60, "#4e79a7"
        else:
            state, score, color = "unbound", 10, "#d62728"
        counts[state] += 1

        assets = sorted({b["asset_id"] for b in all_bindings})
        class_keys = sorted({c["class_key"] for c in cls_list})
        comment_parts = [
            f"Readiness: {state}",
            f"Classes: {', '.join(class_keys)}",
            f"Assets: {', '.join(assets) if assets else 'none bound'}",
            "Note: telemetry readiness only — detection effectiveness is unmeasured.",
        ]
        techniques.append(
            {
                "techniqueID": tid,
                "score": score,
                "color": color,
                "comment": " | ".join(comment_parts),
                "enabled": True,
                "metadata": [
                    {"name": "readiness", "value": state},
                    {"name": "event_classes", "value": ", ".join(class_keys)},
                    {"name": "bound_assets", "value": ", ".join(assets) if assets else "none"},
                ],
            }
        )

    release_txt = (
        f"release #{snapshot['release_id']}" if snapshot.get("release_id") is not None else "catalog corpus"
    )
    return {
        "name": name,
        "versions": {"attack": "16", "navigator": "4.9.1", "layer": "4.5"},
        "domain": "enterprise-attack",
        "description": (
            f"Generated by eventlex ({release_txt}). Colours reflect telemetry visibility only "
            f"(verified={counts['verified']}, candidate={counts['candidate']}, "
            f"drifted={counts['drifted']}, unbound={counts['unbound']}); detection effectiveness "
            "is deliberately unmeasured."
        ),
        "sorting": 3,
        "layout": {"layout": "side", "showID": True, "showName": True},
        "hideDisabled": False,
        "techniques": techniques,
        "legendItems": [
            {"label": "Verified telemetry (live-probed, no drift)", "color": "#2ca02c"},
            {"label": "Catalog candidate (cited, not yet live-verified)", "color": "#4e79a7"},
            {"label": "Drifted telemetry (re-verification flagged drift)", "color": "#f28e2b"},
            {"label": "Unbound gap (event class defined, no asset bound)", "color": "#d62728"},
        ],
    }
