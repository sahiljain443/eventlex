"""Mapping import — curated per-asset mapping YAML -> published ontology bindings.

This is the bootstrap path: the way an identity/auth (or any other) slice of the ontology starts
from verified knowledge instead of discovery guesses. It also seeds the two small trusted
vocabularies discovery and the API read out of the database (identity realms, the event-class
catalog) and syncs the scope registry, so a fresh deployment reaches a usable starting state in one
action (``run``, registered as the ``"bootstrap"`` job).

Mapping file format (one file per asset, directory named ``EVENTLEX_MAPPINGS_DIR`` — see
:mod:`eventlex.normalize.mappings` for the loader both this module and the normalizer use)::

    asset_id: splunk:idp
    dispatch_key: eventType                    # the discriminator field
    activity_map:                              # discriminator value -> class
      user.session.start: {class_key: authentication.logon_success, confidence: 0.95}
    field_mapping:                             # canonical field -> raw path (+ optional format)
      actor_user: {path: actor.alternateId}
      geo_country: {path: client.geographicalContext.country, value_format: country_name}
    dedup_key_fields: [uuid]                   # optional, passthrough for normalizers

Idempotent by construction, not by a separate check: every binding is published through
:func:`eventlex.core.lifecycle.publish_event_binding` / ``publish_field_binding``, which insert only
when no published row already covers that fact (``ON CONFLICT ... DO NOTHING``) — a re-run that
changes nothing publishes nothing, and the release row this import would have minted is deleted
again so releases only exist for real changes, matching the promise the analyst UI makes about a
release representing a change someone can look at.

Realm and prefix for an asset come from the scope registry
(:func:`eventlex.sources.scopes.load_scopes` / ``sync_registry``), not from anything hardcoded
here — a deployment's scopes files are the source of truth for which assets exist and where their
identities live.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from eventlex.core.lifecycle import ReleaseHandle, publish_event_binding, publish_field_binding
from eventlex.core.vocab import REALM_DESCRIPTIONS, load_catalog
from eventlex.db import execute, fetchval, get_pool
from eventlex.logging import get_logger
from eventlex.normalize.mappings import load_mapping_files
from eventlex.sources.scopes import sync_registry

log = get_logger(__name__)

SYSTEM_ACTOR = "system:mapping_import"


# ── realm + class seeding ─────────────────────────────────────────────────────


async def seed_realms(conn: Any) -> dict[str, int]:
    """Upsert ``ontology.identity_realms`` from :data:`eventlex.core.vocab.REALM_DESCRIPTIONS` —
    trusted configuration, never inferred."""
    changed = 0
    for realm_key, info in REALM_DESCRIPTIONS.items():
        row = await conn.fetchval(
            """
            INSERT INTO ontology.identity_realms (realm_key, description, sensitivity_notes)
            VALUES ($1, $2, $3)
            ON CONFLICT (realm_key) DO UPDATE SET
                description = EXCLUDED.description,
                sensitivity_notes = EXCLUDED.sensitivity_notes
            WHERE (ontology.identity_realms.description, ontology.identity_realms.sensitivity_notes)
                  IS DISTINCT FROM (EXCLUDED.description, EXCLUDED.sensitivity_notes)
            RETURNING 1
            """,
            realm_key,
            info.get("description", ""),
            info.get("sensitivity_notes"),
        )
        changed += int(bool(row))
    return {"realms": len(REALM_DESCRIPTIONS), "changed": changed}


async def seed_classes(conn: Any, catalog: dict[str, Any] | None = None) -> dict[str, int]:
    """Upsert ``ontology.event_classes`` from the ``event_classes`` catalog (packaged defaults,
    merged with any ``EVENTLEX_CATALOG_DIR`` override). Rows are marked ``seeded=true`` and only
    ever updated in place — never deleted — so a deployment's own classes always coexist safely
    with the shipped catalog across upgrades."""
    catalog = catalog if catalog is not None else load_catalog("event_classes")
    classes = catalog.get("classes") or []
    changed = 0
    for c in classes:
        row = await conn.fetchval(
            """
            INSERT INTO ontology.event_classes AS ec
                (class_key, category, ocsf_class_uid, ocsf_activity_id, description,
                 canonical_fields, analyst_terms, risk_tier, external_refs, seeded)
            VALUES ($1, $2, $3, $4, $5, $6::jsonb, $7::text[], $8, $9::jsonb, true)
            ON CONFLICT (class_key) DO UPDATE SET
                category = EXCLUDED.category,
                ocsf_class_uid = EXCLUDED.ocsf_class_uid,
                ocsf_activity_id = EXCLUDED.ocsf_activity_id,
                description = EXCLUDED.description,
                canonical_fields = EXCLUDED.canonical_fields,
                analyst_terms = EXCLUDED.analyst_terms,
                risk_tier = EXCLUDED.risk_tier,
                external_refs = EXCLUDED.external_refs,
                updated_at = now()
            WHERE ec.seeded
              AND (ec.category, ec.ocsf_class_uid, ec.ocsf_activity_id, ec.description,
                   ec.canonical_fields, ec.analyst_terms, ec.risk_tier, ec.external_refs)
                  IS DISTINCT FROM
                  (EXCLUDED.category, EXCLUDED.ocsf_class_uid, EXCLUDED.ocsf_activity_id,
                   EXCLUDED.description, EXCLUDED.canonical_fields, EXCLUDED.analyst_terms,
                   EXCLUDED.risk_tier, EXCLUDED.external_refs)
            RETURNING 1
            """,
            c["class_key"],
            c["category"],
            c.get("ocsf_class_uid"),
            c.get("ocsf_activity_id"),
            c["description"],
            json.dumps(c.get("canonical_fields") or {}),
            c.get("analyst_terms") or [],
            c.get("risk_tier"),
            json.dumps(c.get("external_refs") or {}),
        )
        changed += int(bool(row))
    return {"classes": len(classes), "changed": changed}


# ── mapping-file import ───────────────────────────────────────────────────────


def derive_mappings(
    mapping_docs: list[dict[str, Any]], classes: list[dict[str, Any]] | None = None
) -> dict[str, Any]:
    """Pure derivation of every event/field binding row implied by ``mapping_docs``. No I/O — the
    same structure :func:`compute_field_gaps` and the tests exercise directly, without a database."""
    classes = classes if classes is not None else (load_catalog("event_classes").get("classes") or [])
    class_keys = {c["class_key"] for c in classes}
    event_bindings: list[dict[str, Any]] = []
    field_bindings: list[dict[str, Any]] = []

    for doc in mapping_docs:
        asset_id = doc["asset_id"]
        dispatch_key = doc.get("dispatch_key")
        source_file = doc.get("_file", asset_id)

        for value, spec in sorted((doc.get("activity_map") or {}).items(), key=lambda kv: str(kv[0])):
            class_key = spec.get("class_key") if isinstance(spec, dict) else None
            if not class_key:
                raise ValueError(f"mapping {source_file} entry {value!r} has no class_key")
            if class_key not in class_keys:
                raise ValueError(f"mapping {source_file} references unknown class {class_key!r}")
            event_bindings.append(
                {
                    "asset_id": asset_id,
                    "discriminator_field": dispatch_key,
                    "discriminator_value": str(value),
                    "class_key": class_key,
                    "confidence": spec.get("confidence", 0.95),
                    "evidence": {"origin": "imported_mapping", "source_file": source_file},
                }
            )

        for canonical_field, spec in sorted((doc.get("field_mapping") or {}).items()):
            if isinstance(spec, dict):
                path = spec.get("path")
                value_format = spec.get("value_format")
                confidence = spec.get("confidence", 0.95)
            else:
                path, value_format, confidence = spec, None, 0.95
            if not path:
                raise ValueError(f"mapping {source_file} field {canonical_field!r} has no path")
            field_bindings.append(
                {
                    "asset_id": asset_id,
                    "canonical_field": canonical_field,
                    "source_path": path,
                    "value_format": value_format,
                    "confidence": confidence,
                    "evidence": {"origin": "imported_mapping", "source_file": source_file},
                }
            )

    return {"classes": classes, "event_bindings": event_bindings, "field_bindings": field_bindings}


def compute_field_gaps(boot: dict[str, Any]) -> dict[str, list[str]]:
    """Per asset: canonical fields expected by its bound classes' templates that have no field
    binding — the explicit, reportable version of "this asset silently has no geo_country"."""
    fields_by_class = {c["class_key"]: c.get("canonical_fields") or {} for c in boot["classes"]}
    bound_fields: dict[str, set[str]] = {}
    for fb in boot["field_bindings"]:
        bound_fields.setdefault(fb["asset_id"], set()).add(fb["canonical_field"])
    expected: dict[str, set[str]] = {}
    for eb in boot["event_bindings"]:
        expected.setdefault(eb["asset_id"], set()).update(fields_by_class.get(eb["class_key"], {}).keys())
    return {
        asset_id: sorted(want - bound_fields.get(asset_id, set()))
        for asset_id, want in sorted(expected.items())
        if want - bound_fields.get(asset_id, set())
    }


async def import_mappings(conn: Any, mappings_dir: Path | None = None) -> dict[str, Any]:
    """Read every mapping file in ``mappings_dir`` (``EVENTLEX_MAPPINGS_DIR`` when omitted) and
    publish the bindings they imply with provenance ``'imported_mapping'``. Idempotent: a fact
    already published (by any provenance) is skipped, so a re-run that changes nothing publishes
    nothing and mints no release."""
    docs = load_mapping_files(mappings_dir)
    boot = derive_mappings(docs)
    release = ReleaseHandle(conn, "mapping import", SYSTEM_ACTOR)

    event_published = event_skipped = field_published = field_skipped = 0
    async with conn.transaction():
        # A mapping file is itself a declaration that the asset exists: register it (never
        # downgrading an existing row) so its bindings have a parent to attach to.
        for asset_id in sorted({d["asset_id"] for d in docs}):
            source, _, scope = asset_id.partition(":")
            if source and scope:
                await conn.execute(
                    """
                    INSERT INTO ontology.telemetry_assets (asset_id, source, scope, registry_status)
                    VALUES ($1, $2, $3, 'registered')
                    ON CONFLICT (asset_id) DO NOTHING
                    """,
                    asset_id,
                    source,
                    scope,
                )
        for eb in boot["event_bindings"]:
            bid = await publish_event_binding(
                conn,
                release,
                asset_id=eb["asset_id"],
                discriminator_field=eb["discriminator_field"],
                discriminator_value=eb["discriminator_value"],
                class_key=eb["class_key"],
                confidence=eb["confidence"],
                provenance="imported_mapping",
                evidence=eb["evidence"],
                proposed_by=SYSTEM_ACTOR,
            )
            if bid:
                event_published += 1
            else:
                event_skipped += 1

        for fb in boot["field_bindings"]:
            bid = await publish_field_binding(
                conn,
                release,
                asset_id=fb["asset_id"],
                class_key=None,
                canonical_field=fb["canonical_field"],
                source_path=fb["source_path"],
                value_format=fb["value_format"],
                observed_type=None,
                coverage_ratio=None,
                confidence=fb["confidence"],
                provenance="imported_mapping",
                evidence=fb["evidence"],
                proposed_by=SYSTEM_ACTOR,
            )
            if bid:
                field_published += 1
            else:
                field_skipped += 1

        changed = event_published + field_published
        if changed == 0 and release.release_id is not None:
            await conn.execute("DELETE FROM ontology.releases WHERE release_id = $1", release.release_id)
            release.release_id = None

    return {
        "release_id": release.release_id,
        "assets": len({d["asset_id"] for d in docs}),
        "event_bindings_published": event_published,
        "event_bindings_skipped": event_skipped,
        "field_bindings_published": field_published,
        "field_bindings_skipped": field_skipped,
        "field_gaps": compute_field_gaps(boot),
    }


# ── orchestration ─────────────────────────────────────────────────────────────


async def run(event: dict[str, Any] | None = None) -> dict[str, Any]:
    """seed_realms -> seed_classes -> sync_registry -> import_mappings, recording one
    ``discovery_runs`` row (``run_type='targeted'``). Registered as the ``"bootstrap"`` job."""
    event = dict(event or {})
    run_id = await fetchval(
        "INSERT INTO ontology.discovery_runs (run_type, status, triggered_by) "
        "VALUES ('targeted', 'running', $1) RETURNING run_id",
        "on_demand" if event.get("triggered_by") == "on_demand" else "scheduled",
    )
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            realms_result = await seed_realms(conn)
            classes_result = await seed_classes(conn)
            registry_result = await sync_registry(conn)
            mappings_result = await import_mappings(conn)
    except Exception as e:  # noqa: BLE001 — the run row must record failure before it re-raises
        await execute(
            "UPDATE ontology.discovery_runs SET status = 'failed', error = $2, finished_at = now() "
            "WHERE run_id = $1",
            run_id,
            f"{type(e).__name__}: {e}",
        )
        raise

    result = {
        "run_id": str(run_id),
        "realms": realms_result,
        "classes": classes_result,
        "registry": registry_result,
        "mappings": mappings_result,
    }
    await execute(
        "UPDATE ontology.discovery_runs SET status = 'complete', assets_touched = $2, "
        "proposals_created = 0, finished_at = now() WHERE run_id = $1",
        run_id,
        registry_result.get("entries", 0),
    )
    log.info("mapping import complete", extra={"result_summary": json.dumps(result, default=str)[:4000]})
    return result
