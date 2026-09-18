"""Trusted-state lifecycle — the one module that mutates published ontology rows.

Both the analyst verdict endpoints and the discovery publisher go through these primitives, so
the two paths cannot drift apart: the same publish / confirm / deprecate operations back both,
and both stamp the same release bookkeeping.

Trust rules enforced here:

- Publishing writes rows as ``status='published'`` guarded by a partial unique index — a second
  published truth for the same fact is structurally impossible; conflicts surface as skips, never
  silent overwrites.
- Analyst confirmation of an existing binding is an in-place trust update (provenance→analyst,
  confidence floor 0.95, caveat resolved) and does NOT mint a release — nothing a consumer would
  read changed.
- Drift and outcome flags are NOT confirmations. They resolve with keep / retire: keep records the
  analyst's judgment and resets the drift streak without touching confidence or provenance; retire
  deprecates. approve / reject are refused on those proposal types, because "approving" a drift
  flag used to bless a binding at 0.95 by accident.
- Publish / deprecate DO stamp a release. Analyst releases are per review session (reused within
  RELEASE_SESSION_MINUTES), not per click.
- value_format is a fixed vocabulary (VALUE_FORMATS); anything else is normalized or dropped.
"""

from __future__ import annotations

import json
from typing import Any

from eventlex import db as _db
from eventlex.core.vocab import (
    ANALYST_SESSION_SUMMARY,
    CANONICAL_FIELDS,
    CONFLICTS_WITH_PUBLISHED,
    FLAG_PROPOSAL_TYPES,
    PROVENANCES,
    RELEASE_SESSION_MINUTES,
    RESOLVABLE_STATUSES,
    VALUE_FORMATS,
    check_binding_table,
    normalize_value_format,
)
from eventlex.logging import get_logger

log = get_logger(__name__)


class ReleaseHandle:
    """Lazily creates at most one ``ontology.releases`` row per batch.

    For analyst review sessions (``session=True``) the handle first reuses the newest release by
    the same publisher created within RELEASE_SESSION_MINUTES, so a docket of twenty approvals is
    one release, not twenty.
    """

    def __init__(self, conn: Any, summary: str, published_by: str, *, session: bool = False):
        self._conn = conn
        self._summary = summary
        self._published_by = published_by
        self._session = session
        self.release_id: int | None = None

    async def get(self) -> int:
        if self.release_id is None and self._session:
            self.release_id = await self._conn.fetchval(
                f"""
                SELECT release_id FROM ontology.releases
                 WHERE published_by = $1 AND summary LIKE $2
                   AND created_at > now() - interval '{RELEASE_SESSION_MINUTES} minutes'
                 ORDER BY release_id DESC LIMIT 1
                """,
                self._published_by,
                f"{ANALYST_SESSION_SUMMARY}%",
            )
        if self.release_id is None:
            self.release_id = await self._conn.fetchval(
                "INSERT INTO ontology.releases (summary, published_by) VALUES ($1, $2) RETURNING release_id",
                self._summary,
                self._published_by,
            )
        return self.release_id


async def publish_event_binding(
    conn: Any,
    release: ReleaseHandle,
    *,
    asset_id: str,
    discriminator_field: str,
    discriminator_value: str,
    class_key: str,
    confidence: float | None,
    provenance: str,
    evidence: dict[str, Any],
    proposed_by: str,
    reviewed_by: str | None = None,
) -> str | None:
    """Insert a published event binding; returns its binding_id, or None when a published row for
    the same fact already exists (partial-unique conflict → skip, never clobber)."""
    row = await conn.fetchval(
        """
        INSERT INTO ontology.event_bindings
            (asset_id, discriminator_field, discriminator_value, class_key,
             status, confidence, provenance, evidence, proposed_by, reviewed_by,
             published_in_release)
        VALUES ($1, $2, $3, $4, 'published', $5, $6, $7::jsonb, $8, $9, $10)
        ON CONFLICT (asset_id, discriminator_field, discriminator_value)
            WHERE status = 'published'
        DO NOTHING
        RETURNING binding_id
        """,
        asset_id,
        discriminator_field,
        discriminator_value,
        class_key,
        confidence,
        provenance,
        json.dumps(evidence),
        proposed_by,
        reviewed_by,
        await release.get(),
    )
    return str(row) if row else None


async def publish_field_binding(
    conn: Any,
    release: ReleaseHandle,
    *,
    asset_id: str,
    class_key: str | None,
    canonical_field: str,
    source_path: str,
    value_format: str | None,
    observed_type: str | None,
    coverage_ratio: float | None,
    confidence: float | None,
    provenance: str,
    evidence: dict[str, Any],
    proposed_by: str,
    reviewed_by: str | None = None,
) -> str | None:
    fmt = normalize_value_format(value_format)
    if value_format and fmt != str(value_format).strip().lower():
        evidence = {**evidence, "value_format_raw": value_format}
    row = await conn.fetchval(
        """
        INSERT INTO ontology.field_bindings
            (asset_id, class_key, canonical_field, source_path, value_format,
             observed_type, coverage_ratio, baseline_coverage, status, confidence,
             provenance, evidence, proposed_by, reviewed_by, published_in_release)
        VALUES ($1, $2, $3, $4, $5, $6, $7, $7, 'published', $8, $9, $10::jsonb,
                $11, $12, $13)
        ON CONFLICT (asset_id, COALESCE(class_key, ''), canonical_field)
            WHERE status = 'published'
        DO NOTHING
        RETURNING binding_id
        """,
        asset_id,
        class_key,
        canonical_field,
        source_path,
        fmt,
        observed_type,
        coverage_ratio,
        confidence,
        provenance,
        json.dumps(evidence),
        proposed_by,
        reviewed_by,
        await release.get(),
    )
    return str(row) if row else None


async def _confirm_binding(conn: Any, table: str, binding_id: Any, resolved_by: str) -> bool:
    """Analyst confirms an existing published binding: analyst provenance, confidence floor 0.95,
    any caveat folded into a resolved review record."""
    _check_table(table)
    row = await conn.fetchval(
        f"""
        UPDATE ontology.{table} SET
            provenance = 'analyst',
            confidence = GREATEST(COALESCE(confidence, 0), 0.95),
            reviewed_by = $2,
            evidence = (evidence - 'caveat')
                || jsonb_build_object('analyst_review', jsonb_build_object(
                       'verdict', 'confirmed',
                       'by', $2::text,
                       'resolved_caveat', evidence->>'caveat')),
            updated_at = now()
        WHERE binding_id = $1 AND status = 'published'
        RETURNING 1
        """,
        binding_id,
        resolved_by,
    )
    return bool(row)


async def _deprecate_binding(
    conn: Any, release: ReleaseHandle, table: str, binding_id: Any, resolved_by: str
) -> bool:
    _check_table(table)
    row = await conn.fetchval(
        f"""
        UPDATE ontology.{table} SET
            status = 'deprecated',
            reviewed_by = $2,
            superseded_in_release = $3,
            updated_at = now()
        WHERE binding_id = $1 AND status = 'published'
        RETURNING 1
        """,
        binding_id,
        resolved_by,
        await release.get(),
    )
    return bool(row)


async def _keep_binding(
    conn: Any, table: str, binding_id: Any, resolved_by: str, payload: dict[str, Any]
) -> bool:
    """Analyst keeps a flagged binding: record the judgment, reset the drift streak. Confidence and
    provenance are deliberately untouched — keeping a mapping through a noisy week is not the same
    as verifying it."""
    _check_table(table)
    review = {
        "verdict": "kept",
        "by": resolved_by,
        "expected": payload.get("expected_coverage", payload.get("stored_coverage")),
        "measured": payload.get("measured_coverage", payload.get("live_count_7d")),
        "weekday": payload.get("weekday"),
    }
    row = await conn.fetchval(
        f"""
        UPDATE ontology.{table} SET
            drift_streak = 0,
            reviewed_by = $2,
            evidence = evidence || jsonb_build_object(
                'reviews', COALESCE(evidence->'reviews', '[]'::jsonb)
                           || jsonb_build_array($3::jsonb || jsonb_build_object('at', now()))),
            updated_at = now()
        WHERE binding_id = $1 AND status = 'published'
        RETURNING 1
        """,
        binding_id,
        resolved_by,
        json.dumps(review),
    )
    return bool(row)


async def clear_consumer_drift_marks(conn: Any, binding_id: Any) -> None:
    """Clear ``drift_detected_at`` on consumer pins that include this binding, unless another pinned
    binding still has an open drift flag. Best effort: a failure here never blocks the verdict."""
    try:
        await conn.execute(
            """
            UPDATE ontology.consumer_pins p
               SET drift_detected_at = NULL
             WHERE p.drift_detected_at IS NOT NULL
               AND p.bindings_used @> jsonb_build_array(jsonb_build_object('binding_id', $1::text))
               AND NOT EXISTS (
                   SELECT 1
                     FROM jsonb_array_elements(p.bindings_used) b
                     JOIN ontology.change_proposals cp
                       ON cp.target_id = (b ->> 'binding_id')::uuid
                    WHERE cp.proposal_type = 'reverify_drift'
                      AND cp.status = 'pending_review'
                      AND cp.target_id <> $1::uuid
               )
            """,
            str(binding_id),
        )
    except Exception as e:  # noqa: BLE001 — best-effort mirror of the re-verify job's clear
        log.warning(
            "consumer drift clear skipped",
            extra={"binding_id": str(binding_id), "error": f"{type(e).__name__}: {e}"},
        )


def _check_table(table: str) -> str:
    """Every table name interpolated into SQL in this module passes through here first."""
    return check_binding_table(table)


def _table_for(p: Any) -> str:
    return _check_table(
        p["target_table"] or ("event_bindings" if "event" in p["proposal_type"] else "field_bindings")
    )


async def resolve_proposals(proposal_ids: list[str], verdict: str, resolved_by: str) -> dict[str, Any]:
    """Apply an analyst verdict to open change proposals.

    approve: update_* proposals confirm their target binding in place; new_* proposals publish
      their payload (or create the class).
    reject: update_* proposals deprecate the target binding; new_* proposals simply close.
    keep / retire: ONLY for reverify_drift / outcome_low flags — keep records the judgment and
      resets the streak; retire deprecates the binding.
    approve/reject on a flag, or keep/retire on anything else, is skipped with reason
      'use keep/retire' / 'not a flag' (the API turns that into 409).

    Result buckets: ``applied`` changed published truth (or confirmed it, when the proposal
    duplicated an existing mapping); ``closed`` proposals were moot and were closed without changes
    (their binding already retired, or the class already exists); ``skipped`` proposals stay open —
    wrong verb, not open, or blocked by a conflicting published mapping. Each closed / skipped entry
    carries a stable ``reason`` and an analyst-facing ``message``.
    """
    if verdict not in ("approve", "reject", "keep", "retire"):
        raise ValueError("verdict must be one of approve, reject, keep, retire")

    final_status = {"approve": "approved", "reject": "rejected", "keep": "kept", "retire": "retired"}[verdict]
    applied: list[dict[str, Any]] = []
    closed: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    pool = await _db.get_pool()
    async with pool.acquire() as conn:
        async with conn.transaction():
            release = ReleaseHandle(
                conn, f"{ANALYST_SESSION_SUMMARY} ({resolved_by})", resolved_by, session=True
            )
            for pid in proposal_ids:
                p = await conn.fetchrow(
                    "SELECT * FROM ontology.change_proposals "
                    "WHERE proposal_id = $1 AND status = ANY($2::text[]) FOR UPDATE",
                    pid,
                    list(RESOLVABLE_STATUSES),
                )
                if p is None:
                    skipped.append({"proposal_id": pid, "reason": "not open"})
                    continue
                payload = json.loads(p["payload"]) if isinstance(p["payload"], str) else p["payload"]
                ptype = p["proposal_type"]
                is_flag = ptype in FLAG_PROPOSAL_TYPES
                if is_flag and verdict in ("approve", "reject"):
                    skipped.append({"proposal_id": pid, "reason": "use keep/retire"})
                    continue
                if not is_flag and verdict in ("keep", "retire"):
                    skipped.append({"proposal_id": pid, "reason": "not a flag"})
                    continue

                ok = True
                # An approved proposal keeps the provenance it was proposed under (a cited import
                # stays imported_knowledge); anything else is the discovery default.
                proposed_provenance = (
                    payload.get("provenance") if payload.get("provenance") in PROVENANCES else "discovery_llm"
                )
                # Set when approve publishes a NEW binding: the proposal closes linked to it, so a
                # later audit (or reject) knows exactly which row it created.
                new_target: tuple[str, Any] | None = None
                if verdict == "keep":
                    ok = await _keep_binding(conn, _table_for(p), p["target_id"], resolved_by, payload)
                    if ok:
                        await clear_consumer_drift_marks(conn, p["target_id"])
                elif verdict == "retire":
                    ok = await _deprecate_binding(conn, release, _table_for(p), p["target_id"], resolved_by)
                elif verdict == "approve":
                    if p["target_id"] is not None:
                        ok = await _confirm_binding(conn, _table_for(p), p["target_id"], resolved_by)
                    elif ptype == "new_event_binding":
                        bid = await publish_event_binding(
                            conn,
                            release,
                            asset_id=p["asset_id"],
                            discriminator_field=payload["discriminator_field"],
                            discriminator_value=payload["discriminator_value"],
                            class_key=payload["class_key"],
                            confidence=payload.get("confidence"),
                            provenance=proposed_provenance,
                            evidence=payload.get("evidence") or {"origin": "analyst_approved_proposal"},
                            proposed_by=payload.get("origin") or "discovery_llm",
                            reviewed_by=resolved_by,
                        )
                        ok = bid is not None
                        new_target = ("event_bindings", bid)
                    elif ptype == "new_field_binding":
                        bid = await publish_field_binding(
                            conn,
                            release,
                            asset_id=p["asset_id"],
                            class_key=payload.get("class_key"),
                            canonical_field=payload["canonical_field"],
                            source_path=payload["source_path"],
                            value_format=payload.get("value_format"),
                            observed_type=payload.get("observed_type"),
                            coverage_ratio=payload.get("coverage_ratio"),
                            confidence=payload.get("confidence"),
                            provenance=proposed_provenance,
                            evidence=payload.get("evidence") or {"origin": "analyst_approved_proposal"},
                            proposed_by=payload.get("origin") or "discovery_llm",
                            reviewed_by=resolved_by,
                        )
                        ok = bid is not None
                        new_target = ("field_bindings", bid)
                    elif ptype == "new_event_class":
                        ok = bool(
                            await conn.fetchval(
                                """
                                INSERT INTO ontology.event_classes
                                    (class_key, category, ocsf_class_uid, description,
                                     canonical_fields, analyst_terms, seeded)
                                VALUES ($1, $2, $3, $4, $5::jsonb, $6::text[], false)
                                ON CONFLICT (class_key) DO NOTHING
                                RETURNING 1
                                """,
                                payload["class_key"],
                                payload.get("category", "uncategorized"),
                                payload.get("ocsf_class_uid"),
                                payload.get("description", ""),
                                json.dumps(payload.get("canonical_fields") or {}),
                                payload.get("analyst_terms") or [],
                            )
                        )
                    else:
                        skipped.append({"proposal_id": pid, "reason": f"unsupported type {ptype}"})
                        continue
                else:  # reject
                    if p["target_id"] is not None:
                        ok = await _deprecate_binding(
                            conn, release, _table_for(p), p["target_id"], resolved_by
                        )
                    # target-less new_* rejections close with no side effects.

                if ok:
                    await _close_proposal(
                        conn,
                        pid,
                        final_status,
                        resolved_by,
                        target_table=new_target[0] if new_target else None,
                        target_id=new_target[1] if new_target else None,
                    )
                    applied.append({"proposal_id": pid, "type": ptype})
                    continue

                # The verdict found nothing to act on. Work out why before deciding: a proposal the
                # world has moved past is closed under an honest status; a proposal blocked by
                # conflicting published truth stays open with the conflict spelled out. Never stamp
                # `approved` on something that approved nothing.
                bucket, entry = await _explain_no_op(conn, p, payload, verdict, final_status, resolved_by)
                entry["proposal_id"] = pid
                entry["type"] = ptype
                {"applied": applied, "closed": closed, "skipped": skipped}[bucket].append(entry)
    return {
        "verdict": verdict,
        "applied": applied,
        "closed": closed,
        "skipped": skipped,
        "release_id": release.release_id,
    }


async def _close_proposal(
    conn: Any,
    pid: Any,
    status: str,
    resolved_by: str,
    *,
    target_table: str | None = None,
    target_id: Any = None,
) -> None:
    if target_id is not None:
        await conn.execute(
            "UPDATE ontology.change_proposals SET status = $2, resolved_at = now(), "
            "resolved_by = $3, target_table = $4, target_id = $5 WHERE proposal_id = $1",
            pid,
            status,
            resolved_by,
            target_table,
            target_id,
        )
        return
    await conn.execute(
        "UPDATE ontology.change_proposals SET status = $2, resolved_at = now(), resolved_by = $3 WHERE proposal_id = $1",
        pid,
        status,
        resolved_by,
    )


def _fact_label(p: Any, payload: dict[str, Any]) -> str:
    """Human handle for the fact a binding proposal is about."""
    if p["proposal_type"] == "new_event_binding":
        return f"{p['asset_id']} {payload.get('discriminator_field')}={json.dumps(payload.get('discriminator_value'))}"
    cls = payload.get("class_key")
    return f"{p['asset_id']} {payload.get('canonical_field')}" + (f" ({cls})" if cls else "")


async def _explain_no_op(
    conn: Any,
    p: Any,
    payload: dict[str, Any],
    verdict: str,
    final_status: str,
    resolved_by: str,
) -> tuple[str, dict[str, Any]]:
    """Decide what a verdict that changed no binding row actually means.

    Returns (bucket, entry) where bucket is one of:
      applied  the proposal duplicated an already-published mapping of the SAME fact and the
               analyst approved it — the published binding is confirmed in their name and the
               proposal linked to it
      closed   the proposal is moot (its binding was already retired, or the class already exists)
               — closed without touching published truth
      skipped  the proposal stays open: a DIFFERENT published mapping of the same fact blocks it
               (retire that first), or the cause is unknown
    Every entry carries ``reason`` (stable key) and ``message`` (analyst-facing).
    """
    ptype = p["proposal_type"]

    if p["target_id"] is not None:
        table = _table_for(p)
        status = await conn.fetchval(
            f"SELECT status FROM ontology.{table} WHERE binding_id = $1", p["target_id"]
        )
        if status == "published":
            return "skipped", {
                "reason": "not applied",
                "message": "The mapping is published but the update did not land; nothing was changed.",
            }
        moot_status = final_status if verdict in ("reject", "retire") else "superseded"
        await _close_proposal(conn, p["proposal_id"], moot_status, resolved_by)
        if status is None:
            return "closed", {
                "reason": "target_missing",
                "message": "The mapping this proposal referred to no longer exists; "
                f"the proposal was closed ({moot_status}) without changes.",
            }
        return "closed", {
            "reason": "target_retired",
            "target_status": status,
            "message": f"The mapping this proposal referred to was already {status}; "
            f"the proposal was closed ({moot_status}) without changes.",
        }

    if verdict != "approve":
        return "skipped", {"reason": "not applied", "message": "Nothing to apply."}

    if ptype == "new_event_class":
        await _close_proposal(conn, p["proposal_id"], "superseded", resolved_by)
        return "closed", {
            "reason": "class_exists",
            "message": f"Event class {payload.get('class_key')} already exists; "
            "the proposal was closed (superseded) without changes.",
        }

    if ptype == "new_event_binding":
        existing = await conn.fetchrow(
            """
            SELECT binding_id, class_key FROM ontology.event_bindings
             WHERE asset_id = $1 AND discriminator_field = $2
               AND discriminator_value = $3 AND status = 'published'
            """,
            p["asset_id"],
            payload.get("discriminator_field"),
            payload.get("discriminator_value"),
        )
        table, key = "event_bindings", "class_key"
    elif ptype == "new_field_binding":
        existing = await conn.fetchrow(
            """
            SELECT binding_id, source_path FROM ontology.field_bindings
             WHERE asset_id = $1 AND COALESCE(class_key, '') = COALESCE($2, '')
               AND canonical_field = $3 AND status = 'published'
            """,
            p["asset_id"],
            payload.get("class_key"),
            payload.get("canonical_field"),
        )
        table, key = "field_bindings", "source_path"
    else:
        return "skipped", {"reason": "not applied", "message": "Nothing to apply."}

    if existing is None:
        return "skipped", {
            "reason": "not applied",
            "message": "The mapping could not be published and no published mapping "
            "of the same fact was found; nothing was changed.",
        }

    fact = _fact_label(p, payload)
    if existing[key] == payload.get(key):
        confirmed = await _confirm_binding(conn, table, existing["binding_id"], resolved_by)
        await _close_proposal(
            conn,
            p["proposal_id"],
            "approved",
            resolved_by,
            target_table=table,
            target_id=existing["binding_id"],
        )
        return "applied", {
            "reason": "duplicate_confirmed",
            "existing_binding_id": str(existing["binding_id"]),
            "confirmed": bool(confirmed),
            "message": f"{fact} was already published with the same {key}; "
            "your approval confirmed the published mapping instead.",
        }

    return "skipped", {
        "reason": CONFLICTS_WITH_PUBLISHED,
        "existing_binding_id": str(existing["binding_id"]),
        "existing": existing[key],
        "proposed": payload.get(key),
        "message": f"Already mapped: {fact} is published as {existing[key]}; this proposal "
        f"says {payload.get(key)}. Retire the published mapping on the asset page "
        "first, then approve — or reject this proposal to keep the current mapping.",
    }


# ── Admin surface primitives ─────────────────────────────────────────────────
#
# Direct analyst/admin mutations that do not go through a proposal: retiring a binding that came
# from a mapping import (no proposal ever existed for it), correcting a value_format or class, and
# adding a mapping by hand. The API layer audits them; here the release/evidence bookkeeping stays
# identical to the proposal path so the two can never disagree.


async def retire_binding(
    conn: Any, release: ReleaseHandle, table: str, binding_id: Any, by: str, reason: str | None = None
) -> bool:
    """Deprecate a published binding directly and close any open proposal that targets it
    (superseded, not rejected — the analyst acted on the binding, not on the proposal)."""
    _check_table(table)
    ok = await _deprecate_binding(conn, release, table, binding_id, by)
    if ok:
        await conn.execute(
            """
            UPDATE ontology.change_proposals
               SET status = 'superseded', resolved_at = now(), resolved_by = $2
             WHERE target_id = $1
               AND status IN ('pending_validation', 'validated', 'pending_review', 'auto_published')
            """,
            binding_id,
            f"{by} (binding retired)",
        )
        await conn.execute(
            f"""
            UPDATE ontology.{table}
               SET evidence = evidence || jsonb_build_object('retired', jsonb_build_object(
                       'by', $2::text, 'at', now(), 'reason', $3::text))
             WHERE binding_id = $1
            """,
            binding_id,
            by,
            reason,
        )
    return ok


async def edit_binding(
    conn: Any,
    release: ReleaseHandle,
    table: str,
    binding_id: Any,
    by: str,
    *,
    value_format: Any = ...,  # Ellipsis = unchanged
    class_key: Any = ...,
    confidence: Any = ...,
) -> dict[str, Any] | None:
    """In-place edit of a published binding. value_format / class_key changes alter what consumers
    read and therefore mint a release; a confidence edit does not. Returns ``{changed: [...]}`` or
    None when the binding is not a published row of that table."""
    _check_table(table)
    row = await conn.fetchrow(
        f"SELECT value_format, class_key, confidence FROM ontology.{table} "
        f"WHERE binding_id = $1 AND status = 'published'"
        if table == "field_bindings"
        else f"SELECT NULL::text AS value_format, class_key, confidence FROM ontology.{table} "
        f"WHERE binding_id = $1 AND status = 'published'",
        binding_id,
    )
    if row is None:
        return None
    sets: list[str] = []
    args: list[Any] = [binding_id]
    changed: list[dict[str, Any]] = []
    if value_format is not ... and table == "field_bindings":
        fmt = normalize_value_format(value_format) if value_format is not None else None
        if value_format is not None and fmt is None:
            raise ValueError(f"unknown value_format {value_format!r}; use one of {', '.join(VALUE_FORMATS)}")
        args.append(fmt)
        sets.append(f"value_format = ${len(args)}")
        changed.append({"field": "value_format", "from": row["value_format"], "to": fmt})
    if class_key is not ... and table == "event_bindings":
        args.append(class_key)
        sets.append(f"class_key = ${len(args)}")
        changed.append({"field": "class_key", "from": row["class_key"], "to": class_key})
    if confidence is not ...:
        args.append(float(confidence))
        sets.append(f"confidence = ${len(args)}")
        changed.append(
            {
                "field": "confidence",
                "from": float(row["confidence"]) if row["confidence"] is not None else None,
                "to": float(confidence),
            }
        )
    if not sets:
        return {"changed": []}
    if any(c["field"] in ("value_format", "class_key") for c in changed):
        args.append(await release.get())
        sets.append(f"published_in_release = ${len(args)}")
    args.append(json.dumps({"by": by, "changes": changed}))
    sets.append(
        f"evidence = evidence || jsonb_build_object('edits', "
        f"COALESCE(evidence->'edits', '[]'::jsonb) || jsonb_build_array(${len(args)}::jsonb || jsonb_build_object('at', now())))"
    )
    args.append(by)
    sets.append(f"reviewed_by = ${len(args)}")
    await conn.execute(
        f"UPDATE ontology.{table} SET {', '.join(sets)}, updated_at = now() "
        f"WHERE binding_id = $1 AND status = 'published'",
        *args,
    )
    return {"changed": changed}


async def add_manual_binding(
    conn: Any,
    release: ReleaseHandle,
    *,
    asset_id: str,
    kind: str,
    by: str,
    rationale: str,
    discriminator_field: str | None = None,
    discriminator_value: str | None = None,
    class_key: str | None = None,
    canonical_field: str | None = None,
    source_path: str | None = None,
    value_format: str | None = None,
    caveat: str | None = None,
) -> str | None:
    """Analyst-authored mapping: published immediately with analyst provenance and confidence 0.95
    (the same trust an approved confirmation earns). Returns the binding id, or None when a
    published row already exists.

    ``caveat`` is a short analyst warning about how the field may be READ — e.g. "this address is
    the load balancer, not the client" — stored in evidence and rendered to consumers next to the
    binding and highlighted on the asset page. A binding without a caveat is taken at face value.
    """
    evidence: dict[str, Any] = {"origin": "manual", "by": by, "rationale": rationale}
    if caveat and caveat.strip():
        evidence["caveat"] = caveat.strip()
    if kind == "event":
        if not (discriminator_field and discriminator_value and class_key):
            raise ValueError("event binding needs discriminator_field, discriminator_value, class_key")
        return await publish_event_binding(
            conn,
            release,
            asset_id=asset_id,
            discriminator_field=discriminator_field,
            discriminator_value=discriminator_value,
            class_key=class_key,
            confidence=0.95,
            provenance="analyst",
            evidence=evidence,
            proposed_by=by,
            reviewed_by=by,
        )
    if kind == "field":
        if not (canonical_field and source_path):
            raise ValueError("field binding needs canonical_field and source_path")
        if canonical_field not in CANONICAL_FIELDS:
            raise ValueError(f"unknown canonical_field {canonical_field!r}")
        if value_format is not None and normalize_value_format(value_format) is None:
            raise ValueError(f"unknown value_format {value_format!r}; use one of {', '.join(VALUE_FORMATS)}")
        return await publish_field_binding(
            conn,
            release,
            asset_id=asset_id,
            class_key=class_key,
            canonical_field=canonical_field,
            source_path=source_path,
            value_format=value_format,
            observed_type=None,
            coverage_ratio=None,
            confidence=0.95,
            provenance="analyst",
            evidence=evidence,
            proposed_by=by,
            reviewed_by=by,
        )
    raise ValueError("kind must be 'event' or 'field'")


# ── Cross-asset identity joins (ontology.identity_key_bindings) ──────────────
#
# "Field X on asset A names the same identity as field Y on asset B." Typical case: an access log
# carries the user email but only a load-balancer address, so the user's real client address has
# to come from the identity provider's log joined on that email. Consumers read published links
# through the resolver and render them in their knowledge block. Nothing populates this table
# automatically; every row is an analyst's verified statement.


async def add_identity_link(
    conn: Any,
    *,
    from_asset_id: str,
    from_canonical_field: str,
    to_asset_id: str,
    to_canonical_field: str,
    by: str,
    rationale: str,
    confidence: float | None = None,
) -> str | None:
    """Analyst-verified join, published immediately (provenance analyst_confirmed). Returns the link
    id, or None when a published link for the same pair — in either direction — already exists."""
    if from_canonical_field not in CANONICAL_FIELDS or to_canonical_field not in CANONICAL_FIELDS:
        raise ValueError(f"canonical fields must be in the vocabulary ({', '.join(CANONICAL_FIELDS)})")
    if (from_asset_id, from_canonical_field) == (to_asset_id, to_canonical_field):
        raise ValueError("a join must connect two different asset fields")
    if not (rationale or "").strip():
        raise ValueError("rationale is required — say how you verified the join")
    conf = 0.95 if confidence is None else float(confidence)
    if not 0 <= conf <= 1:
        raise ValueError("confidence must be between 0 and 1")
    evidence = {"origin": "manual", "by": by, "rationale": rationale.strip()}
    row = await conn.fetchval(
        """
        INSERT INTO ontology.identity_key_bindings
            (from_asset_id, from_canonical_field, to_asset_id, to_canonical_field,
             provenance, status, confidence, evidence)
        SELECT $1, $2, $3, $4, 'analyst_confirmed', 'published', $5, $6::jsonb
        WHERE NOT EXISTS (
            SELECT 1 FROM ontology.identity_key_bindings
             WHERE status = 'published'
               AND ((from_asset_id, from_canonical_field, to_asset_id, to_canonical_field) = ($1, $2, $3, $4)
                 OR (from_asset_id, from_canonical_field, to_asset_id, to_canonical_field) = ($3, $4, $1, $2))
        )
        RETURNING link_id
        """,
        from_asset_id,
        from_canonical_field,
        to_asset_id,
        to_canonical_field,
        conf,
        json.dumps(evidence),
    )
    return str(row) if row else None


async def revoke_identity_link(conn: Any, link_id: Any, by: str, reason: str | None) -> bool:
    """Revoke a published/suggested join; who and why land in evidence."""
    row = await conn.fetchval(
        """
        UPDATE ontology.identity_key_bindings
           SET status = 'revoked', updated_at = now(), evidence = evidence || $2::jsonb
         WHERE link_id = $1 AND status <> 'revoked'
        RETURNING link_id
        """,
        link_id,
        json.dumps({"revoked": {"by": by, "reason": reason}}),
    )
    return row is not None
