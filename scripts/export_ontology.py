#!/usr/bin/env python3
"""Build the ontology export document that render_map.py, render_graph.py and render_flow.py
consume — a single JSON snapshot of the behaviour catalog, the telemetry assets that carry it,
and the bindings that tie the two together.

Two ways to build it:

  --from-catalog   No database. Builds the export from what ships in the package itself: the
                   event-class catalog (eventlex/catalog/event_classes.yaml) plus the knowledge
                   corpus (eventlex/knowledge/bindings/*.yaml). Corpus bindings are cited facts
                   about a vendor's own documentation, not verdicts on this deployment's data, so
                   every one of them is flagged ``"status": "candidate"`` rather than published.

  (default)        Reads DATABASE_URL and queries the live, published ontology: registered
                   telemetry assets, active event classes, and published event / field / identity
                   bindings. A read-only connection (asyncpg.connect) is enough; nothing here
                   writes.

    python3 scripts/export_ontology.py --from-catalog --output /tmp/export.json
    DATABASE_URL=postgresql://... python3 scripts/export_ontology.py --output /tmp/export.json

Both paths return the exact same document shape (see the module docstring of render_map.py for
the schema), so a renderer never needs to know which mode produced its input.
"""

from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import json
import os
import sys
from decimal import Decimal
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from eventlex.core.vocab import CANONICAL_FIELDS, REALM_DESCRIPTIONS, load_catalog  # noqa: E402
from eventlex.discovery.knowledge import derive_candidates, load_corpus  # noqa: E402


def _now() -> str:
    return dt.datetime.now(dt.UTC).isoformat()


def _realms() -> dict[str, dict[str, str]]:
    return {key: {"description": info.get("description", "")} for key, info in REALM_DESCRIPTIONS.items()}


def _class_crosswalks(external_refs: dict[str, Any] | None) -> dict[str, str]:
    return {str(k): str(v) for k, v in ((external_refs or {}).get("crosswalks") or {}).items()}


def catalog_classes() -> list[dict[str, Any]]:
    """The packaged event-class catalog, in export shape. Identical whichever mode built the rest
    of the document — the catalog is the same file either way."""
    out: list[dict[str, Any]] = []
    for c in load_catalog("event_classes").get("classes") or []:
        out.append(
            {
                "class_key": c["class_key"],
                "category": c["category"],
                "risk_tier": c.get("risk_tier"),
                "description": c.get("description", ""),
                "analyst_terms": list(c.get("analyst_terms") or []),
                "canonical_fields": dict(c.get("canonical_fields") or {}),
                "crosswalks": _class_crosswalks(c.get("external_refs")),
            }
        )
    return out


# ── catalog mode (no database) ───────────────────────────────────────────────


def build_export_from_catalog() -> dict[str, Any]:
    classes = catalog_classes()
    class_keys = {c["class_key"] for c in classes}

    assets: list[dict[str, Any]] = []
    event_bindings: list[dict[str, Any]] = []
    field_bindings: list[dict[str, Any]] = []
    gaps: list[dict[str, Any]] = []

    for bundle in derive_candidates(load_corpus()):
        asset_id = bundle["asset_id"]
        source, _, scope = asset_id.partition(":")
        assets.append(
            {
                "asset_id": asset_id,
                "source": source,
                "scope": scope,
                # The corpus describes a source's documented shape, not this deployment's own
                # registry — it carries no realm assignment or registration state of its own.
                "identity_realm": None,
                "registry_status": None,
                "open_proposals": 0,
            }
        )
        for e in bundle["event_candidates"]:
            if e["class_key"] not in class_keys:  # defensive: the catalog owns class creation
                continue
            event_bindings.append(
                {
                    "asset_id": asset_id,
                    "discriminator_field": e["discriminator_field"],
                    "discriminator_value": e["discriminator_value"],
                    "class_key": e["class_key"],
                    "status": "candidate",
                    "confidence": e.get("confidence"),
                    "provenance": "imported_knowledge",
                    "caveat": e.get("caveat"),
                }
            )
        for f in bundle["field_candidates"]:
            ck = f.get("class_key")
            if ck is not None and ck not in class_keys:
                continue
            field_bindings.append(
                {
                    "asset_id": asset_id,
                    "class_key": ck,
                    "canonical_field": f["canonical_field"],
                    "source_path": f["source_path"],
                    "value_format": f.get("value_format"),
                    "coverage_ratio": None,  # never live-probed in catalog mode
                    "status": "candidate",
                    "caveat": f.get("caveat"),
                }
            )
        for g in bundle["gaps"]:
            gaps.append({"asset_id": asset_id, "summary": g["summary"]})

    return {
        "generated_at": _now(),
        "release_id": None,
        "realms": _realms(),
        "classes": classes,
        "assets": assets,
        "event_bindings": event_bindings,
        "field_bindings": field_bindings,
        "identity_links": [],  # analyst-verified only; the corpus never states one
        "canonical_fields": list(CANONICAL_FIELDS),
        "gaps": gaps,
    }


# ── database mode ────────────────────────────────────────────────────────────


def _jsonb(value: Any) -> dict[str, Any]:
    if isinstance(value, str):
        return json.loads(value) if value else {}
    return dict(value or {})


def _number(value: Any) -> float | None:
    if value is None:
        return None
    return float(value) if isinstance(value, Decimal) else value


async def build_export_from_db(dsn: str | None = None) -> dict[str, Any]:
    import asyncpg

    dsn = dsn or os.environ.get("DATABASE_URL")
    if not dsn:
        raise RuntimeError("DATABASE_URL is not set; pass --from-catalog to build without a database")

    conn = await asyncpg.connect(dsn)
    try:
        release_id = await conn.fetchval("SELECT max(release_id) FROM ontology.releases")

        # No registry_status filter here on purpose: this is a read-only snapshot of what the
        # registry holds, not a curated subset. A renderer decides for itself how to draw an
        # asset nobody has registered bindings on yet.
        asset_rows = await conn.fetch(
            """
            SELECT a.asset_id, a.source, a.scope, a.registry_status, a.identity_realm,
                   (SELECT count(*) FROM ontology.change_proposals cp
                     WHERE cp.asset_id = a.asset_id
                       AND cp.status IN ('pending_validation', 'validated', 'pending_review')
                   ) AS open_proposals
              FROM ontology.telemetry_assets a
          ORDER BY a.source, a.scope
            """
        )
        class_rows = await conn.fetch(
            """
            SELECT class_key, category, risk_tier, description, analyst_terms, canonical_fields,
                   external_refs
              FROM ontology.event_classes
             WHERE status = 'active'
          ORDER BY class_key
            """
        )
        event_rows = await conn.fetch(
            """
            SELECT asset_id, discriminator_field, discriminator_value, class_key, status,
                   confidence, provenance, evidence->>'caveat' AS caveat
              FROM ontology.event_bindings
             WHERE status = 'published'
          ORDER BY asset_id, class_key, discriminator_value
            """
        )
        field_rows = await conn.fetch(
            """
            SELECT asset_id, class_key, canonical_field, source_path, value_format,
                   coverage_ratio, status, evidence->>'caveat' AS caveat
              FROM ontology.field_bindings
             WHERE status = 'published'
          ORDER BY asset_id, canonical_field, class_key NULLS FIRST
            """
        )
        identity_rows = await conn.fetch(
            """
            SELECT from_asset_id, from_canonical_field, to_asset_id, to_canonical_field
              FROM ontology.identity_key_bindings
             WHERE status = 'published'
          ORDER BY from_asset_id, from_canonical_field
            """
        )
        # record_gaps() (eventlex/discovery/knowledge.py) stores each gap as
        # {"summary": ..., "source_key": ..., "citation": ...} under profile_notes; only the
        # asset it sits on and its summary belong in the export.
        gap_rows = await conn.fetch(
            """
            SELECT a.asset_id, g->>'summary' AS summary
              FROM ontology.telemetry_assets a,
                   jsonb_array_elements(COALESCE(a.profile_notes->'knowledge_gaps', '[]'::jsonb)) g
          ORDER BY a.asset_id, summary
            """
        )
    finally:
        await conn.close()

    classes = []
    for r in class_rows:
        classes.append(
            {
                "class_key": r["class_key"],
                "category": r["category"],
                "risk_tier": r["risk_tier"],
                "description": r["description"],
                "analyst_terms": list(r["analyst_terms"] or []),
                "canonical_fields": _jsonb(r["canonical_fields"]),
                "crosswalks": _class_crosswalks(_jsonb(r["external_refs"])),
            }
        )

    event_bindings = [
        {
            "asset_id": r["asset_id"],
            "discriminator_field": r["discriminator_field"],
            "discriminator_value": r["discriminator_value"],
            "class_key": r["class_key"],
            "status": r["status"],
            "confidence": _number(r["confidence"]),
            "provenance": r["provenance"],
            "caveat": r["caveat"],
        }
        for r in event_rows
    ]
    field_bindings = [
        {
            "asset_id": r["asset_id"],
            "class_key": r["class_key"],
            "canonical_field": r["canonical_field"],
            "source_path": r["source_path"],
            "value_format": r["value_format"],
            "coverage_ratio": _number(r["coverage_ratio"]),
            "status": r["status"],
            "caveat": r["caveat"],
        }
        for r in field_rows
    ]

    return {
        "generated_at": _now(),
        "release_id": release_id,
        "realms": _realms(),
        "classes": classes,
        "assets": [dict(r) for r in asset_rows],
        "event_bindings": event_bindings,
        "field_bindings": field_bindings,
        "identity_links": [dict(r) for r in identity_rows],
        "canonical_fields": list(CANONICAL_FIELDS),
        "gaps": [dict(r) for r in gap_rows],
    }


def build_export(from_catalog: bool = False, dsn: str | None = None) -> dict[str, Any]:
    """Synchronous entry point the renderers use for their default (no ``--input``) path."""
    if from_catalog:
        return build_export_from_catalog()
    return asyncio.run(build_export_from_db(dsn))


def _json_default(value: Any) -> Any:
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, (dt.date, dt.datetime)):
        return value.isoformat()
    raise TypeError(f"object of type {type(value).__name__} is not JSON serializable")


def main() -> None:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--from-catalog", action="store_true", help="build without a database")
    parser.add_argument("--output", type=Path, default=None, help="write JSON here (default: stdout)")
    args = parser.parse_args()

    doc = build_export(from_catalog=args.from_catalog)
    text = json.dumps(doc, indent=2, default=_json_default)
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(text + "\n")
        print(
            f"wrote {args.output}: {len(doc['assets'])} assets, {len(doc['classes'])} classes, "
            f"{len(doc['event_bindings'])} event bindings, {len(doc['field_bindings'])} field bindings, "
            f"{len(doc['gaps'])} gaps"
        )
    else:
        print(text)


if __name__ == "__main__":
    main()
