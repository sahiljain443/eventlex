"""Job runner — turns the action-keyed discovery modules into runnable jobs.

The discovery modules are written as independent actions (``census.run``, ``profiler.plan_profile``,
``profiler.profile_asset``, ``reverify.run`` ...) so any scheduler can drive them: a cron container,
a Kubernetes CronJob, a serverless state machine, or the CLI. ``run_action`` is the single entry
point; ``profile_job`` composes plan → N × profile_asset → finish with bounded concurrency.
"""

from __future__ import annotations

import asyncio
import importlib
import json
import os
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

from eventlex.llm import get_provider, set_usage_context
from eventlex.logging import get_logger

log = get_logger(__name__)


def json_default(o: Any) -> Any:
    if isinstance(o, UUID | Decimal):
        return str(o)
    if isinstance(o, datetime):
        return o.isoformat()
    if isinstance(o, set | frozenset | tuple):
        return list(o)
    return str(o)


def dumps(obj: Any, **kw: Any) -> str:
    return json.dumps(obj, default=json_default, **kw)


def _int_env(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, default))
    except ValueError:
        return default


async def profile_job(event: dict[str, Any] | None = None) -> dict[str, Any]:
    """plan_profile → profile_asset for every target (bounded concurrency) → finish_run."""
    from eventlex.discovery import profiler

    event = dict(event or {})
    plan = await profiler.plan_profile(event)
    targets = plan.get("targets") or []
    sem = asyncio.Semaphore(_int_env("EVENTLEX_PROFILE_CONCURRENCY", 3))
    results: list[dict[str, Any]] = []

    async def one(target: dict[str, Any]) -> None:
        async with sem:
            try:
                results.append(await profiler.profile_asset({**target, "run_id": plan.get("run_id")}))
            except Exception as e:  # noqa: BLE001 — one asset must not sink the run
                log.warning(
                    "profile_asset failed",
                    extra={"asset_id": target.get("asset_id"), "error": f"{type(e).__name__}: {e}"},
                )
                results.append({"asset_id": target.get("asset_id"), "error": f"{type(e).__name__}: {e}"})

    await asyncio.gather(*(one(t) for t in targets))
    finish = await profiler.finish_run({"run_id": plan.get("run_id"), "results": results})
    return {"plan": plan, "results": results, "finish": finish}


def _lazy(module: str, attr: str):
    def call(event: dict[str, Any] | None = None):
        mod = importlib.import_module(f"eventlex.discovery.{module}")
        return getattr(mod, attr)(event or {})

    return call


async def _resolve_proposals(event: dict[str, Any]) -> dict[str, Any]:
    from eventlex.core import resolve_proposals

    return await resolve_proposals(
        list(event.get("proposal_ids") or []), event["verdict"], event.get("resolved_by") or "cli"
    )


async def _sync_registry(event: dict[str, Any]) -> dict[str, Any]:
    from eventlex import db
    from eventlex.sources.scopes import sync_registry

    pool = await db.get_pool()
    async with pool.acquire() as conn:
        return await sync_registry(conn)


ACTIONS: dict[str, Any] = {
    "bootstrap": _lazy("mapping_import", "run"),
    "sync_registry": _sync_registry,
    "census": _lazy("census", "run"),
    "plan_profile": _lazy("profiler", "plan_profile"),
    "profile_asset": _lazy("profiler", "profile_asset"),
    "finish_run": _lazy("profiler", "finish_run"),
    "profile": profile_job,
    "reverify": _lazy("reverify", "run"),
    "feedback": _lazy("feedback", "run"),
    "knowledge_import": _lazy("knowledge", "run"),
    "resolve_proposals": _resolve_proposals,
    "backfill_auto_published_targets": _lazy("repairs", "backfill_auto_published_targets"),
    "retier_open_proposals": _lazy("repairs", "retier_open_proposals"),
    "inspect_proposals": _lazy("repairs", "inspect_proposals"),
    "reopen_hollow_approvals": _lazy("repairs", "reopen_hollow_approvals"),
    "backfill_plain_language": _lazy("plain_backfill", "run"),
}


async def run_action(name: str, event: dict[str, Any] | None = None) -> dict[str, Any]:
    """Run one named action, attach usage context, and flush the LLM usage sink afterwards."""
    if name not in ACTIONS:
        raise KeyError(f"unknown action {name!r}; known: {', '.join(sorted(ACTIONS))}")
    event = dict(event or {})
    event.setdefault("triggered_by", "on_demand")
    set_usage_context(action=name, triggered_by=event.get("triggered_by"))
    started = datetime.now(UTC)
    try:
        result = await ACTIONS[name](event)
    finally:
        try:
            await get_provider().sink.flush()
        except Exception as e:  # noqa: BLE001 — usage capture never fails a job
            log.warning("usage flush failed", extra={"error": f"{type(e).__name__}: {e}"})
    log.info(
        "action finished",
        extra={"action": name, "seconds": round((datetime.now(UTC) - started).total_seconds(), 2)},
    )
    return result if isinstance(result, dict) else {"result": result}
