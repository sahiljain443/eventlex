"""Outcome feedback — scores published bindings from how the consumers built on them actually
performed in production.

Confidence says "this mapping looked right when we measured the data"; ``outcome_score`` says "the
things built on it actually catch something real". The job joins ``ontology.binding_usage``
(written whenever a consumer pins the ontology) against each using consumer version's real-world
run history — via a pluggable :class:`~eventlex.discovery.outcomes.OutcomeSource` — and scores
every binding on a deterministic ladder:

  None  — not enough history yet (< MIN_RUNS runs across all consumer versions)
  0.25  — every run of every using consumer matched ZERO candidates: the classic "looked right,
          never matched" binding (or genuinely dormant behavior — which is what the analyst-gated
          outcome_low flag asks about)
  0.40  — consumers pull candidates but nothing downstream ever turns them into a finding
  0.50  — findings exist, all benign (noise)
  0.70  — non-benign findings exist
  0.90  — an analyst confirmed a true positive through it

A binding takes the MAX across its using consumer versions: one consumer confirming a real
detection through a mapping proves the mapping works, no matter how many other noisy consumers
also touch it. Scores only move bindings' outcome_score column (advisory) — the only queue effect
is an analyst-gated 'outcome_low' proposal when a binding bottoms out, the same approve-keeps /
reject-deprecates convention as reverify_drift, deduped to one open flag per binding.

Without an ``OutcomeSource`` configured (the default, :class:`~eventlex.discovery.outcomes.NullOutcomeSource`),
this job records that it ran and leaves every score untouched — there is no outcome history to
score from, so it must not invent one.
"""

from __future__ import annotations

import json
from typing import Any

from eventlex import plain
from eventlex.db import execute, fetch, fetchval
from eventlex.discovery.outcomes import NullOutcomeSource, OutcomeSource, outcome_source_from_env
from eventlex.logging import get_logger

log = get_logger(__name__)

WINDOW_DAYS = 14
MIN_RUNS = 5
LOW_WATER = 0.25


def outcome_score(
    *,
    runs: int,
    zero_candidate_runs: int,
    findings: int,
    non_benign: int,
    confirmed_tp: int,
) -> float | None:
    """The deterministic ladder — pure and unit-tested (drift-guard: change the module docstring's
    table and these rules together)."""
    if runs < MIN_RUNS:
        return None
    if zero_candidate_runs >= runs:
        return 0.25
    if findings == 0:
        return 0.40
    if confirmed_tp > 0:
        return 0.90
    if non_benign > 0:
        return 0.70
    return 0.50


async def _flag_outcome_low(
    *,
    table: str,
    binding_id: Any,
    asset_id: str | None,
    evidence: dict[str, Any],
    run_id: Any,
) -> bool:
    """One open outcome_low flag per binding (mirrors reverify._raise_drift)."""
    row = await fetchval(
        """
        INSERT INTO ontology.change_proposals
            (proposal_type, asset_id, target_table, target_id, payload, rationale,
             risk_tier, validation_result, status, discovery_run_id, review_lane)
        SELECT 'outcome_low', $1, $2, $3, $4::jsonb, $5,
               'analyst_gated', $4::jsonb, 'pending_review', $6::uuid, 'outcome'
        WHERE NOT EXISTS (
            SELECT 1 FROM ontology.change_proposals cp
            WHERE cp.target_id = $3
              AND cp.status IN ('pending_validation', 'validated', 'pending_review')
        )
        RETURNING 1
        """,
        asset_id,
        table,
        binding_id,
        json.dumps(evidence),
        (
            f"Every run of every consumer using this mapping matched zero candidates over the "
            f"last {WINDOW_DAYS} days ({evidence.get('consumers_using', '?')} consumer(s), "
            f"{evidence.get('total_runs', '?')} runs). Either the hunted behavior is genuinely "
            "dormant, or the mapping selects data that never matches reality. Keep the mapping if "
            "the behavior is expected to be rare; retire it if it selects data that never matches."
        ),
        run_id,
    )
    return bool(row)


async def run(event: dict[str, Any], *, source: OutcomeSource | None = None) -> dict[str, Any]:
    source = source or outcome_source_from_env()
    run_id = await fetchval(
        "INSERT INTO ontology.discovery_runs (run_type, status, triggered_by) "
        "VALUES ('feedback', 'running', $1) RETURNING run_id",
        "on_demand" if event.get("triggered_by") == "on_demand" else "scheduled",
    )
    usage = await fetch(
        """
        SELECT u.binding_table, u.binding_id, u.consumer_kind, u.consumer_id, u.consumer_version,
               CASE u.binding_table WHEN 'event_bindings'
                   THEN (SELECT b.asset_id FROM ontology.event_bindings b
                          WHERE b.binding_id = u.binding_id)
                   ELSE (SELECT b.asset_id FROM ontology.field_bindings b
                          WHERE b.binding_id = u.binding_id)
               END AS asset_id
          FROM (SELECT DISTINCT binding_table, binding_id, consumer_kind, consumer_id, consumer_version
                  FROM ontology.binding_usage) u
        """,
    )

    # Consumer stats once per distinct (kind, id, version), not per (binding, consumer) pair.
    stats_by_consumer: dict[tuple[str, str, str | None], Any] = {}
    for r in usage:
        key = (r["consumer_kind"], r["consumer_id"], r["consumer_version"])
        if key not in stats_by_consumer:
            stats_by_consumer[key] = await source.stats(*key, WINDOW_DAYS)

    per_binding: dict[tuple[str, Any], dict[str, Any]] = {}
    for r in usage:
        key = (r["consumer_kind"], r["consumer_id"], r["consumer_version"])
        s = stats_by_consumer[key]
        score = (
            outcome_score(
                runs=s.runs,
                zero_candidate_runs=s.zero_candidate_runs,
                findings=s.findings,
                non_benign=s.non_benign,
                confirmed_tp=s.confirmed_tp,
            )
            if s is not None
            else None
        )
        bkey = (r["binding_table"], r["binding_id"])
        agg = per_binding.setdefault(
            bkey, {"asset_id": r["asset_id"], "score": None, "consumers_using": 0, "total_runs": 0}
        )
        agg["consumers_using"] += 1
        agg["total_runs"] += s.runs if s is not None else 0
        if score is not None and (agg["score"] is None or score > agg["score"]):
            agg["score"] = score

    scored = flagged = 0
    for (table, binding_id), agg in per_binding.items():
        if agg["score"] is None:
            continue  # insufficient history — leave outcome_score untouched
        updated = await fetchval(
            f"""
            UPDATE ontology.{table}
               SET outcome_score = $2, updated_at = now()
             WHERE binding_id = $1 AND status = 'published'
               AND outcome_score IS DISTINCT FROM $2
            RETURNING 1
            """,  # noqa: S608 — table is one of ontology.{event,field}_bindings, never user input
            binding_id,
            agg["score"],
        )
        if updated:
            scored += 1
        if agg["score"] <= LOW_WATER:
            raised = await _flag_outcome_low(
                table=table,
                binding_id=binding_id,
                asset_id=agg["asset_id"],
                evidence={
                    "outcome_score": agg["score"],
                    "consumers_using": agg["consumers_using"],
                    "total_runs": agg["total_runs"],
                    "window_days": WINDOW_DAYS,
                    "run_id": str(run_id),
                    "plain": plain.outcome_plain(
                        consumers_using=agg["consumers_using"],
                        total_runs=agg["total_runs"],
                        window_days=WINDOW_DAYS,
                    ),
                },
                run_id=run_id,
            )
            if raised:
                flagged += 1

    await execute(
        "UPDATE ontology.discovery_runs SET status = 'complete', assets_touched = $2, "
        "proposals_created = $3, finished_at = now() WHERE run_id = $1",
        run_id,
        len(per_binding),
        flagged,
    )
    summary: dict[str, Any] = {
        "run_id": str(run_id),
        "bindings_seen": len(per_binding),
        "scores_updated": scored,
        "outcome_low_flagged": flagged,
        "consumers_examined": len(stats_by_consumer),
    }
    if isinstance(source, NullOutcomeSource):
        summary["note"] = (
            "no outcome source configured (EVENTLEX_OUTCOME_SOURCE unset or 'null'); "
            "every binding left unscored"
        )
    log.info("ontology outcome feedback complete", extra=summary)
    return summary
