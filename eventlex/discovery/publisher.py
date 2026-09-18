"""Tiered auto-publish — the deterministic decision table.

DETERMINISTIC CODE, never the LLM, assigns ``risk_tier``. The table it applies
is governed by ``eventlex.core.AUTO_PUBLISH_POLICY`` (see
``eventlex/core/vocab.py`` for the three policies and their consequences):

  structural       (default) confidence must clear AUTO_PUBLISH_CONFIDENCE_FLOOR
                   AND every structural gate below must pass. A binding that
                   fails any one of them waits for a human even at 0.99
                   confidence:
                     - it is the FIRST binding of its class on the asset
                       (event bindings) or the asset's first published field
                       binding at all (field bindings)
                     - an event binding's discriminator field has never been
                       published on this asset before
                     - a field binding names a canonical field in
                       IDENTITY_FIELDS — the join keys every consumer depends on
                     - a field binding's measured coverage is below
                       AUTO_PUBLISH_FIELD_COVERAGE_FLOOR (or was never measured)

  confidence_only  confidence alone decides once the evidence gates below
                   pass; none of the structural gates apply. Reviewability of
                   the auto_published lane becomes the primary control on this
                   path, so a proposal-to-binding link matters more than under
                   the default policy.

  none             nothing publishes without a human, regardless of
                   confidence or evidence.

Two gates hold under EVERY policy, because they are not about caution, they
are about what the score can and cannot mean:

  - failed or INCONCLUSIVE validation never publishes. Confidence describes
    how reliable the SOURCE is; the live probe describes whether the fact
    exists in the deployment's OWN data, and only the probe can say a binding
    will ever match an event.
  - a proposal that CONFLICTS with an already-published row never publishes —
    a competing truth needs a human, and the partial unique index blocks it
    structurally anyway.

And only BINDING proposals (``new_event_binding`` / ``new_field_binding``)
take part in auto-publish at all: a new concept, an identity link, an edit to
existing published truth, and drift/outcome flags are a different kind of
decision and always wait for a human.

Auto-published rows stay fully reviewable and revertible: the publisher links
the proposal to the binding it created, so an analyst can deprecate it later
through the normal reject flow. That reviewability is the PRIMARY control on
the confidence_only and structural-bypass paths, so the auto_published review
lane matters as much as the gated ones.
"""

from __future__ import annotations

import json
from typing import Any

from eventlex.core import (
    AUTO_PUBLISH_CONFIDENCE_FLOOR,
    AUTO_PUBLISH_FIELD_COVERAGE_FLOOR,
    AUTO_PUBLISH_POLICY,
    IDENTITY_FIELDS,
    ReleaseHandle,
    normalize_value_format,
    publish_event_binding,
    publish_field_binding,
)
from eventlex.db import fetch, get_pool
from eventlex.logging import get_logger

log = get_logger(__name__)

# Review lanes — deterministic, drift-guard tested. The lane decides WHERE a
# proposal surfaces and what status it starts in; risk_tier decides whether it
# may publish without a human. They are independent axes.
#
#   auto_published  published by tier policy; reviewable after the fact
#   concept         new event class — a human decision, never a data check
#   conflict        differs from a published mapping — a human decision
#   mapping         grounded proposal awaiting a human (incl. un-probed ones)
#   drift           reverification raised a drift flag (keep / retire)
#   outcome         feedback raised an outcome_low flag (keep / retire)
#   failed_checks   NOT grounded in samples or ZERO live matches — the only
#                   things that genuinely failed a data check
LANES = ("mapping", "concept", "conflict", "drift", "outcome", "auto_published", "failed_checks")
HUMAN_LANES = ("mapping", "concept", "conflict", "drift", "outcome")


def review_lane(proposal_type: str, validation: dict[str, Any] | None, auto: bool) -> str:
    """Pure lane assignment."""
    if auto:
        return "auto_published"
    if proposal_type == "new_event_class":
        return "concept"
    if proposal_type == "reverify_drift":
        return "drift"
    if proposal_type == "outcome_low":
        return "outcome"
    v = validation or {}
    if v.get("conflicts"):
        return "conflict"
    checks = v.get("checks") or {}
    if checks.get("grounded") is False or checks.get("live") is False:
        return "failed_checks"
    return "mapping"


def status_for_lane(lane: str) -> str:
    if lane == "auto_published":
        return "auto_published"
    if lane == "failed_checks":
        return "pending_validation"
    return "pending_review"


def risk_tier(
    proposal_type: str,
    payload: dict[str, Any],
    *,
    asset_published_event_classes: set[str],
    asset_published_disc_fields: set[str],
    asset_has_published_fields: bool,
    conflicts: bool,
    validation_passed: bool,
) -> str:
    """Pure decision-table evaluation — see the module docstring for the policy.

    The asset-state arguments are retained even under policies that do not
    read them: they are what any future re-tightening would key on, every
    caller already computes them, and dropping them would turn reinstating a
    structural gate into a signature change across the codebase.
    """
    if AUTO_PUBLISH_POLICY == "none":
        return "analyst_gated"

    # Evidence gates first. These hold no matter how confident the source is —
    # an unverified or contested fact does not publish.
    if not validation_passed or conflicts:
        return "analyst_gated"

    # Only BINDINGS take part in confidence-based auto-publish. A new concept, an
    # identity link, an edit to existing published truth, or a drift/outcome flag
    # is a different kind of decision and stays with a human.
    if proposal_type not in ("new_event_binding", "new_field_binding"):
        return "analyst_gated"

    # STRICTLY greater: exactly the floor value stays gated.
    confidence = float(payload.get("confidence") or 0)
    if confidence <= AUTO_PUBLISH_CONFIDENCE_FLOOR:
        return "analyst_gated"

    if AUTO_PUBLISH_POLICY == "confidence_only":
        return "auto_publishable"

    # structural (default): confidence alone is not enough — every structural
    # gate below must also pass.
    if proposal_type == "new_event_binding":
        if payload.get("class_key") not in asset_published_event_classes:
            return "analyst_gated"
        if payload.get("discriminator_field") not in asset_published_disc_fields:
            return "analyst_gated"
    else:  # new_field_binding
        if not asset_has_published_fields:
            return "analyst_gated"
        if payload.get("canonical_field") in IDENTITY_FIELDS:
            return "analyst_gated"
        coverage = payload.get("coverage_ratio")
        if coverage is None or coverage < AUTO_PUBLISH_FIELD_COVERAGE_FLOOR:
            return "analyst_gated"
    return "auto_publishable"


async def _asset_published_state(asset_id: str) -> tuple[set[str], set[str], bool]:
    rows = await fetch(
        "SELECT DISTINCT class_key, discriminator_field FROM ontology.event_bindings "
        "WHERE asset_id = $1 AND status = 'published'",
        asset_id,
    )
    has_fields = bool(
        await fetch(
            "SELECT 1 FROM ontology.field_bindings WHERE asset_id = $1 AND status = 'published' LIMIT 1",
            asset_id,
        )
    )
    return (
        {r["class_key"] for r in rows},
        {r["discriminator_field"] for r in rows},
        has_fields,
    )


async def write_and_publish(
    asset_id: str,
    proposals: list[dict[str, Any]],
    run_id: str | None,
    *,
    provenance: str = "discovery_llm",
    origin: str = "discovery",
    release_summary: str | None = None,
    proposed_by: str = "discovery_llm",
) -> dict[str, Any]:
    """Persist validated/annotated proposals, auto-publish the eligible tier.

    Each proposal dict carries: proposal_type, payload, rationale, confidence,
    validation {passed, conflicts, checks}, dedupe {already_published,
    open_proposal}. Deduped ones are dropped (counted), the rest are inserted
    with their computed risk_tier and either auto-published or queued.
    """
    published_classes, published_disc_fields, has_fields = await _asset_published_state(asset_id)
    auto_published, queued, dropped = 0, 0, 0

    pool = await get_pool()
    async with pool.acquire() as conn:
        async with conn.transaction():
            release = ReleaseHandle(
                conn, release_summary or f"discovery auto-publish: {asset_id}", proposed_by
            )
            for p in proposals:
                dedupe = p.get("dedupe") or {}
                if dedupe.get("already_published") or dedupe.get("open_proposal"):
                    dropped += 1
                    continue
                validation = p.get("validation") or {}
                payload = p["payload"]
                if p["proposal_type"] == "new_field_binding" and payload.get("value_format"):
                    fmt = normalize_value_format(payload["value_format"])
                    if fmt != payload["value_format"]:
                        payload = {
                            **payload,
                            "value_format_raw": payload["value_format"],
                            "value_format": fmt,
                        }
                tier = risk_tier(
                    p["proposal_type"],
                    payload,
                    asset_published_event_classes=published_classes,
                    asset_published_disc_fields=published_disc_fields,
                    asset_has_published_fields=has_fields,
                    conflicts=bool(validation.get("conflicts")),
                    validation_passed=bool(validation.get("passed")),
                )
                # Auto tier: publish FIRST so the proposal row can carry the
                # created binding's id — that target link is what lets an
                # analyst later revert the auto-publish via the normal
                # approve/reject flow.
                binding_id: str | None = None
                target_table: str | None = None
                if tier == "auto_publishable":
                    evidence = {
                        "origin": origin,
                        "discovery_run_id": run_id,
                        "validation": validation.get("checks"),
                    }
                    # A cited import carries its citation and any analyst-facing
                    # read warning onto the binding itself, so a consumer and
                    # the asset page can show WHY the ontology believes this.
                    for key in ("refs", "measured"):
                        if payload.get(key):
                            evidence[key] = payload[key]
                    if payload.get("caveat"):
                        evidence["caveat"] = payload["caveat"]
                    if p["proposal_type"] == "new_event_binding":
                        target_table = "event_bindings"
                        binding_id = await publish_event_binding(
                            conn,
                            release,
                            asset_id=asset_id,
                            discriminator_field=payload["discriminator_field"],
                            discriminator_value=payload["discriminator_value"],
                            class_key=payload["class_key"],
                            confidence=payload.get("confidence"),
                            provenance=provenance,
                            evidence=evidence,
                            proposed_by=proposed_by,
                        )
                    else:
                        target_table = "field_bindings"
                        binding_id = await publish_field_binding(
                            conn,
                            release,
                            asset_id=asset_id,
                            class_key=payload.get("class_key"),
                            canonical_field=payload["canonical_field"],
                            source_path=payload["source_path"],
                            value_format=payload.get("value_format"),
                            observed_type=payload.get("observed_type"),
                            coverage_ratio=payload.get("coverage_ratio"),
                            confidence=payload.get("confidence"),
                            provenance=provenance,
                            evidence=evidence,
                            proposed_by=proposed_by,
                        )
                    if binding_id is None:
                        dropped += 1  # published truth appeared concurrently
                        continue

                auto = binding_id is not None
                lane = review_lane(p["proposal_type"], validation, auto)
                status = status_for_lane(lane)
                # The payload remembers where the fact came from, so an analyst's later approval
                # publishes it under the same provenance instead of the discovery default.
                payload = {**payload, "provenance": provenance, "origin": origin}
                await conn.execute(
                    """
                    INSERT INTO ontology.change_proposals
                        (proposal_type, asset_id, target_table, target_id, payload,
                         rationale, confidence, risk_tier, validation_result, status,
                         discovery_run_id, resolved_at, resolved_by, review_lane)
                    VALUES ($1, $2, $3, $4::uuid, $5::jsonb, $6, $7, $8, $9::jsonb, $10,
                            $11::uuid,
                            CASE WHEN $10 = 'auto_published' THEN now() END,
                            CASE WHEN $10 = 'auto_published' THEN 'system:auto_publish' END,
                            $12)
                    """,
                    p["proposal_type"],
                    asset_id,
                    target_table if auto else None,
                    binding_id,
                    json.dumps(payload),
                    p.get("rationale") or "",
                    payload.get("confidence"),
                    tier,
                    json.dumps(validation),
                    status,
                    run_id,
                    lane,
                )
                if auto:
                    auto_published += 1
                    if p["proposal_type"] == "new_event_binding":
                        published_classes.add(payload["class_key"])
                        published_disc_fields.add(payload["discriminator_field"])
                else:
                    queued += 1

    return {
        "auto_published": auto_published,
        "queued_for_review": queued,
        "dropped_duplicates": dropped,
        "release_id": release.release_id,
    }
