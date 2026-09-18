"""On-demand discovery runs (see eventlex.api.jobs for the production-scheduling note)."""

# ruff: noqa: B008 — Depends()/require_role() in argument defaults is FastAPI's dependency-
# injection idiom, not the mutable-default-argument bug B008 exists to catch.
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request

from eventlex.api import jobs
from eventlex.api.audit import audit
from eventlex.api.auth import CurrentUser, require_role
from eventlex.api.schemas import DiscoveryRunRequest

router = APIRouter(tags=["ontology"])


@router.post("/ontology/discovery/run", status_code=202)
async def discovery_run(
    payload: DiscoveryRunRequest,
    request: Request,
    user: CurrentUser = Depends(require_role("admin")),
) -> dict[str, Any]:
    """Fire-and-forget a discovery action; it runs minutes-long in the background (an
    ``asyncio.Task``, tracked by :mod:`eventlex.api.jobs`) and its progress lands in
    ontology.discovery_runs the same as a scheduled run. Poll
    ``GET /ontology/discovery/jobs/{job_id}`` for this process's view of it."""
    kind = payload.kind or "census"
    if kind not in jobs.DISCOVERY_KINDS:
        raise HTTPException(400, f"kind must be one of {', '.join(jobs.DISCOVERY_KINDS)}")
    event: dict[str, Any] = dict(payload.extra or {})
    if kind == "profile_asset":
        if not payload.asset_id:
            raise HTTPException(400, "profile_asset requires asset_id")
        event["asset_id"] = payload.asset_id
    elif payload.asset_id:
        event["asset_id"] = payload.asset_id
    try:
        job = await jobs.start_job(kind, event, triggered_by="on_demand")
    except ValueError as e:
        raise HTTPException(400, str(e)) from e
    await audit(
        user,
        "ontology.discovery_run",
        "ontology",
        kind,
        after={"kind": kind, "event": event},
        request=request,
    )
    return job


@router.get("/ontology/discovery/jobs/{job_id}")
async def discovery_job_status(
    job_id: str, user: CurrentUser = Depends(require_role("viewer"))
) -> dict[str, Any]:
    job = await jobs.get_job(job_id)
    if job is None:
        raise HTTPException(404, "unknown job (this process has not seen it, or it has aged out)")
    return job
