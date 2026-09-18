"""Measurement history I/O for re-verification.

Thin, explicit SQL around ``ontology.binding_measurements`` /
``ontology.asset_measurements`` plus the per-binding drift streak and the
asset "suspect mode" flag. All arithmetic lives in ``eventlex.drift``; this
module only reads and writes rows, so the caller that drives re-verification
reads as a plain procedure.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

from eventlex.core.vocab import check_binding_table
from eventlex.db import execute, fetch, fetchrow, fetchval
from eventlex.drift import SUSPECT_DAYS, WEEKDAY_HISTORY_WEEKS


def utc_weekday(now: datetime | None = None) -> int:
    return (now or datetime.now(UTC)).weekday()


async def record_binding_measurement(
    table: str,
    binding_id: Any,
    *,
    coverage: float | None,
    denominator: int,
    sample_method: str,
    run_id: Any,
) -> None:
    await execute(
        """
        INSERT INTO ontology.binding_measurements
            (binding_table, binding_id, weekday, coverage, denominator, sample_method, run_id)
        VALUES ($1, $2, $3, $4, $5, $6, $7::uuid)
        """,
        table,
        binding_id,
        utc_weekday(),
        coverage,
        denominator,
        sample_method,
        str(run_id) if run_id else None,
    )


async def binding_history(table: str, binding_id: Any) -> list[dict[str, Any]]:
    check_binding_table(table)
    """Newest-first [{weekday, value}] over the drift window (5 weeks)."""
    rows = await fetch(
        f"""
        SELECT weekday, coverage AS value
          FROM ontology.binding_measurements
         WHERE binding_table = $1 AND binding_id = $2
           AND coverage IS NOT NULL
           AND measured_at > now() - interval '{WEEKDAY_HISTORY_WEEKS * 7} days'
         ORDER BY measured_at DESC
         LIMIT 60
        """,
        table,
        binding_id,
    )
    return [{"weekday": int(r["weekday"]), "value": float(r["value"])} for r in rows]


async def record_asset_measurement(
    asset_id: str,
    *,
    volume_24h: int | None,
    sample_size: int,
    composition: dict[str, Any],
    run_id: Any,
) -> None:
    await execute(
        """
        INSERT INTO ontology.asset_measurements
            (asset_id, weekday, volume_24h, sample_size, composition, run_id)
        VALUES ($1, $2, $3, $4, $5::jsonb, $6::uuid)
        """,
        asset_id,
        utc_weekday(),
        volume_24h,
        sample_size,
        json.dumps(composition),
        str(run_id) if run_id else None,
    )


async def asset_volume_history(asset_id: str) -> list[dict[str, Any]]:
    rows = await fetch(
        f"""
        SELECT weekday, volume_24h AS value
          FROM ontology.asset_measurements
         WHERE asset_id = $1 AND volume_24h IS NOT NULL
           AND measured_at > now() - interval '{WEEKDAY_HISTORY_WEEKS * 7} days'
         ORDER BY measured_at DESC
         LIMIT 60
        """,
        asset_id,
    )
    return [{"weekday": int(r["weekday"]), "value": float(r["value"])} for r in rows]


async def previous_asset_composition(asset_id: str) -> dict[str, Any] | None:
    row = await fetchrow(
        """
        SELECT composition FROM ontology.asset_measurements
         WHERE asset_id = $1 AND composition <> '{}'::jsonb
         ORDER BY measured_at DESC LIMIT 1
        """,
        asset_id,
    )
    if row is None:
        return None
    comp = row["composition"]
    return json.loads(comp) if isinstance(comp, str) else comp


async def set_streak(table: str, binding_id: Any, streak: int) -> None:
    check_binding_table(table)
    await execute(
        f"UPDATE ontology.{table} SET drift_streak = $2 WHERE binding_id = $1",
        binding_id,
        int(streak),
    )


async def mark_suspect(asset_id: str) -> None:
    """Re-sweep the asset daily for SUSPECT_DAYS regardless of cadence."""
    await execute(
        f"""
        UPDATE ontology.telemetry_assets
           SET reverify_suspect_until = GREATEST(
                   COALESCE(reverify_suspect_until, now()),
                   now() + interval '{SUSPECT_DAYS} days'),
               updated_at = now()
         WHERE asset_id = $1
        """,
        asset_id,
    )


async def note_asset(asset_id: str, note: dict[str, Any]) -> None:
    """Merge human-facing notes into telemetry_assets.profile_notes."""
    await execute(
        """
        UPDATE ontology.telemetry_assets
           SET profile_notes = profile_notes || $2::jsonb, updated_at = now()
         WHERE asset_id = $1
        """,
        asset_id,
        json.dumps(note),
    )


async def clear_asset_note(asset_id: str, key: str) -> None:
    await execute(
        "UPDATE ontology.telemetry_assets SET profile_notes = profile_notes - $2, "
        "updated_at = now() WHERE asset_id = $1 AND profile_notes ? $2",
        asset_id,
        key,
    )


async def baseline_for(table: str, binding_id: Any) -> float | None:
    if table != "field_bindings":
        return None
    v = await fetchval(
        "SELECT baseline_coverage FROM ontology.field_bindings WHERE binding_id = $1",
        binding_id,
    )
    return float(v) if v is not None else None


async def set_baseline_if_missing(binding_id: Any, coverage: float) -> None:
    await execute(
        "UPDATE ontology.field_bindings SET baseline_coverage = $2 "
        "WHERE binding_id = $1 AND baseline_coverage IS NULL",
        binding_id,
        coverage,
    )
