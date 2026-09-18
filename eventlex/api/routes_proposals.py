"""The proposal review docket, releases, analyst verdicts, and scheduled-job health."""

# ruff: noqa: B008 — Depends()/require_role() in argument defaults is FastAPI's dependency-
# injection idiom, not the mutable-default-argument bug B008 exists to catch.
from __future__ import annotations

import json
import os
from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request

from eventlex import db
from eventlex.api.audit import audit
from eventlex.api.auth import CurrentUser, require_role
from eventlex.core import resolve_proposals

router = APIRouter(tags=["ontology"])

# Statuses that mean "nobody has ruled on this yet" — the docket's population.
_OPEN_STATUSES = ("pending_review", "pending_validation", "auto_published")
_LANES = ("mapping", "concept", "conflict", "drift", "outcome", "auto_published", "failed_checks")


@router.get("/ontology/proposals")
async def list_proposals(
    status: str | None = Query("pending_review"),
    risk_tier: str | None = Query(None),
    lane: str | None = Query(None, description="review lane; implies open statuses"),
    user: CurrentUser = Depends(require_role("viewer")),
) -> list[dict[str, Any]]:
    """Proposals for the review docket. `lane=` selects one review lane across all OPEN statuses
    (the lane, not the status, is what an analyst triages by); without it the legacy status filter
    applies."""
    if lane is not None and lane not in _LANES:
        raise HTTPException(400, f"lane must be one of {', '.join(_LANES)}")
    rows = await db.fetch(
        """
        SELECT proposal_id, proposal_type, asset_id, target_table, target_id,
               payload, rationale, confidence, risk_tier, validation_result,
               status, review_lane, discovery_run_id, created_at, resolved_at, resolved_by
          FROM ontology.change_proposals
         WHERE (($3::text IS NOT NULL AND review_lane = $3 AND status = ANY($4::text[]))
                OR ($3::text IS NULL AND ($1::text IS NULL OR status = $1)))
           AND ($2::text IS NULL OR risk_tier = $2)
      ORDER BY created_at DESC
         LIMIT 500
        """,
        status,
        risk_tier,
        lane,
        list(_OPEN_STATUSES),
    )
    out = []
    for r in rows:
        d = dict(r)
        d["payload"] = json.loads(d["payload"]) if isinstance(d["payload"], str) else d["payload"]
        d["validation_result"] = (
            json.loads(d["validation_result"])
            if isinstance(d["validation_result"], str)
            else d["validation_result"]
        )
        out.append(d)
    return out


@router.get("/ontology/proposals/summary")
async def proposals_summary(user: CurrentUser = Depends(require_role("viewer"))) -> dict[str, Any]:
    """Open-proposal counts per review lane, plus the human-decision total (auto_published and
    failed_checks are informational, not awaiting a human)."""
    rows = await db.fetch(
        """
        SELECT review_lane, count(*) AS n
          FROM ontology.change_proposals
         WHERE status = ANY($1::text[])
      GROUP BY review_lane
        """,
        list(_OPEN_STATUSES),
    )
    lanes = {lane: 0 for lane in _LANES}
    for r in rows:
        lanes[r["review_lane"] or "mapping"] = int(r["n"])
    human = ("mapping", "concept", "conflict", "drift", "outcome")
    return {"lanes": lanes, "awaiting_review": sum(lanes[k] for k in human)}


@router.get("/ontology/releases")
async def list_releases(user: CurrentUser = Depends(require_role("viewer"))) -> list[dict[str, Any]]:
    rows = await db.fetch(
        """
        SELECT r.release_id, r.status, r.summary, r.published_by, r.created_at,
               (SELECT count(*) FROM ontology.event_bindings b
                 WHERE b.published_in_release = r.release_id
                    OR b.superseded_in_release = r.release_id)
             + (SELECT count(*) FROM ontology.field_bindings b
                 WHERE b.published_in_release = r.release_id
                    OR b.superseded_in_release = r.release_id) AS changes
          FROM ontology.releases r
      ORDER BY r.release_id DESC
         LIMIT 100
        """,
    )
    return [dict(r) for r in rows]


# ── verdicts ──────────────────────────────────────────────────────────────────

_VERDICT_AUDIT = {
    "approve": "ontology.proposal_approve",
    "reject": "ontology.proposal_reject",
    "keep": "ontology.proposal_keep",
    "retire": "ontology.proposal_retire",
}
# Skip reasons that mean the caller used the wrong verb, not that the state changed underneath
# them — 409 with the reason so the UI can explain.
_VERDICT_MISUSE = {
    "use keep/retire": "this is a drift/outcome flag — resolve it with keep or retire",
    "not a flag": "keep/retire apply only to drift/outcome flags — use approve or reject",
    "not open": "proposal is not open",
}


async def _verdict(proposal_id: str, verdict: str, request: Request, user: CurrentUser) -> dict[str, Any]:
    result = await resolve_proposals([proposal_id], verdict, user.email)
    if result["skipped"] and not result["applied"] and not result.get("closed"):
        skip = result["skipped"][0]
        reason = skip.get("reason") or ""
        if reason in _VERDICT_MISUSE:
            raise HTTPException(409, _VERDICT_MISUSE[reason])
        # A reject of a target-less new_* proposal legitimately applies nothing beyond closing it;
        # every other verdict that applied nothing and closed nothing is a conflict worth
        # surfacing — with the analyst-facing message when the shared layer worked out the cause
        # (e.g. a different published mapping of the same fact blocks this one).
        if verdict != "reject":
            raise HTTPException(409, skip.get("message") or f"not applied: {reason}")
    await audit(
        user, _VERDICT_AUDIT[verdict], "ontology_proposal", proposal_id, after=result, request=request
    )
    return result


@router.post("/ontology/proposals/{proposal_id}/approve")
async def approve_proposal(
    proposal_id: str, request: Request, user: CurrentUser = Depends(require_role("analyst"))
) -> dict[str, Any]:
    return await _verdict(proposal_id, "approve", request, user)


@router.post("/ontology/proposals/{proposal_id}/reject")
async def reject_proposal(
    proposal_id: str, request: Request, user: CurrentUser = Depends(require_role("analyst"))
) -> dict[str, Any]:
    return await _verdict(proposal_id, "reject", request, user)


@router.post("/ontology/proposals/{proposal_id}/keep")
async def keep_proposal(
    proposal_id: str, request: Request, user: CurrentUser = Depends(require_role("analyst"))
) -> dict[str, Any]:
    """Drift/outcome flag: keep the mapping. Records the judgment and resets the drift streak;
    confidence and provenance are untouched (keeping a mapping through a noisy week is not
    verification)."""
    return await _verdict(proposal_id, "keep", request, user)


@router.post("/ontology/proposals/{proposal_id}/retire")
async def retire_proposal(
    proposal_id: str, request: Request, user: CurrentUser = Depends(require_role("analyst"))
) -> dict[str, Any]:
    """Drift/outcome flag: retire (deprecate) the mapping; consumers that pinned it keep their
    drift banner until they re-pin."""
    return await _verdict(proposal_id, "retire", request, user)


# ── scheduled-job health ──────────────────────────────────────────────────────
#
# The ontology's scheduled jobs run externally (see eventlex.api.jobs); this surfaces "is the
# machine doing its job?" instead of offering manual triggers for that question. Overdue = no
# completed run within the schedule period plus slack. The schedule table itself is
# EVENTLEX_JOB_SCHEDULE_JSON-configurable so a deployment can describe its own cron.

_DEFAULT_JOBS: list[dict[str, Any]] = [
    {
        "run_type": "census",
        "label": "Source inventory",
        "schedule": "weekly",
        "period_hours": 24 * 7,
        "slack_hours": 24,
        "produces": "sources",
    },
    {
        "run_type": "profile",
        "label": "Profiling",
        "schedule": "nightly",
        "period_hours": 24,
        "slack_hours": 6,
        "produces": "proposals",
    },
    {
        "run_type": "reverify",
        "label": "Re-verification",
        "schedule": "nightly",
        "period_hours": 24,
        "slack_hours": 6,
        "produces": "flags",
    },
    {
        "run_type": "feedback",
        "label": "Outcome scoring",
        "schedule": "nightly",
        "period_hours": 24,
        "slack_hours": 6,
        "produces": "flags",
    },
]


def _job_schedule() -> list[dict[str, Any]]:
    raw = os.environ.get("EVENTLEX_JOB_SCHEDULE_JSON")
    if not raw:
        return _DEFAULT_JOBS
    try:
        parsed = json.loads(raw)
        if not isinstance(parsed, list) or not parsed:
            raise ValueError("must be a non-empty JSON array")
        return parsed
    except (ValueError, TypeError):
        return _DEFAULT_JOBS


def ontology_job_health(latest: dict[str, dict[str, Any]], now: datetime) -> list[dict[str, Any]]:
    """Pure: one health row per scheduled job from the latest discovery_runs row of each type (may
    be missing). state ∈ ok | running | failed | overdue | never."""
    out = []
    for job in _job_schedule():
        r = latest.get(job["run_type"])
        row = {
            **{k: job[k] for k in ("run_type", "label", "schedule", "produces")},
            "state": "never",
            "last_started_at": None,
            "last_finished_at": None,
            "assets_touched": 0,
            "proposals_created": 0,
            "error": None,
            "triggered_by": None,
        }
        if r:
            row.update(
                {
                    "last_started_at": r.get("started_at"),
                    "last_finished_at": r.get("finished_at"),
                    "assets_touched": int(r.get("assets_touched") or 0),
                    "proposals_created": int(r.get("proposals_created") or 0),
                    "error": r.get("error"),
                    "triggered_by": r.get("triggered_by"),
                }
            )
            started = r.get("started_at")
            age_h = (now - started).total_seconds() / 3600 if started else None
            if r.get("status") == "running":
                row["state"] = "running" if (age_h is not None and age_h < 6) else "failed"
            elif r.get("status") == "failed":
                row["state"] = "failed"
            elif age_h is not None and age_h > job["period_hours"] + job["slack_hours"]:
                row["state"] = "overdue"
            else:
                row["state"] = "ok"
        out.append(row)
    return out


@router.get("/ontology/status")
async def status(user: CurrentUser = Depends(require_role("viewer"))) -> dict[str, Any]:
    """Health of the ontology's scheduled jobs — the automation strip on the ontology page. Latest
    run per type, plus overdue detection."""
    rows = await db.fetch(
        """
        SELECT DISTINCT ON (run_type) run_type, status, started_at, finished_at,
               assets_touched, proposals_created, error, triggered_by
          FROM ontology.discovery_runs
         WHERE run_type IN ('census', 'profile', 'reverify', 'feedback')
      ORDER BY run_type, started_at DESC
        """,
    )
    latest = {r["run_type"]: dict(r) for r in rows}
    return {"jobs": ontology_job_health(latest, datetime.now(UTC))}
