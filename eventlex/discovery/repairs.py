"""One-shot maintenance repairs for ontology state. Idempotent, action-invoked.

backfill_auto_published_targets: an early discovery run can write
auto_published proposals BEFORE the publisher links proposals to their
created bindings, leaving them irrevertible (reject needs target_id to know
what to deprecate). Re-derive the link from each proposal's payload natural
key. Safe to re-run: only touches rows whose target_id is still NULL.

retier_open_proposals: re-evaluate every OPEN binding proposal against the
CURRENT auto-publish policy and publish the ones that now qualify. Needed
when the policy itself changes — proposals carry the tier they were assigned
at creation, so a queue built under an older, stricter policy would otherwise
sit there forever waiting on a human the new policy no longer requires.

inspect_proposals / reopen_hollow_approvals: read/repair tools for the verdict
API. An Approve on a new-binding proposal whose fact was already published
under a DIFFERENT mapping can stamp the proposal `approved` even though the
publish itself is blocked by the conflicting published row: the row leaves
the conflict lane, published truth does not change, and no audit trail
records why. reopen_hollow_approvals finds exactly those rows and reopens them
into the conflict lane for a human.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

from eventlex.core import KNOWLEDGE_PROVENANCE, ReleaseHandle, publish_event_binding, publish_field_binding
from eventlex.db import execute, fetch, fetchrow, fetchval, get_pool
from eventlex.discovery import publisher
from eventlex.logging import get_logger

log = get_logger(__name__)

# Statuses that mean nobody has ruled on the proposal yet.
_OPEN = ("pending_validation", "validated", "pending_review")


async def backfill_auto_published_targets(_event: dict[str, Any]) -> dict[str, Any]:
    rows = await fetch(
        """
        SELECT proposal_id, proposal_type, asset_id, payload
        FROM ontology.change_proposals
        WHERE status = 'auto_published' AND target_id IS NULL
          AND proposal_type IN ('new_event_binding', 'new_field_binding')
        """
    )
    linked, unmatched = 0, 0
    for r in rows:
        payload = json.loads(r["payload"]) if isinstance(r["payload"], str) else r["payload"]
        if r["proposal_type"] == "new_event_binding":
            table = "event_bindings"
            bid = await fetchval(
                "SELECT binding_id FROM ontology.event_bindings "
                "WHERE asset_id = $1 AND discriminator_field = $2 "
                "AND discriminator_value = $3 AND status = 'published'",
                r["asset_id"],
                payload.get("discriminator_field"),
                payload.get("discriminator_value"),
            )
        else:
            table = "field_bindings"
            bid = await fetchval(
                "SELECT binding_id FROM ontology.field_bindings "
                "WHERE asset_id = $1 AND class_key IS NULL "
                "AND canonical_field = $2 AND status = 'published'",
                r["asset_id"],
                payload.get("canonical_field"),
            )
        if bid is None:
            unmatched += 1
            continue
        await execute(
            "UPDATE ontology.change_proposals SET target_table = $2, target_id = $3 WHERE proposal_id = $1",
            r["proposal_id"],
            table,
            bid,
        )
        linked += 1
    log.info("auto-published target backfill", extra={"linked": linked, "unmatched": unmatched})
    return {"examined": len(rows), "linked": linked, "unmatched": unmatched}


async def retier_open_proposals(event: dict[str, Any]) -> dict[str, Any]:
    """Re-evaluate open BINDING proposals under the current policy and publish
    those that now qualify.

    Optional event keys:
      asset_id  restrict to one asset
      dry_run   true = report what would publish, write nothing

    Deliberately narrow:
      - only `new_event_binding` / `new_field_binding`. A new concept, an edit to
        published truth, or a drift/outcome flag is a different kind of decision
        and is never auto-resolved here.
      - only proposals still OPEN. An analyst's verdict is never revisited.
      - the tier is computed by publisher.risk_tier, never re-implemented, so the
        policy has exactly one definition.
      - the stored validation is reused as recorded. This is a re-TIERING, not a
        re-probing: if the original probe was inconclusive the proposal stays
        gated, because a policy change is not new evidence.
    """
    dry_run = bool(event.get("dry_run"))
    rows = await fetch(
        f"""
        SELECT cp.proposal_id, cp.proposal_type, cp.asset_id, cp.payload,
               cp.validation_result, cp.review_lane,
               r.run_type
          FROM ontology.change_proposals cp
     LEFT JOIN ontology.discovery_runs r ON r.run_id = cp.discovery_run_id
         WHERE cp.status IN {_OPEN}
           AND cp.proposal_type IN ('new_event_binding', 'new_field_binding')
           AND ($1::text IS NULL OR cp.asset_id = $1)
      ORDER BY cp.asset_id, cp.created_at
        """,  # noqa: S608 -- _OPEN is a fixed module constant, never user input
        event.get("asset_id"),
    )

    def _j(v: Any) -> dict[str, Any]:
        return json.loads(v) if isinstance(v, str) else (v or {})

    # Asset state is still passed to risk_tier even though a looser policy may
    # ignore it — one definition of the policy, no second copy here.
    state_cache: dict[str, tuple[set[str], set[str], bool]] = {}
    eligible: list[dict[str, Any]] = []
    for r in rows:
        payload = _j(r["payload"])
        validation = _j(r["validation_result"])
        asset_id = r["asset_id"]
        if asset_id not in state_cache:
            state_cache[asset_id] = await publisher._asset_published_state(asset_id)
        classes, disc_fields, has_fields = state_cache[asset_id]
        tier = publisher.risk_tier(
            r["proposal_type"],
            payload,
            asset_published_event_classes=classes,
            asset_published_disc_fields=disc_fields,
            asset_has_published_fields=has_fields,
            conflicts=bool(validation.get("conflicts")),
            validation_passed=bool(validation.get("passed")),
        )
        if tier == "auto_publishable":
            eligible.append({"row": r, "payload": payload, "validation": validation})

    summary = {
        "examined": len(rows),
        "eligible": len(eligible),
        "by_asset": {},
        "published": 0,
        "skipped_conflict": 0,
        "dry_run": dry_run,
    }
    for e in eligible:
        aid = e["row"]["asset_id"]
        summary["by_asset"][aid] = summary["by_asset"].get(aid, 0) + 1
    if dry_run or not eligible:
        return summary

    pool = await get_pool()
    async with pool.acquire() as conn:
        async with conn.transaction():
            release = ReleaseHandle(
                conn, "policy re-tier: confidence-based auto-publish", "system:retier_open_proposals"
            )
            for e in eligible:
                r, payload, validation = e["row"], e["payload"], e["validation"]
                # Keep the provenance the proposal was created under: a cited
                # import stays imported_knowledge, a model guess stays a guess.
                provenance = KNOWLEDGE_PROVENANCE if r["run_type"] == "knowledge_import" else "discovery_llm"
                evidence: dict[str, Any] = {
                    "origin": "policy_retier",
                    "retier_policy": "current auto-publish policy",
                    "validation": validation.get("checks"),
                }
                for key in ("refs", "measured"):
                    if payload.get(key):
                        evidence[key] = payload[key]
                if payload.get("caveat"):
                    evidence["caveat"] = payload["caveat"]

                if r["proposal_type"] == "new_event_binding":
                    table = "event_bindings"
                    bid = await publish_event_binding(
                        conn,
                        release,
                        asset_id=r["asset_id"],
                        discriminator_field=payload["discriminator_field"],
                        discriminator_value=payload["discriminator_value"],
                        class_key=payload["class_key"],
                        confidence=payload.get("confidence"),
                        provenance=provenance,
                        evidence=evidence,
                        proposed_by="system:retier_open_proposals",
                    )
                else:
                    table = "field_bindings"
                    bid = await publish_field_binding(
                        conn,
                        release,
                        asset_id=r["asset_id"],
                        class_key=payload.get("class_key"),
                        canonical_field=payload["canonical_field"],
                        source_path=payload["source_path"],
                        value_format=payload.get("value_format"),
                        observed_type=payload.get("observed_type"),
                        coverage_ratio=payload.get("coverage_ratio"),
                        confidence=payload.get("confidence"),
                        provenance=provenance,
                        evidence=evidence,
                        proposed_by="system:retier_open_proposals",
                    )
                if bid is None:
                    # A published truth for the same fact appeared meanwhile —
                    # leave the proposal open for a human rather than guess.
                    summary["skipped_conflict"] += 1
                    continue
                await conn.execute(
                    """
                    UPDATE ontology.change_proposals
                       SET status = 'auto_published', risk_tier = 'auto_publishable',
                           review_lane = 'auto_published', target_table = $2,
                           target_id = $3::uuid, resolved_at = now(),
                           resolved_by = 'system:retier_open_proposals'
                     WHERE proposal_id = $1
                    """,
                    r["proposal_id"],
                    table,
                    bid,
                )
                summary["published"] += 1
            summary["release_id"] = release.release_id

    log.info("policy re-tier complete", extra={k: v for k, v in summary.items() if k != "by_asset"})
    return summary


def _ts(v: Any) -> datetime | None:
    """Events carrying timestamps as JSON arrive as ISO strings, but asyncpg
    wants datetime objects for a timestamptz parameter (a ::timestamptz cast
    in the SQL does not change what the driver expects). Naive → UTC."""
    if v is None or isinstance(v, datetime):
        return v
    text = str(v).strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    dt = datetime.fromisoformat(text)
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


async def inspect_proposals(event: dict[str, Any]) -> dict[str, Any]:
    """Read-only: the state of these proposals and of the bindings they touch.

    Select by `proposal_ids`, or by `resolved_since` (ISO timestamp) with an
    optional `resolved_by`. For each proposal: the row itself, its target
    binding's status when it has one, and — for a target-less binding
    proposal — the published binding of the same fact, if any. Writes nothing.
    """
    ids = [str(i) for i in (event.get("proposal_ids") or [])]
    since = _ts(event.get("resolved_since"))
    by = event.get("resolved_by")
    if not ids and not since:
        raise ValueError("inspect_proposals needs proposal_ids or resolved_since")
    rows = await fetch(
        """
        SELECT cp.proposal_id, cp.proposal_type, cp.asset_id, cp.status, cp.review_lane,
               cp.target_table, cp.target_id, cp.payload, cp.confidence,
               cp.created_at, cp.resolved_at, cp.resolved_by
          FROM ontology.change_proposals cp
         WHERE cp.proposal_id = ANY($1::uuid[])
            OR ($2::timestamptz IS NOT NULL AND cp.resolved_at >= $2::timestamptz
                AND ($3::text IS NULL OR cp.resolved_by = $3))
      ORDER BY cp.resolved_at NULLS LAST, cp.created_at
         LIMIT 500
        """,
        ids,
        since,
        by,
    )
    out: list[dict[str, Any]] = []
    for r in rows:
        payload = json.loads(r["payload"]) if isinstance(r["payload"], str) else (r["payload"] or {})
        item: dict[str, Any] = {
            k: (str(r[k]) if r[k] is not None else None)
            for k in (
                "proposal_id",
                "proposal_type",
                "asset_id",
                "status",
                "review_lane",
                "target_table",
                "target_id",
                "created_at",
                "resolved_at",
                "resolved_by",
            )
        }
        item["confidence"] = r["confidence"]
        item["fact"] = {
            k: payload.get(k)
            for k in (
                "discriminator_field",
                "discriminator_value",
                "class_key",
                "canonical_field",
                "source_path",
            )
            if payload.get(k) is not None
        }
        table = r["target_table"] or ("event_bindings" if "event" in r["proposal_type"] else "field_bindings")
        if r["target_id"] is not None:
            item["target"] = await _binding_brief(table, "binding_id = $1", r["target_id"])
        elif r["proposal_type"] == "new_event_binding":
            item["published_same_fact"] = await _binding_brief(
                "event_bindings",
                "asset_id = $1 AND discriminator_field = $2 AND discriminator_value = $3 "
                "AND status = 'published'",
                r["asset_id"],
                payload.get("discriminator_field"),
                payload.get("discriminator_value"),
            )
        elif r["proposal_type"] == "new_field_binding":
            item["published_same_fact"] = await _binding_brief(
                "field_bindings",
                "asset_id = $1 AND COALESCE(class_key, '') = COALESCE($2, '') "
                "AND canonical_field = $3 AND status = 'published'",
                r["asset_id"],
                payload.get("class_key"),
                payload.get("canonical_field"),
            )
        out.append(item)
    return {"count": len(out), "proposals": out}


async def _binding_brief(table: str, where: str, *args: Any) -> dict[str, Any] | None:
    cols = (
        "binding_id, status, class_key, provenance, confidence, reviewed_by, "
        "published_in_release, superseded_in_release, updated_at"
    )
    if table == "field_bindings":
        cols += ", canonical_field, source_path, value_format"
    else:
        cols += ", discriminator_field, discriminator_value"
    row = await fetchval(
        f"SELECT row_to_json(t) FROM (SELECT {cols} FROM ontology.{table} WHERE {where} LIMIT 1) t",  # noqa: S608
        *args,
    )
    return json.loads(row) if isinstance(row, str) else row


def _jsonish(v: Any) -> dict[str, Any]:
    return json.loads(v) if isinstance(v, str) else (v or {})


async def reopen_hollow_approvals(event: dict[str, Any]) -> dict[str, Any]:
    """Put back in front of the analyst the approvals that approved nothing.

    An Approve on a new-binding proposal whose fact was already published
    under a DIFFERENT mapping can stamp the proposal `approved` even though
    the published mapping blocks the publish: the row leaves the conflict
    lane, published truth does not change, and no audit row is written. This
    finds exactly those rows — approved, no target link, and the same fact is
    published today with a mapping that differs from the proposal's — and
    reopens them as pending_review in the conflict lane, recording why in
    validation_result.

    Left alone: approvals whose fact is published AS PROPOSED (they landed, or
    duplicated truth), facts with no published mapping at all (unknown, a
    human should look), concepts, and every verdict other than approve.

    Event keys: resolved_since (ISO timestamp, required), resolved_by
    (optional), proposal_ids (optional restriction), dry_run (default TRUE).
    """
    since = _ts(event.get("resolved_since"))
    if not since:
        raise ValueError("reopen_hollow_approvals needs resolved_since")
    by = event.get("resolved_by")
    ids = [str(i) for i in (event.get("proposal_ids") or [])]
    dry_run = bool(event.get("dry_run", True))
    rows = await fetch(
        """
        SELECT proposal_id, proposal_type, asset_id, payload, review_lane,
               resolved_at, resolved_by
          FROM ontology.change_proposals
         WHERE status = 'approved' AND target_id IS NULL
           AND proposal_type IN ('new_event_binding', 'new_field_binding')
           AND resolved_at >= $1::timestamptz
           AND ($2::text IS NULL OR resolved_by = $2)
           AND (cardinality($3::uuid[]) = 0 OR proposal_id = ANY($3::uuid[]))
      ORDER BY resolved_at
        """,
        since,
        by,
        ids,
    )
    reopened: list[dict[str, Any]] = []
    left: list[dict[str, Any]] = []
    for r in rows:
        payload = _jsonish(r["payload"])
        if r["proposal_type"] == "new_event_binding":
            existing = await fetchrow(
                """
                SELECT binding_id, class_key AS mapping FROM ontology.event_bindings
                 WHERE asset_id = $1 AND discriminator_field = $2
                   AND discriminator_value = $3 AND status = 'published'
                """,
                r["asset_id"],
                payload.get("discriminator_field"),
                payload.get("discriminator_value"),
            )
            proposed = payload.get("class_key")
        else:
            existing = await fetchrow(
                """
                SELECT binding_id, source_path AS mapping FROM ontology.field_bindings
                 WHERE asset_id = $1 AND COALESCE(class_key, '') = COALESCE($2, '')
                   AND canonical_field = $3 AND status = 'published'
                """,
                r["asset_id"],
                payload.get("class_key"),
                payload.get("canonical_field"),
            )
            proposed = payload.get("source_path")
        item = {
            "proposal_id": str(r["proposal_id"]),
            "type": r["proposal_type"],
            "asset_id": r["asset_id"],
            "proposed": proposed,
            "published": existing["mapping"] if existing else None,
            "previous_resolved_by": r["resolved_by"],
        }
        if existing is None:
            item["left_because"] = "no published mapping of this fact"
            left.append(item)
            continue
        if existing["mapping"] == proposed:
            item["left_because"] = "published as proposed"
            left.append(item)
            continue
        if not dry_run:
            await execute(
                """
                UPDATE ontology.change_proposals
                   SET status = 'pending_review', review_lane = 'conflict',
                       resolved_at = NULL, resolved_by = NULL,
                       validation_result = COALESCE(validation_result, '{}'::jsonb)
                           || jsonb_build_object('reopened', jsonb_build_object(
                                  'at', now(), 'reason', 'hollow_approval',
                                  'previous_status', 'approved',
                                  'previous_resolved_at', $2::timestamptz,
                                  'previous_resolved_by', $3::text,
                                  'blocked_by_binding', $4::text))
                 WHERE proposal_id = $1 AND status = 'approved'
                """,
                r["proposal_id"],
                r["resolved_at"],
                r["resolved_by"],
                str(existing["binding_id"]),
            )
        reopened.append(item)
    log.info(
        "hollow approvals reopen",
        extra={"dry_run": dry_run, "examined": len(rows), "reopened": len(reopened), "left": len(left)},
    )
    return {"dry_run": dry_run, "examined": len(rows), "reopened": reopened, "left": left}
