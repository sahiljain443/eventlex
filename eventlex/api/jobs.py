"""In-process job registry backing ``POST /ontology/discovery/run``.

Production deployments schedule discovery externally — a cron container, a Kubernetes CronJob, or
whatever scheduled-task mechanism the deployment already runs, invoking ``eventlex discovery
<action>`` (see :mod:`eventlex.cli`). This module exists for the on-demand case: an operator or the
admin UI kicking off census / profile / reverify / feedback / knowledge_import between schedules,
or profiling one asset right now. It is NOT the scheduling mechanism and keeps no state that
survives a process restart — jobs live only in this process's memory, capped at the last
:data:`MAX_JOBS`.

``start_job`` fires the action as a background ``asyncio.Task`` and returns immediately; poll
``get_job`` for its outcome.
"""

from __future__ import annotations

import asyncio
import os
import uuid
from collections import OrderedDict
from datetime import UTC, datetime
from typing import Any

from eventlex.logging import get_logger

log = get_logger(__name__)

MAX_JOBS = 100

# Discovery actions this endpoint may launch. A deliberately narrower list than
# eventlex.discovery.runner.ACTIONS — repair/maintenance actions and resolve_proposals are not
# on-demand discovery and stay off this surface (proposals resolve through the dedicated verdict
# routes, which audit the resolving analyst).
DISCOVERY_KINDS: tuple[str, ...] = (
    "census",
    "profile",
    "profile_asset",
    "reverify",
    "feedback",
    "knowledge_import",
)

_jobs: OrderedDict[str, dict[str, Any]] = OrderedDict()
_lock = asyncio.Lock()


def _now() -> str:
    return datetime.now(UTC).isoformat()


async def _record(job_id: str, **fields: Any) -> None:
    async with _lock:
        job = _jobs.setdefault(job_id, {"job_id": job_id})
        job.update(fields)
        while len(_jobs) > MAX_JOBS:
            _jobs.popitem(last=False)


async def _run(job_id: str, kind: str, event: dict[str, Any]) -> None:
    from eventlex.discovery.runner import run_action
    from eventlex.sources import configure_from_env, registered

    try:
        if not registered() and os.environ.get("EVENTLEX_SOURCES"):
            configure_from_env()
        result = await run_action(kind, event)
        await _record(job_id, status="complete", result=result, finished_at=_now())
    except Exception as e:  # noqa: BLE001 — the job's own record carries its failure
        log.warning("discovery job failed", extra={"action": kind, "error": f"{type(e).__name__}: {e}"})
        await _record(job_id, status="failed", error=f"{type(e).__name__}: {e}", finished_at=_now())


async def start_job(kind: str, event: dict[str, Any], *, triggered_by: str) -> dict[str, Any]:
    """Validate ``kind``, register a running job, and fire it as a background task. Returns the
    202 body: ``{job_id, action, status}``."""
    if kind not in DISCOVERY_KINDS:
        raise ValueError(f"kind must be one of {', '.join(DISCOVERY_KINDS)}")
    job_id = str(uuid.uuid4())
    event = dict(event)
    event.setdefault("triggered_by", triggered_by)
    await _record(
        job_id,
        action=kind,
        status="running",
        triggered_by=triggered_by,
        event=event,
        result=None,
        error=None,
        started_at=_now(),
        finished_at=None,
    )
    asyncio.create_task(_run(job_id, kind, event))  # noqa: RUF006 — fire-and-forget by design; polled via get_job
    return {"job_id": job_id, "action": kind, "status": "running"}


async def get_job(job_id: str) -> dict[str, Any] | None:
    async with _lock:
        job = _jobs.get(job_id)
        return dict(job) if job is not None else None
