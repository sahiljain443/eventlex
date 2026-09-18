"""One-off / repeatable backfill of `payload.plain` on review-queue items.

Deterministic for drift / outcome flags (rebuilt from their own payloads);
one bounded LLM call per batch for discovery-proposed mappings and concepts.
Idempotent: only rows whose payload lacks a valid `plain` block are touched.

Invoke: {"action": "backfill_plain_language", "limit": 200}
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

from eventlex import plain
from eventlex.db import execute, fetch
from eventlex.llm import LLMProvider, get_provider, set_usage_context
from eventlex.logging import get_logger

log = get_logger(__name__)

OPEN_STATUSES = ("pending_review", "pending_validation", "auto_published")
LLM_TYPES = (
    "new_event_binding",
    "update_event_binding",
    "new_field_binding",
    "update_field_binding",
    "new_event_class",
)
BATCH = 12


def deterministic_plain(row: dict[str, Any]) -> dict[str, str] | None:
    p = row.get("payload") or {}
    t = row.get("proposal_type")
    if t == "reverify_drift":
        streak = int(p.get("drift_streak") or 1)
        if p.get("canonical_field"):
            return plain.drift_field_plain(
                canonical_field=p["canonical_field"],
                source_path=p.get("source_path") or "?",
                measured=float(p.get("measured_coverage") or 0.0),
                expected=(
                    float(p["expected_coverage"])
                    if p.get("expected_coverage") is not None
                    else (float(p["stored_coverage"]) if p.get("stored_coverage") is not None else None)
                ),
                basis=str(
                    p.get("expected_basis")
                    or ("baseline" if p.get("stored_coverage") is not None else "none")
                ),
                weekday=str(p.get("weekday") or "the last check"),
                denominator=int(p.get("denominator") or 0),
                streak=streak,
                consumers_pinned=p.get("consumers_pinned"),
            )
        return plain.drift_event_plain(
            discriminator_value=str(p.get("discriminator_value") or "?"),
            class_key=str(p.get("class_key") or "?"),
            window_h=168,
            streak=streak,
            consumers_pinned=p.get("consumers_pinned"),
        )
    if t == "outcome_low":
        return plain.outcome_plain(
            consumers_using=int(p.get("consumers_using") or 0),
            total_runs=int(p.get("total_runs") or 0),
            window_days=int(p.get("window_days") or 14),
        )
    return None


async def _store(proposal_id: Any, block: dict[str, str]) -> None:
    await execute(
        "UPDATE ontology.change_proposals SET payload = payload || jsonb_build_object('plain', $2::jsonb) "
        "WHERE proposal_id = $1",
        proposal_id,
        json.dumps(block),
    )


async def recheck(limit: int) -> dict[str, Any]:
    """Re-apply normalize_plain to existing blocks (no LLM) — e.g. after a rule
    change to what a category's plain-language rewrite should say."""
    rows = [
        dict(r)
        for r in await fetch(
            """
            SELECT proposal_id, proposal_type, payload FROM ontology.change_proposals
             WHERE status = ANY($1::text[]) AND (payload->'plain') IS NOT NULL
             ORDER BY created_at DESC LIMIT $2
            """,
            list(OPEN_STATUSES),
            limit,
        )
    ]
    changed = 0
    for r in rows:
        payload = json.loads(r["payload"]) if isinstance(r["payload"], str) else r["payload"]
        block = payload.get("plain") or {}
        fixed = plain.normalize_plain(block, r["proposal_type"])
        if fixed != block:
            await _store(r["proposal_id"], fixed)
            changed += 1
    out = {"rechecked": len(rows), "changed": changed}
    log.info("plain-language recheck complete", extra=out)
    return out


async def run(event: dict[str, Any], *, provider: LLMProvider | None = None) -> dict[str, Any]:
    limit = int(event.get("limit") or 200)
    if event.get("recheck"):
        return await recheck(limit)
    rows = [
        dict(r)
        for r in await fetch(
            """
            SELECT proposal_id, proposal_type, asset_id, status, payload, rationale, validation_result
              FROM ontology.change_proposals
             WHERE status = ANY($1::text[])
               AND (payload->'plain') IS NULL
             ORDER BY created_at DESC
             LIMIT $2
            """,
            list(OPEN_STATUSES),
            limit,
        )
    ]
    for r in rows:
        for k in ("payload", "validation_result"):
            if isinstance(r.get(k), str):
                r[k] = json.loads(r[k])

    det = llm = skipped = 0
    llm_rows: list[dict[str, Any]] = []
    for r in rows:
        block = deterministic_plain(r)
        if block:
            await _store(r["proposal_id"], block)
            det += 1
        elif r["proposal_type"] in LLM_TYPES:
            llm_rows.append(r)
        else:
            skipped += 1

    if llm_rows:
        provider = provider or get_provider()
        set_usage_context(vertical="ontology", operation="plain_backfill")
        for batch in plain.chunk(llm_rows, BATCH):
            user = "Rewrite each of these review-queue items into plain-language fields.\n\n" + json.dumps(
                [plain.describe_for_backfill(r) for r in batch], indent=1, default=str
            )
            try:
                resp = await asyncio.to_thread(
                    provider.complete_tool,
                    system=plain.BACKFILL_SYSTEM_PROMPT,
                    user=user,
                    tool=plain.EMIT_PLAIN_TOOL,
                    max_tokens=6000,
                    operation="plain_backfill",
                )
                items = resp.get("items")
            except Exception as e:  # noqa: BLE001 — one batch failing must not sink the rest
                log.warning("plain backfill batch failed", extra={"error": f"{type(e).__name__}: {e}"})
                skipped += len(batch)
                continue
            merged = plain.merge_llm_plain(batch, items)
            for r in batch:
                block = merged.get(str(r["proposal_id"]))
                if block:
                    await _store(r["proposal_id"], block)
                    llm += 1
                else:
                    skipped += 1

    out = {"examined": len(rows), "deterministic": det, "llm": llm, "skipped": skipped}
    log.info("plain-language backfill complete", extra=out)
    return out
