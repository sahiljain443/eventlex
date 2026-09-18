"""Metadata-only inventory across every registered telemetry source.

Each adapter's ``census()`` call is metadata-tier by construction: no event bodies are pulled and
no model is invoked, so a full sweep of every reachable scope costs no more than the adapter's own
count query. Rows land in ``ontology.telemetry_assets`` as ``registry_status='discovered'`` with
``sensitivity='high'`` — nothing census finds is value-visible to a model until an administrator
downgrades it. An existing row's ``registry_status`` is never touched here (a 'disabled' or
'curated' asset stays that way); census only refreshes observed volume and discovery-run
bookkeeping.

``CENSUS_MAX_NEW_ASSETS_PER_RUN`` bounds how many brand-new assets a single run inserts. The
overflow is logged, never silently dropped, and picked up on the next run.
"""

from __future__ import annotations

import asyncio
import json
import os
from typing import Any

from eventlex.db import execute, fetchval
from eventlex.logging import get_logger
from eventlex.sources import CENSUS_WINDOW_H, Asset, get_adapter, registered

log = get_logger(__name__)


def _int_env(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, default))
    except ValueError:
        return default


CENSUS_MAX_NEW_ASSETS_PER_RUN = _int_env("EVENTLEX_CENSUS_MAX_NEW_ASSETS_PER_RUN", 50)


async def run(event: dict[str, Any] | None = None) -> dict[str, Any]:
    event = event or {}
    triggered_by = "on_demand" if event.get("triggered_by") == "on_demand" else "scheduled"
    run_id = await fetchval(
        "INSERT INTO ontology.discovery_runs (run_type, status, triggered_by) "
        "VALUES ('census', 'running', $1) RETURNING run_id",
        triggered_by,
    )
    window_h = int(event.get("window_h") or CENSUS_WINDOW_H)

    assets: list[Asset] = []
    errors: list[str] = []
    for source in registered():
        adapter = get_adapter(source)
        try:
            assets.extend(await asyncio.to_thread(adapter.census, window_h))
        except Exception as e:  # noqa: BLE001 — one source down must not sink the others
            errors.append(f"{source}: {type(e).__name__}: {e}")
            log.warning(
                "census source failed",
                extra={"census_source": source, "error": f"{type(e).__name__}: {e}"},
            )

    new_assets, refreshed, deferred = 0, 0, 0
    for i, asset in enumerate(assets):
        volume_per_hour = (asset.count / window_h) if asset.count is not None else None
        families = (asset.extra or {}).get("families")
        notes = json.dumps({"families": families}) if families else None
        inserted = await fetchval(
            """
            INSERT INTO ontology.telemetry_assets
                (asset_id, source, scope, registry_status, selector, family_key,
                 sensitivity, observed_volume_per_hour, profile_notes, last_discovery_run_id)
            VALUES ($1, $2, $3, 'discovered', $4, $5, 'high', $6,
                    COALESCE($7::jsonb, '{}'::jsonb), $8)
            ON CONFLICT (asset_id) DO NOTHING
            RETURNING 1
            """,
            asset.asset_id,
            asset.source,
            asset.scope,
            asset.selector,
            asset.family_key,
            volume_per_hour,
            notes,
            run_id,
        )
        if inserted:
            new_assets += 1
            if new_assets >= CENSUS_MAX_NEW_ASSETS_PER_RUN:
                deferred = len(assets) - i - 1
                log.warning(
                    "census new-asset cap reached; deferring remainder",
                    extra={"deferred": deferred},
                )
                break
        else:
            await execute(
                """
                UPDATE ontology.telemetry_assets
                   SET observed_volume_per_hour = $2,
                       profile_notes = profile_notes || COALESCE($3::jsonb, '{}'::jsonb),
                       last_discovery_run_id = $4,
                       updated_at = now()
                 WHERE asset_id = $1
                """,
                asset.asset_id,
                volume_per_hour,
                notes,
                run_id,
            )
            refreshed += 1

    await execute(
        "UPDATE ontology.discovery_runs SET status = $2, assets_touched = $3, "
        "error = $4, budget_used = $5::jsonb, finished_at = now() WHERE run_id = $1",
        run_id,
        "failed" if (errors and not assets) else "complete",
        new_assets + refreshed,
        "; ".join(errors) or None,
        json.dumps({"candidates": len(assets), "deferred": deferred}),
    )
    return {
        "run_id": str(run_id),
        "candidates": len(assets),
        "new_assets": new_assets,
        "refreshed": refreshed,
        "deferred": deferred,
        "errors": errors,
    }
