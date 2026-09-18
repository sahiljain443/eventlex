"""What a consuming application reads from the ontology.

A *consumer* is anything that writes queries over the telemetry the ontology describes — a
detection-rule generator, an investigation assistant, a normalizer, a chat tool. The resolver gives
it four things, every one of them fail-open (any failure degrades to "no ontology", never to an
error in the consumer):

- :func:`ontology_context` + :func:`disambiguation_block` — the verified knowledge for a set of
  assets, and that knowledge rendered as prompt text, so a model filters on measured
  discriminator values and real raw paths instead of memory of similar sources.
- :func:`advisory_field_check` — post-generation soft warnings: an event-type value the ontology
  has never seen live, or a literal whose shape cannot match the asset's measured value format.
  Never raises; coverage is partial by design, so a miss is a review note, not a rejection.
- :func:`select_leg_source` / :func:`select_leg_source_by_needs` / :func:`concept_advisories` —
  when the consumer left the source unspecified, choose among the sources that carry the same
  scope by what the query needs and by verified coverage, and explain the pick.
- :func:`bindings_used` + :func:`pin_consumer` + :func:`drift_for_consumer` — snapshot the
  bindings an artifact leaned on, pin it to a release, and learn when re-verification finds that
  knowledge has drifted.

The consumer's artifact is a plain dict. The keys the resolver understands (all optional):
``scope_predicates`` = ``{source: {scope: query_fragment}}``; ``candidate_sql`` = a SQL string over
canonical columns; ``required_raw_paths`` = ``{scope: [raw paths]}``.
"""

from __future__ import annotations

import json
import os
import re
from datetime import UTC, datetime
from typing import Any

from eventlex import db as _db
from eventlex.core import CANONICAL_FIELDS
from eventlex.logging import get_logger
from eventlex.resolver.fragments import compared_values, sql_compared_literals

log = get_logger(__name__)

# Prompt-size bounds: identity assets carry dozens of bindings; the block must inform, not flood.
MAX_CLASSES_PER_ASSET = 15
MAX_VALUES_PER_CLASS = 12
MAX_FIELDS_PER_ASSET = 20
MAX_ADVISORY_ISSUES = 10
MAX_BINDINGS_USED = 100
MAX_NOTES_CHARS = 1200
MAX_CAVEAT_CHARS = 600
MAX_IDENTITY_LINKS = 20

SELECTION_BINDING_DOMINANCE = 2.0  # pick on bindings only when ≥2× the runner-up
SELECTION_FRESH_DAYS = 7
SELECTION_STALE_DAYS = 14


# ── facets (what the consumer wants the resolver to do) ──────────────────────
#
# Each facet is on by default and can be switched off per deployment with an environment variable,
# or per call with configure_override() — useful for before/after comparisons of the same artifact.


def _truthy(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


_OVERRIDE_KEYS = ("disambiguation", "validation", "source_selection")
_override: dict[str, bool] | None = None


def configure_override(raw: Any) -> dict[str, bool] | None:
    """Install (or clear) a per-call facet override; returns the effective override or None."""
    global _override
    _override = None
    if not isinstance(raw, dict):
        return None
    eff = {k: bool(raw[k]) for k in _OVERRIDE_KEYS if k in raw}
    _override = eff or None
    return _override


def _facet(env_name: str, key: str) -> bool:
    if _override is not None and key in _override:
        return _override[key]
    return _truthy(env_name, True)


def disambiguation_enabled() -> bool:
    return _facet("EVENTLEX_RESOLVER_DISAMBIGUATION", "disambiguation")


def validation_enabled() -> bool:
    return _facet("EVENTLEX_RESOLVER_VALIDATION", "validation")


def source_selection_enabled() -> bool:
    return _facet("EVENTLEX_RESOLVER_SOURCE_SELECTION", "source_selection")


def any_enabled() -> bool:
    return disambiguation_enabled() or validation_enabled() or source_selection_enabled()


# ── context ──────────────────────────────────────────────────────────────────


def _candidate_sources(sources: list[str] | None) -> list[str]:
    if sources:
        return sorted(set(sources))
    try:
        from eventlex.sources import registered

        return list(registered())
    except Exception:  # noqa: BLE001
        return []


async def ontology_context(asset_ids: list[str] | list[tuple[str, str]]) -> dict[str, Any] | None:
    """Published knowledge for the given assets (``"source:scope"`` strings or ``(source, scope)``
    pairs), or None when the ontology is unreachable or knows nothing about them.

    Shape: ``{"release_id", "assets": {asset_id: {identity_realm, last_verified_at, analyst_notes,
    event_bindings: [...], field_bindings: [...]}}, "identity_links": [...]}``. Event bindings carry
    the class's ``risk_tier`` and ``crosswalks`` (external names for the same behaviour); field
    bindings carry ``caveat`` when an analyst recorded one.
    """
    ids: set[str] = set()
    for item in asset_ids or []:
        if isinstance(item, tuple):
            src, scope = item
            if src and scope:
                ids.add(f"{src}:{scope}")
        elif isinstance(item, str) and ":" in item:
            ids.add(item)
    wanted = sorted(ids)
    if not wanted:
        return None
    try:
        release_id = await _db.fetchval("SELECT max(release_id) FROM ontology.releases")
        asset_rows = await _db.fetch(
            """
            SELECT asset_id, identity_realm, last_verified_at,
                   profile_notes->>'analyst_notes' AS analyst_notes
              FROM ontology.telemetry_assets
             WHERE asset_id = ANY($1::text[]) AND registry_status != 'disabled'
            """,
            wanted,
        )
        if not asset_rows:
            return None
        event_rows = await _db.fetch(
            """
            SELECT b.binding_id, b.asset_id, b.discriminator_field, b.discriminator_value,
                   b.class_key, b.confidence, b.last_verified_at,
                   c.risk_tier, c.external_refs->'crosswalks' AS crosswalks
              FROM ontology.event_bindings b
              LEFT JOIN ontology.event_classes c ON c.class_key = b.class_key
             WHERE b.asset_id = ANY($1::text[]) AND b.status = 'published'
             ORDER BY b.class_key, b.discriminator_field, b.discriminator_value
            """,
            wanted,
        )
        field_rows = await _db.fetch(
            """
            SELECT binding_id, asset_id, class_key, canonical_field, source_path,
                   value_format, coverage_ratio, confidence, last_verified_at,
                   evidence->>'caveat' AS caveat
              FROM ontology.field_bindings
             WHERE asset_id = ANY($1::text[]) AND status = 'published'
             ORDER BY canonical_field, COALESCE(class_key, '')
            """,
            wanted,
        )
        link_rows = await _db.fetch(
            """
            SELECT link_id, from_asset_id, from_canonical_field, to_asset_id,
                   to_canonical_field, confidence, evidence->>'rationale' AS rationale
              FROM ontology.identity_key_bindings
             WHERE status = 'published'
               AND (from_asset_id = ANY($1::text[]) OR to_asset_id = ANY($1::text[]))
             ORDER BY from_asset_id, from_canonical_field, to_asset_id, to_canonical_field
            """,
            wanted,
        )
    except Exception as e:  # noqa: BLE001 — fail-open
        log.warning(
            "ontology context unavailable", extra={"asset_ids": wanted, "error": f"{type(e).__name__}: {e}"}
        )
        return None

    assets: dict[str, dict[str, Any]] = {
        r["asset_id"]: {
            "identity_realm": r["identity_realm"],
            "last_verified_at": r["last_verified_at"],
            "analyst_notes": r["analyst_notes"],
            "event_bindings": [],
            "field_bindings": [],
        }
        for r in asset_rows
    }
    for r in event_rows:
        a = assets.get(r["asset_id"])
        if a is not None:
            row = dict(r)
            cw = row.get("crosswalks")
            if isinstance(cw, str):
                try:
                    cw = json.loads(cw)
                except ValueError:
                    cw = None
            row["crosswalks"] = cw if isinstance(cw, dict) else {}
            a["event_bindings"].append(row)
    for r in field_rows:
        a = assets.get(r["asset_id"])
        if a is not None:
            a["field_bindings"].append(dict(r))
    return {
        "release_id": int(release_id) if release_id is not None else None,
        "assets": assets,
        "identity_links": [dict(r) for r in link_rows],
    }


# ── disambiguation block (prompt content) ───────────────────────────────────


def disambiguation_block(ctx: dict[str, Any] | None) -> str:
    """Render the verified-knowledge prompt block; "" when there is nothing trustworthy to say."""
    if not ctx:
        return ""
    sections: list[str] = []
    crosswalk_labels: set[str] = set()
    for asset_id in sorted(ctx.get("assets") or {}):
        a = ctx["assets"][asset_id]
        notes = str(a.get("analyst_notes") or "").strip()
        if not a["event_bindings"] and not a["field_bindings"] and not notes:
            continue
        realm = f" — identity realm: {a['identity_realm']}" if a.get("identity_realm") else ""
        lines = [f"=== {asset_id}{realm} ==="]
        if notes:
            lines.append(
                "Source notes (analyst-verified — read before using this asset): " + notes[:MAX_NOTES_CHARS]
            )

        by_class: dict[tuple[str, str], list[str]] = {}
        class_meta: dict[str, dict[str, Any]] = {}
        for b in a["event_bindings"]:
            key = (b["discriminator_field"], b["class_key"])
            by_class.setdefault(key, []).append(b["discriminator_value"])
            if b.get("risk_tier") or b.get("crosswalks"):
                class_meta[b["class_key"]] = {
                    "risk": b.get("risk_tier"),
                    "crosswalks": b.get("crosswalks") or {},
                }
        if by_class:
            disc_fields = sorted({f for f, _ in by_class})
            lines.append(f"Event types (discriminator field: {', '.join(disc_fields)}):")
            for shown, ((field, class_key), values) in enumerate(
                sorted(by_class.items(), key=lambda kv: (kv[0][1], kv[0][0]))
            ):
                if shown >= MAX_CLASSES_PER_ASSET:
                    lines.append(f"  … {len(by_class) - shown} more event classes omitted")
                    break
                vals = values[:MAX_VALUES_PER_CLASS]
                extra = f" (+{len(values) - len(vals)} more values)" if len(values) > len(vals) else ""
                meta = class_meta.get(class_key) or {}
                tags = []
                if meta.get("risk"):
                    tags.append(f"risk {meta['risk']}")
                for label, name in sorted((meta.get("crosswalks") or {}).items()):
                    if name:
                        tags.append(f'{label} "{name}"')
                        crosswalk_labels.add(str(label))
                suffix = f"  [{' · '.join(tags)}]" if tags else ""
                lines.append(
                    f"  - {class_key} ← {field} IN ("
                    + ", ".join(f'"{v}"' for v in vals)
                    + f"){extra}{suffix}"
                )
            hot = sorted({k for k, m in class_meta.items() if m.get("risk") in ("critical", "high")})
            if hot:
                lines.append(
                    "  HIGH-RISK BEHAVIOURS on this source (per the class catalog's risk tiers): "
                    + ", ".join(hot[:MAX_CLASSES_PER_ASSET])
                    + ". Prefer precise predicates over broad globs on these — a false positive here "
                    "reaches an analyst as a high-priority alert."
                )

        if a["field_bindings"]:
            lines.append("Field bindings (canonical concept → real raw path, live-measured):")
            for b in a["field_bindings"][:MAX_FIELDS_PER_ASSET]:
                cov = (
                    f", {float(b['coverage_ratio']) * 100:.0f}% coverage"
                    if b.get("coverage_ratio") is not None
                    else ""
                )
                cls = f" [class {b['class_key']}]" if b.get("class_key") else ""
                fmt = (
                    f" (VALUE FORMAT: {b['value_format']} — literals compared against this field must match that format)"
                    if b.get("value_format")
                    else ""
                )
                caveat = str(b.get("caveat") or "").strip()
                cav = f"\n      CAVEAT: {caveat[:MAX_CAVEAT_CHARS]}" if caveat else ""
                lines.append(f"  - {b['canonical_field']} → {b['source_path']}{cls}{cov}{fmt}{cav}")
            if len(a["field_bindings"]) > MAX_FIELDS_PER_ASSET:
                lines.append(
                    f"  … {len(a['field_bindings']) - MAX_FIELDS_PER_ASSET} more field bindings omitted"
                )
        sections.append("\n".join(lines))

    links = ctx.get("identity_links") or []
    if links:
        lines = [
            "=== Cross-asset identity joins (analyst-verified) ===",
            "The field on the left names the SAME identity as the field on the right; join on it to "
            "carry facts (real client IP, user id, geo) from one asset to the other.",
        ]
        for link in links[:MAX_IDENTITY_LINKS]:
            why = str(link.get("rationale") or "").strip()
            why = f" — {why[:MAX_CAVEAT_CHARS]}" if why else ""
            lines.append(
                f"  - {link['from_asset_id']}.{link['from_canonical_field']}"
                f" = {link['to_asset_id']}.{link['to_canonical_field']}{why}"
            )
        if len(links) > MAX_IDENTITY_LINKS:
            lines.append(f"  … {len(links) - MAX_IDENTITY_LINKS} more joins omitted")
        sections.append("\n".join(lines))

    if not sections:
        return ""
    crosswalk_note = (
        "\nA class tagged "
        + " / ".join(f'{lbl} "x"' for lbl in sorted(crosswalk_labels))
        + " is the same behaviour that platform calls x; if the request used that vocabulary, this is the class meant.\n"
        if crosswalk_labels
        else ""
    )
    release = ctx.get("release_id")
    header = (
        "\nONTOLOGY — VERIFIED SOURCE KNOWLEDGE"
        + (f" (release #{release})" if release is not None else "")
        + (
            ": every mapping below was measured against live events and is continuously re-verified. "
            "Where this conflicts with static schema hints or your prior knowledge of these sources, "
            "TRUST THIS BLOCK — use these discriminator values for event-type filters and these raw "
            "paths for field access. Values/paths NOT listed here may still be real (coverage is "
            "partial); ground those against sampled events.\n"
        )
        + crosswalk_note
    )
    return header + "\n\n".join(sections) + "\n"


# ── advisory validation (soft issues only — never raises) ───────────────────


def _check_discriminator_values(artifact: dict[str, Any], ctx: dict[str, Any]) -> list[str]:
    issues: list[str] = []
    preds = artifact.get("scope_predicates") or {}
    if not isinstance(preds, dict):
        return issues
    for source, by_scope in preds.items():
        if not isinstance(by_scope, dict):
            continue
        for scope, fragment in by_scope.items():
            if not isinstance(fragment, str):
                continue
            asset = (ctx.get("assets") or {}).get(f"{source}:{scope}")
            if not asset:
                continue
            known_by_field: dict[str, set[str]] = {}
            for b in asset["event_bindings"]:
                known_by_field.setdefault(b["discriminator_field"], set()).add(b["discriminator_value"])
            for field, known in known_by_field.items():
                for value in sorted(compared_values(source, fragment, field) - known):
                    issues.append(
                        f"[{source}:{scope}] status_hint: ontology_unknown_event_type — "
                        f"the filter compares {field}={value!r}, which is not among the {len(known)} "
                        "event-type values the ontology has verified live for this scope. It may be real "
                        "but not yet catalogued, or a typo'd/renamed value that will never match — verify "
                        "it against recent events before enabling."
                    )
    return issues


_IP_RE = re.compile(r"^(\d{1,3}\.){3}\d{1,3}$|^[0-9a-fA-F:]+:[0-9a-fA-F:]*$")
_UUID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")


def _literal_matches_format(literal: str, value_format: str) -> bool | None:
    """True/False when the format is one we can judge; None otherwise."""
    fmt = (value_format or "").lower()
    if fmt == "iso3166_alpha2":
        return bool(re.fullmatch(r"[A-Za-z]{2}", literal))
    if fmt == "country_name":
        return not re.fullmatch(r"[A-Za-z]{2}", literal)  # the classic mismatch is an ISO code vs full names
    if fmt == "ip_address":
        return bool(_IP_RE.match(literal))
    if fmt == "email":
        return "@" in literal
    if fmt == "uuid":
        return bool(_UUID_RE.match(literal))
    return None


def _check_value_formats(artifact: dict[str, Any], ctx: dict[str, Any]) -> list[str]:
    issues: list[str] = []
    sql = artifact.get("candidate_sql")
    if not isinstance(sql, str) or not sql:
        return issues
    formats: dict[str, dict[str, list[str]]] = {}
    for asset_id, a in (ctx.get("assets") or {}).items():
        for b in a["field_bindings"]:
            if b.get("value_format"):
                formats.setdefault(b["canonical_field"], {}).setdefault(b["value_format"], []).append(
                    asset_id
                )
    for column, by_format in sorted(formats.items()):
        literals = sql_compared_literals(sql, column)
        if len(by_format) > 1 and literals:
            pairs = "; ".join(
                f"{fmt} on {', '.join(sorted(assets))}" for fmt, assets in sorted(by_format.items())
            )
            issues.append(
                f"status_hint: ontology_value_format_divergence — this query's scopes disagree on the "
                f"format of {column} ({pairs}), so a single literal comparison cannot match all of them. "
                "Split the predicate per scope or normalize on a raw path instead."
            )
        for fmt, assets in sorted(by_format.items()):
            for lit in sorted(literals):
                if _literal_matches_format(lit, fmt) is False:
                    issues.append(
                        f"[{', '.join(sorted(assets))}] status_hint: ontology_value_format_mismatch — "
                        f"the query compares {column} to {lit!r}, but this scope carries {column} as {fmt} "
                        f"values, so the comparison can never match. Rewrite the literal in the {fmt} format."
                    )
    return issues


def advisory_field_check(artifact: dict[str, Any], ctx: dict[str, Any] | None) -> list[str]:
    """Advisory notes for the consumer's review surface. NEVER raises and never blocks."""
    if not ctx or not isinstance(artifact, dict):
        return []
    issues: list[str] = []
    try:
        issues += _check_discriminator_values(artifact, ctx)
        issues += _check_value_formats(artifact, ctx)
    except Exception as e:  # noqa: BLE001 — advisory must degrade, not fail the consumer
        log.warning("ontology advisory check errored", extra={"error": f"{type(e).__name__}: {e}"})
    if len(issues) > MAX_ADVISORY_ISSUES:
        issues = issues[:MAX_ADVISORY_ISSUES] + [
            f"status_hint: ontology_advisory_truncated — {len(issues) - MAX_ADVISORY_ISSUES} further note(s) omitted."
        ]
    return issues


# ── bindings-used snapshot ──────────────────────────────────────────────────


def bindings_used(artifact: dict[str, Any], ctx: dict[str, Any] | None) -> list[dict[str, Any]]:
    """Which published bindings the artifact actually leaned on: event bindings whose discriminator
    value is compared in the scope's fragment or the SQL, field bindings whose raw path or canonical
    column the artifact references. Exact comparison extraction, not substring — one-letter
    discriminator values appear inside almost any text."""
    if not ctx or not isinstance(artifact, dict):
        return []
    out: list[dict[str, Any]] = []
    try:
        preds = artifact.get("scope_predicates")
        preds = preds if isinstance(preds, dict) else {}
        sql = artifact.get("candidate_sql")
        sql = sql if isinstance(sql, str) else ""
        rrp = artifact.get("required_raw_paths")
        rrp = rrp if isinstance(rrp, dict) else {}
        for asset_id, a in sorted((ctx.get("assets") or {}).items()):
            source, _, scope = asset_id.partition(":")
            fragment = (preds.get(source) or {}).get(scope)
            fragment = fragment if isinstance(fragment, str) else ""
            compared_by_field: dict[str, set[str]] = {}
            for b in a["event_bindings"]:
                field = b["discriminator_field"]
                if field not in compared_by_field:
                    compared_by_field[field] = compared_values(source, fragment, field) if fragment else set()
                value = b["discriminator_value"]
                if value and (value in compared_by_field[field] or f"'{value}'" in sql):
                    out.append(
                        {
                            "binding_id": str(b["binding_id"]),
                            "kind": "event",
                            "asset_id": asset_id,
                            "fact": f"{b['discriminator_field']}={b['discriminator_value']} → {b['class_key']}",
                            "confidence": float(b["confidence"]) if b.get("confidence") is not None else None,
                            "last_verified_at": b["last_verified_at"].isoformat()
                            if b.get("last_verified_at")
                            else None,
                        }
                    )
            declared_paths = set(rrp.get(scope) or [])
            for b in a["field_bindings"]:
                path, col = b["source_path"], b["canonical_field"]
                referenced = (
                    path in declared_paths
                    or (path and path in sql)
                    or (fragment and path in fragment)
                    or bool(re.search(rf"\b\w+\.{re.escape(col)}\b", sql))
                )
                if referenced:
                    out.append(
                        {
                            "binding_id": str(b["binding_id"]),
                            "kind": "field",
                            "asset_id": asset_id,
                            "fact": f"{col} → {path}",
                            "value_format": b.get("value_format"),
                            "confidence": float(b["confidence"]) if b.get("confidence") is not None else None,
                            "last_verified_at": b["last_verified_at"].isoformat()
                            if b.get("last_verified_at")
                            else None,
                        }
                    )
    except Exception as e:  # noqa: BLE001 — the snapshot is an audit extra, never fatal
        log.warning("bindings_used snapshot errored", extra={"error": f"{type(e).__name__}: {e}"})
    return out[:MAX_BINDINGS_USED]


# ── consumer pins + usage ───────────────────────────────────────────────────


async def record_binding_usage(
    consumer_kind: str, consumer_id: str, consumer_version: str, used: list[dict[str, Any]]
) -> None:
    """Append (consumer, version) ↔ binding facts. Append-only, FK-free, best-effort."""
    for u in used:
        table = "event_bindings" if u.get("kind") == "event" else "field_bindings"
        try:
            await _db.execute(
                """
                INSERT INTO ontology.binding_usage
                    (binding_table, binding_id, consumer_kind, consumer_id, consumer_version)
                VALUES ($1, $2::uuid, $3, $4, $5)
                ON CONFLICT DO NOTHING
                """,
                table,
                u["binding_id"],
                consumer_kind,
                str(consumer_id),
                str(consumer_version),
            )
        except Exception as e:  # noqa: BLE001 — instrumentation
            log.warning(
                "binding_usage insert skipped",
                extra={
                    "consumer_id": consumer_id,
                    "binding_id": u.get("binding_id"),
                    "error": f"{type(e).__name__}: {e}",
                },
            )
            return


async def pin_consumer(
    consumer_kind: str,
    consumer_id: str,
    consumer_version: str,
    ctx: dict[str, Any] | None,
    used: list[dict[str, Any]],
) -> dict[str, Any] | None:
    """Record that this consumer artifact version was built against ``ctx['release_id']`` using
    ``used`` bindings. Re-verification stamps drift onto the pin when any of those bindings drifts.
    Returns the pin row as a dict, or None when the ontology is unreachable."""
    release_id = (ctx or {}).get("release_id")
    try:
        pool = await _db.get_pool()
        async with pool.acquire() as conn:
            async with conn.transaction():
                await conn.execute(
                    """
                    INSERT INTO ontology.consumer_pins
                        (consumer_kind, consumer_id, consumer_version, release_id, bindings_used, pinned_at, drift_detected_at)
                    VALUES ($1, $2, $3, $4, $5::jsonb, now(), NULL)
                    ON CONFLICT (consumer_kind, consumer_id, consumer_version) DO UPDATE SET
                        release_id = EXCLUDED.release_id,
                        bindings_used = EXCLUDED.bindings_used,
                        pinned_at = now(),
                        drift_detected_at = NULL
                    """,
                    consumer_kind,
                    str(consumer_id),
                    str(consumer_version),
                    release_id,
                    json.dumps(used, default=str),
                )
                for u in used:
                    table = "event_bindings" if u.get("kind") == "event" else "field_bindings"
                    await conn.execute(
                        """
                        INSERT INTO ontology.binding_usage
                            (binding_table, binding_id, consumer_kind, consumer_id, consumer_version)
                        VALUES ($1, $2::uuid, $3, $4, $5) ON CONFLICT DO NOTHING
                        """,
                        table,
                        u["binding_id"],
                        consumer_kind,
                        str(consumer_id),
                        str(consumer_version),
                    )
    except Exception as e:  # noqa: BLE001 — pinning is instrumentation for the consumer
        log.warning(
            "consumer pin skipped", extra={"consumer_id": consumer_id, "error": f"{type(e).__name__}: {e}"}
        )
        return None
    return {
        "consumer_kind": consumer_kind,
        "consumer_id": str(consumer_id),
        "consumer_version": str(consumer_version),
        "release_id": release_id,
        "bindings_used": len(used),
    }


async def drift_for_consumer(
    consumer_kind: str, consumer_id: str, consumer_version: str | None = None
) -> list[dict[str, Any]]:
    """Pins of this consumer whose knowledge has drifted since they were built (newest first)."""
    try:
        rows = await _db.fetch(
            """
            SELECT consumer_kind, consumer_id, consumer_version, release_id, pinned_at, drift_detected_at,
                   jsonb_array_length(bindings_used) AS bindings_used
              FROM ontology.consumer_pins
             WHERE consumer_kind = $1 AND consumer_id = $2
               AND ($3::text IS NULL OR consumer_version = $3)
               AND drift_detected_at IS NOT NULL
             ORDER BY drift_detected_at DESC
            """,
            consumer_kind,
            str(consumer_id),
            None if consumer_version is None else str(consumer_version),
        )
        return [dict(r) for r in rows]
    except Exception as e:  # noqa: BLE001
        log.warning("drift lookup unavailable", extra={"error": f"{type(e).__name__}: {e}"})
        return []


# ── best-source selection (unspecified-source legs only) ────────────────────
#
# When the consumer named NO source for a scope that several sources carry, the ontology may know
# better: one asset can carry far more verified bindings, or be fresher. The pick is deterministic
# and conservative — it speaks only when the evidence is lopsided, and never touches a leg whose
# source the consumer chose.


def _age_days(ts: Any, now: datetime) -> float | None:
    if ts is None:
        return None
    if isinstance(ts, str):
        try:
            ts = datetime.fromisoformat(ts)
        except ValueError:
            return None
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=UTC)
    return (now - ts).total_seconds() / 86400


def pick_source(
    stats_by_source: dict[str, dict[str, Any] | None], *, now: Any = None
) -> dict[str, str] | None:
    """Deterministic choice among any number of sources from per-source asset stats
    ``{event_bindings, field_bindings, last_verified_at}``. None when the evidence does not clearly
    favour one source (caller keeps its default routing)."""
    now = now or datetime.now(UTC)
    totals = {
        src: int((s or {}).get("event_bindings") or 0) + int((s or {}).get("field_bindings") or 0)
        for src, s in stats_by_source.items()
    }
    known = {s: t for s, t in totals.items() if t > 0}
    if not known:
        return None
    if len(known) == 1:
        (chosen, t), *_ = known.items()
        others = [s for s in totals if s != chosen]
        return {
            "chosen": chosen,
            "reason": f"the ontology has {t} verified mapping(s) for {chosen} and none for "
            + (", ".join(sorted(others)) if others else "any other source"),
        }
    ranked = sorted(known.items(), key=lambda kv: (-kv[1], kv[0]))
    (hi, hi_t), (lo, lo_t) = ranked[0], ranked[1]
    if hi_t >= SELECTION_BINDING_DOMINANCE * lo_t:
        return {
            "chosen": hi,
            "reason": f"{hi_t} verified mappings vs {lo_t} on {lo} — intent grounds better where coverage is deeper",
        }
    ages = {src: _age_days((stats_by_source.get(src) or {}).get("last_verified_at"), now) for src in known}
    fresh = [s for s, a in ages.items() if a is not None and a <= SELECTION_FRESH_DAYS]
    stale = [s for s, a in ages.items() if a is None or a >= SELECTION_STALE_DAYS]
    if len(fresh) == 1 and len(stale) == len(known) - 1:
        chosen = fresh[0]
        desc = ", ".join(
            f"{s}'s are " + ("unverified" if ages[s] is None else f"{ages[s]:.0f}d stale")
            for s in sorted(stale)
        )
        return {
            "chosen": chosen,
            "reason": f"comparable mapping coverage, but {chosen}'s were re-verified {ages[chosen]:.0f}d ago while {desc}",
        }
    return None


async def _asset_stats(asset_ids: list[str]) -> dict[str, dict[str, Any]]:
    rows = await _db.fetch(
        """
        SELECT a.asset_id, a.source, a.observed_volume_per_hour, a.last_verified_at,
               (SELECT count(*) FROM ontology.event_bindings b
                 WHERE b.asset_id = a.asset_id AND b.status = 'published') AS event_bindings,
               (SELECT count(*) FROM ontology.field_bindings b
                 WHERE b.asset_id = a.asset_id AND b.status = 'published') AS field_bindings
          FROM ontology.telemetry_assets a
         WHERE a.asset_id = ANY($1::text[]) AND a.registry_status != 'disabled'
        """,
        asset_ids,
    )
    return {
        r["asset_id"]: {
            "source": r["source"],
            "event_bindings": int(r["event_bindings"]),
            "field_bindings": int(r["field_bindings"]),
            "observed_volume_per_hour": float(r["observed_volume_per_hour"])
            if r["observed_volume_per_hour"] is not None
            else None,
            "last_verified_at": r["last_verified_at"],
        }
        for r in rows
    }


def _iso(ts: Any) -> str | None:
    return ts.isoformat() if hasattr(ts, "isoformat") else ts


async def select_leg_source(scope: str, sources: list[str] | None = None) -> dict[str, Any] | None:
    """Ontology-informed source pick for a scope carried by several sources (default: every
    registered adapter). Fail-open None."""
    candidates = _candidate_sources(sources)
    if len(candidates) < 2:
        return None
    try:
        stats_by_asset = await _asset_stats([f"{s}:{scope}" for s in candidates])
    except Exception as e:  # noqa: BLE001
        log.warning(
            "source selection unavailable", extra={"scope": scope, "error": f"{type(e).__name__}: {e}"}
        )
        return None
    stats = {v["source"]: v for v in stats_by_asset.values()}
    pick = pick_source(stats)
    if not pick:
        return None
    return {
        **pick,
        "stats": {
            src: {
                "event_bindings": s["event_bindings"],
                "field_bindings": s["field_bindings"],
                "last_verified_at": _iso(s["last_verified_at"]),
            }
            for src, s in stats.items()
        },
    }


async def shadow_source_comparison(
    choices: list[tuple[str, str, str]], sources: list[str] | None = None
) -> list[dict[str, Any]] | None:
    """For legs whose source the consumer left unspecified, record what the ontology knows about
    every candidate source's asset for that scope. Metrics only; changes nothing. Fail-open None."""
    if not choices:
        return None
    candidates = _candidate_sources(sources)
    asset_ids = sorted({f"{src}:{scope}" for _, _, scope in choices for src in candidates if scope})
    if not asset_ids:
        return None
    try:
        stats = await _asset_stats(asset_ids)
    except Exception as e:  # noqa: BLE001
        log.warning("shadow comparison unavailable", extra={"error": f"{type(e).__name__}: {e}"})
        return None
    view = {
        k: {
            "event_bindings": v["event_bindings"],
            "field_bindings": v["field_bindings"],
            "observed_volume_per_hour": v["observed_volume_per_hour"],
            "last_verified_at": _iso(v["last_verified_at"]),
        }
        for k, v in stats.items()
    }
    return [
        {
            "leg_id": leg_id,
            "scope": scope,
            "chosen_source": chosen,
            "chosen_asset": view.get(f"{chosen}:{scope}"),
            "alternates": {s: view.get(f"{s}:{scope}") for s in candidates if s != chosen},
        }
        for leg_id, chosen, scope in choices
    ]


# ── concept-aware source selection ──────────────────────────────────────────
#
# pick_source() counts bindings; it cannot know that "login from a new country" needs geo_country,
# which only one of two otherwise-comparable sources carries. These helpers derive what a query leg
# NEEDS (event classes + canonical fields), measure which candidate asset covers them, and choose
# the source that covers strictly more — naming the differentiator. Ties fall through to the
# binding ladder. Deterministic and fail-open.

_FIELD_SYNONYMS: dict[str, tuple[str, ...]] = {
    "geo_country": ("country", "countries", "geo", "geograph", "location", "foreign", "abroad", "nation"),
    "geo_city": ("city", "cities"),
    "src_ip": ("ip", "ip address", "ip addr", "source ip", "address", "asn", "vpn", "proxy", "tor"),
    "user_agent": ("user agent", "user-agent", "useragent", "browser", "device"),
    "session_id": ("session", "sessions", "token replay"),
    # success/failure words are deliberately absent: on identity sources the outcome IS the class
    # (logon_success vs logon_failure), not a field.
    "status": ("outcome", "status", "denied", "allowed", "blocked", "result"),
    "target": ("target", "targeted", "victim", "another user", "other user", "another account"),
    "hostname": ("host", "hostname", "server"),
    "resource": ("bucket", "resource", "role", "endpoint", "api", "object"),
}
_WORDISH = r"(?<![\w-])%s(?:s|es|ed|ing)?(?![\w-])"
_LOGIN_RE = re.compile(r"(?<![\w-])(log(?:in|on|s in|ged in)|sign(?:-| )?in|authenticat\w*)(?![\w-])")
_FAILURE_RE = re.compile(r"(?<![\w-])(fail\w*|denied|reject\w*|invalid|bad password|unsuccessful)(?![\w-])")


def _phrase_in(text: str, phrase: str) -> bool:
    return re.search(_WORDISH % re.escape(phrase.lower()), text) is not None


def _match_classes(text: str, class_catalog: list[dict[str, Any]]) -> set[str]:
    found: set[str] = set()
    for c in class_catalog or []:
        key = str(c.get("class_key") or "")
        terms = [str(t) for t in (c.get("analyst_terms") or []) if t]
        tail = key.split(".")[-1].replace("_", " ") if key else ""
        if tail and len(tail) > 4:
            terms.append(tail)
        for t in terms:
            if t and _phrase_in(text, t):
                found.add(key)
                break
    return found


def infer_leg_needs(text: str, class_catalog: list[dict[str, Any]]) -> dict[str, set[str]]:
    """Fallback derivation from free text: classes via analyst terms, fields via the synonym table."""
    low = f" {(text or '').lower()} "
    fields = {f for f, syns in _FIELD_SYNONYMS.items() if any(_phrase_in(low, s) for s in syns)}
    classes = _match_classes(low, class_catalog)
    known = {str(c.get("class_key")) for c in class_catalog or []}
    auth_classes = {"authentication.logon_success", "authentication.logon_failure"}
    if not (classes & auth_classes) and _LOGIN_RE.search(low):
        want = "authentication.logon_failure" if _FAILURE_RE.search(low) else "authentication.logon_success"
        if want in known:
            classes.add(want)
    return {"classes": classes, "fields": fields}


def leg_needs(leg: dict[str, Any], class_catalog: list[dict[str, Any]]) -> dict[str, set[str]]:
    """What a query leg needs. Declared ``concepts`` / ``needed_fields`` win; free text in
    ``intent`` / ``judgment_criteria`` fills only what was not declared."""
    declared_fields = {f for f in (leg.get("needed_fields") or []) if f in CANONICAL_FIELDS}
    concepts = [str(c) for c in (leg.get("concepts") or []) if c]
    classes: set[str] = set()
    for c in concepts:
        classes |= _match_classes(f" {c.lower()} ", class_catalog)
    text = " ".join(str(leg.get(k) or "") for k in ("intent", "judgment_criteria"))
    inferred = infer_leg_needs(text, class_catalog)
    return normalize_needs(
        {
            "classes": classes if concepts else inferred["classes"],
            "fields": declared_fields if declared_fields else inferred["fields"],
        }
    )


_NON_DIFFERENTIATING_FIELDS = frozenset({"activity"})
_OUTCOME_CLASSES = frozenset(
    {"authentication.logon_success", "authentication.logon_failure", "authentication.mfa_challenge"}
)


def normalize_needs(needs: dict[str, set[str]]) -> dict[str, set[str]]:
    classes = set(needs.get("classes") or ())
    fields = set(needs.get("fields") or ()) - _NON_DIFFERENTIATING_FIELDS
    if classes & _OUTCOME_CLASSES:
        fields.discard("status")
    return {"classes": classes, "fields": fields}


def merge_needs(needs_list: list[dict[str, set[str]]]) -> dict[str, set[str]]:
    """Union of several legs' needs — decide the source ONCE per scope so every leg lands on the same one."""
    out: dict[str, set[str]] = {"classes": set(), "fields": set()}
    for n in needs_list:
        out["classes"] |= set((n or {}).get("classes") or ())
        out["fields"] |= set((n or {}).get("fields") or ())
    return normalize_needs(out)


async def load_class_catalog() -> list[dict[str, Any]]:
    try:
        rows = await _db.fetch(
            "SELECT class_key, analyst_terms FROM ontology.event_classes WHERE status = 'active'"
        )
        return [{"class_key": r["class_key"], "analyst_terms": list(r["analyst_terms"] or [])} for r in rows]
    except Exception as e:  # noqa: BLE001
        log.warning("class catalog unavailable", extra={"error": f"{type(e).__name__}: {e}"})
        return []


async def asset_concept_coverage(asset_ids: list[str]) -> dict[str, dict[str, Any]]:
    """``{asset_id: {classes: set, fields: {canonical_field: set(class_key|None)}}}`` over PUBLISHED
    bindings. Assets with no published bindings are omitted."""
    out: dict[str, dict[str, Any]] = {}
    if not asset_ids:
        return out
    try:
        ev = await _db.fetch(
            "SELECT asset_id, class_key FROM ontology.event_bindings WHERE asset_id = ANY($1::text[]) AND status = 'published'",
            asset_ids,
        )
        fb = await _db.fetch(
            "SELECT asset_id, canonical_field, class_key FROM ontology.field_bindings "
            "WHERE asset_id = ANY($1::text[]) AND status = 'published'",
            asset_ids,
        )
    except Exception as e:  # noqa: BLE001
        log.warning("coverage unavailable", extra={"error": f"{type(e).__name__}: {e}"})
        return out
    for r in ev:
        out.setdefault(r["asset_id"], {"classes": set(), "fields": {}})["classes"].add(r["class_key"])
    for r in fb:
        a = out.setdefault(r["asset_id"], {"classes": set(), "fields": {}})
        a["fields"].setdefault(r["canonical_field"], set()).add(r["class_key"])
    return out


def concept_coverage(needs: dict[str, set[str]], cov: dict[str, Any] | None) -> dict[str, set[str]]:
    need_c = set(needs.get("classes") or ())
    need_f = set(needs.get("fields") or ())
    if not cov:
        return {
            "classes_covered": set(),
            "fields_covered": set(),
            "classes_missing": need_c,
            "fields_missing": need_f,
        }
    have_c = set(cov.get("classes") or ())
    classes_covered = need_c & have_c
    fields_covered: set[str] = set()
    for f in need_f:
        scopes = cov.get("fields", {}).get(f)
        if not scopes:
            continue
        if None in scopes or (not need_c and scopes) or (scopes & classes_covered):
            fields_covered.add(f)
    return {
        "classes_covered": classes_covered,
        "fields_covered": fields_covered,
        "classes_missing": need_c - classes_covered,
        "fields_missing": need_f - fields_covered,
    }


def pick_source_by_concepts(
    needs: dict[str, set[str]], cov_by_source: dict[str, dict[str, Any] | None]
) -> dict[str, Any] | None:
    """Choose the source covering strictly more of what the leg needs (classes first, then fields),
    among any number of candidates. None when nothing is needed, nothing is known, or the best is tied."""
    if not (needs.get("classes") or needs.get("fields")):
        return None
    if not any(cov_by_source.get(s) for s in cov_by_source):
        return None
    scored = {s: concept_coverage(needs, cov_by_source.get(s)) for s in cov_by_source}
    rank = {s: (len(c["classes_covered"]), len(c["fields_covered"])) for s, c in scored.items()}
    best = max(rank.values())
    winners = [s for s, r in rank.items() if r == best]
    if len(winners) != 1 or best == (0, 0):
        return None
    chosen = winners[0]
    others = [s for s in cov_by_source if s != chosen]
    others_covered: set[str] = set()
    for o in others:
        others_covered |= scored[o]["classes_covered"] | scored[o]["fields_covered"]
    gained = sorted((scored[chosen]["classes_covered"] | scored[chosen]["fields_covered"]) - others_covered)
    return {
        "chosen": chosen,
        "reason": (
            f"{chosen} carries {', '.join(gained[:4])}"
            + (f" (+{len(gained) - 4} more)" if len(gained) > 4 else "")
            + f" that this leg needs; {', '.join(sorted(others))} "
            + ("have" if len(others) > 1 else "has")
            + " no published mapping for "
            + ("them" if len(gained) > 1 else "it")
        ),
        "coverage": {
            s: {
                "classes_covered": sorted(c["classes_covered"]),
                "fields_covered": sorted(c["fields_covered"]),
                "missing": sorted(c["classes_missing"] | c["fields_missing"]),
            }
            for s, c in scored.items()
        },
    }


async def select_leg_source_by_needs(
    scope: str, needs: dict[str, set[str]] | None, sources: list[str] | None = None
) -> dict[str, Any] | None:
    """Concept-aware pick first; the binding ladder as the tie-breaker."""
    candidates = _candidate_sources(sources)
    if len(candidates) < 2:
        return None
    if needs and (needs.get("classes") or needs.get("fields")):
        cov = await asset_concept_coverage([f"{s}:{scope}" for s in candidates])
        pick = pick_source_by_concepts(needs, {s: cov.get(f"{s}:{scope}") for s in candidates})
        if pick:
            return {
                **pick,
                "needs": {
                    "classes": sorted(needs.get("classes") or ()),
                    "fields": sorted(needs.get("fields") or ()),
                },
            }
    return await select_leg_source(scope, candidates)


async def concept_advisories(
    legs: list[tuple[str, str, str, dict[str, set[str]]]], sources: list[str] | None = None
) -> list[str]:
    """Soft ``ontology_missing_concept`` notes: a leg's resolved asset has published knowledge but
    none for a class/field the leg needs. Names sibling sources (same scope) that do carry it."""
    legs = [t for t in legs if t[3] and (t[3].get("classes") or t[3].get("fields"))]
    if not legs:
        return []
    candidates = set(_candidate_sources(sources)) | {src for _, src, _, _ in legs}
    ids = sorted({f"{s}:{sc}" for _, _, sc, _ in legs for s in candidates})
    cov = await asset_concept_coverage(ids)
    out: list[str] = []
    for leg_id, source, scope, needs in legs:
        mine = cov.get(f"{source}:{scope}")
        if not mine:
            continue
        c = concept_coverage(needs, mine)
        missing = sorted(c["classes_missing"] | c["fields_missing"])
        if not missing:
            continue
        msg = (
            f"[{source}:{scope}] status_hint: ontology_missing_concept — leg {leg_id} needs {', '.join(missing)}, "
            "for which this scope has no published mapping; the leg may be blind to that part of the behaviour."
        )
        for other in sorted(candidates - {source}):
            oc = concept_coverage(needs, cov.get(f"{other}:{scope}"))
            elsewhere = sorted(set(missing) - (oc["classes_missing"] | oc["fields_missing"]))
            if elsewhere:
                msg += f" {other}:{scope} does carry {', '.join(elsewhere)} — consider routing there."
        out.append(msg)
        if len(out) >= MAX_ADVISORY_ISSUES:
            break
    return out
