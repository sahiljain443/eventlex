"""Profile pipeline — per-asset: sample -> analyze -> redact -> propose -> validate -> publish,
plus the planner that decides which assets receive that treatment on a given run.

Targeting order: a registry self-heal that makes sure every configured scope has an asset row,
identity-realm assets due for re-profiling, assets an operator or another process has explicitly
requested (``profile_requested_at``), then an explicit priority list. Each ``profile_asset``
invocation is self-contained — no cross-asset barrier — so a batch runner can run them
concurrently; one slow asset never blocks another's publish.

Shape families: a scope is not always one homogeneous event population. A source can multiplex
several event families under a single selector (Splunk's ``sourcetype`` is the canonical example),
and a single whole-scope discriminator gets the minority family wrong. An asset with a family key
is therefore profiled per family: each family gets its own discriminator and shape distribution,
and if the asset's published bindings name a discriminator that no sampled family carries (a rare
family starved out of the head sample by a much larger one), a targeted existence fetch guarantees
that family a seat in the profile. Sources with no family key stay a single family.
"""

from __future__ import annotations

import asyncio
import json
import os
from typing import Any

from eventlex import profiling, redactor
from eventlex.db import execute, fetch, fetchrow, fetchval, get_pool
from eventlex.discovery import validator
from eventlex.logging import get_logger
from eventlex.sources import STRATIFIED_BUCKETS, Asset, BaseAdapter, adapter_for

log = get_logger(__name__)


def _int_env(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, default))
    except ValueError:
        return default


SAMPLE_LIMIT = 300
MIN_SAMPLES_PER_SHAPE = 5
SHAPE_TOPUP_LIMIT = 20
MAX_SHAPE_TOPUPS = 8
PROFILE_MAX_ASSETS_PER_RUN = _int_env("EVENTLEX_PROFILE_MAX_ASSETS_PER_RUN", 8)
PRIORITY_PER_RUN = _int_env("EVENTLEX_PROFILE_PRIORITY_PER_RUN", 1)
REPROFILE_AFTER_DAYS = _int_env("EVENTLEX_REPROFILE_AFTER_DAYS", 7)
MAX_FAMILIES = 4
MIN_FAMILY_SHARE = 0.03
FAMILY_RESCUE_LIMIT = 100


async def _sync_registry_self_heal() -> None:
    """Make sure every configured scope has an asset row before targeting a run. Imported lazily
    so this module can be imported — and unit-tested — before a deployment's scopes registry is
    wired up."""
    from eventlex.sources.scopes import sync_registry

    pool = await get_pool()
    async with pool.acquire() as conn:
        await sync_registry(conn)


async def plan_profile(event: dict[str, Any] | None = None) -> dict[str, Any]:
    """Pick this run's targets and open the discovery run a batch runner will feed."""
    event = event or {}
    targets: list[str] = []

    try:
        await _sync_registry_self_heal()
    except Exception as e:  # noqa: BLE001 — a seeding hiccup must not cancel the run
        log.warning("registry self-heal failed", extra={"error": f"{type(e).__name__}: {e}"})

    identity = await fetch(
        """
        SELECT asset_id FROM ontology.telemetry_assets
        WHERE identity_realm IS NOT NULL AND registry_status != 'disabled'
          AND (last_verified_at IS NULL
               OR last_verified_at < now() - make_interval(days => $1))
        ORDER BY asset_id
        """,
        REPROFILE_AFTER_DAYS,
    )
    targets += [r["asset_id"] for r in identity]

    # Assets an operator or another process has explicitly asked to be profiled next.
    requested = await fetch(
        """
        SELECT asset_id FROM ontology.telemetry_assets
        WHERE profile_requested_at IS NOT NULL AND registry_status != 'disabled'
        ORDER BY profile_requested_at
        """
    )
    targets += [r["asset_id"] for r in requested if r["asset_id"] not in targets]

    # Explicit priority list, unprofiled first, then on the re-profile cadence.
    priority = await fetch(
        """
        SELECT asset_id FROM ontology.telemetry_assets
        WHERE profile_priority IS NOT NULL AND registry_status != 'disabled'
          AND selector IS NOT NULL
          AND (last_verified_at IS NULL
               OR last_verified_at < now() - make_interval(days => $1::int))
        ORDER BY (last_verified_at IS NOT NULL), profile_priority, asset_id
        LIMIT $2
        """,
        REPROFILE_AFTER_DAYS,
        PRIORITY_PER_RUN,
    )
    targets += [r["asset_id"] for r in priority if r["asset_id"] not in targets]

    dropped = max(0, len(targets) - PROFILE_MAX_ASSETS_PER_RUN)
    if dropped:
        log.warning("profile plan over cap; deferring", extra={"deferred": dropped})
    targets = targets[:PROFILE_MAX_ASSETS_PER_RUN]

    run_id = await fetchval(
        "INSERT INTO ontology.discovery_runs (run_type, status, triggered_by) "
        "VALUES ('profile', 'running', $1) RETURNING run_id",
        "on_demand" if event.get("triggered_by") == "on_demand" else "scheduled",
    )
    return {
        "run_id": str(run_id),
        "targets": [{"asset_id": a, "run_id": str(run_id)} for a in targets],
        "deferred": dropped,
    }


async def finish_run(event: dict[str, Any]) -> dict[str, Any]:
    await execute(
        "UPDATE ontology.discovery_runs SET status = 'complete', finished_at = now() "
        "WHERE run_id = $1::uuid AND status = 'running'",
        event["run_id"],
    )
    return {"run_id": event["run_id"], "status": "complete"}


def split_families(
    events: list[dict[str, Any]], family_key: str | None
) -> dict[str | None, list[dict[str, Any]]]:
    """Partition a sample by the asset's family key. Families below MIN_FAMILY_SHARE fold away;
    at most MAX_FAMILIES are kept, largest first. An asset with no family key is a single,
    None-keyed family."""
    if family_key is None:
        return {None: events}
    by_family: dict[str | None, list[dict[str, Any]]] = {}
    for ev in events:
        fam = ev.get(family_key)
        by_family.setdefault(fam if isinstance(fam, str) else None, []).append(ev)
    total = len(events)
    kept = {
        fam: evs for fam, evs in by_family.items() if fam is not None and len(evs) / total >= MIN_FAMILY_SHARE
    }
    if not kept:
        return {None: events}
    ranked = sorted(kept.items(), key=lambda kv: -len(kv[1]))[:MAX_FAMILIES]
    return dict(ranked)


async def _load_known_discriminator(asset_id: str) -> str | None:
    """The discriminator field already published on the asset, so a re-profile keeps naming the
    same field rather than rediscovering a different one that happens to score slightly higher
    this time."""
    rows = await fetch(
        "SELECT discriminator_field FROM ontology.event_bindings "
        "WHERE asset_id = $1 AND status = 'published'",
        asset_id,
    )
    fields = [r["discriminator_field"] for r in rows]
    return max(set(fields), key=fields.count) if fields else None


async def _family_shapes(
    asset: Asset,
    adapter: BaseAdapter,
    family: str | None,
    family_events: list[dict[str, Any]],
    known: str | None,
    all_events: list[dict[str, Any]],
) -> dict[str, Any] | None:
    """One family's discriminator, shape distribution and stratified top-up."""
    fam_expr = adapter.family_expr(family)
    stats = profiling.field_stats(
        family_events, ensure=(known,) if known else (), meta_prefixes=adapter.meta_prefixes
    )
    candidates = {
        p: st
        for p, st in stats.items()
        if asset.sensitivity in redactor.VALUES_ALLOWED_SENSITIVITIES or not redactor.field_name_sensitive(p)
    }
    disc = profiling.pick_discriminator(candidates, known=known)
    if not disc:
        return None

    # Shape distribution: exact server-side when the adapter can do it, sample-derived otherwise
    # (BaseAdapter.shape_counts returns None to mean "derive it from the sample instead").
    shape_counts: list[tuple[str, int]] = []
    try:
        server_counts = await asyncio.to_thread(adapter.shape_counts, asset, fam_expr, disc)
        if server_counts is not None:
            shape_counts = server_counts
    except Exception as e:  # noqa: BLE001 — fall back to the sample distribution
        log.warning("shape count query failed", extra={"error": f"{type(e).__name__}: {e}"})
    if not shape_counts:
        tally: dict[str, int] = {}
        for ev in family_events:
            v = profiling.shape_of(ev, disc)
            if v is not None:
                tally[v] = tally.get(v, 0) + 1
        shape_counts = sorted(tally.items(), key=lambda kv: -kv[1])

    by_shape: dict[str, list[dict[str, Any]]] = {}
    for ev in family_events:
        v = profiling.shape_of(ev, disc)
        if v is not None:
            by_shape.setdefault(v, []).append(ev)

    # Stratified top-up: rare shapes the head-sample missed get a targeted, bounded fetch each —
    # random sampling alone would never surface a handful of rare events hiding behind a much
    # larger common shape.
    topups = 0
    for value, _count in shape_counts[: redactor.MAX_SHAPES_IN_PROFILE]:
        if topups >= MAX_SHAPE_TOPUPS or len(by_shape.get(value, [])) >= MIN_SAMPLES_PER_SHAPE:
            continue
        if redactor.field_name_sensitive(disc):
            continue
        shape_expr = adapter.shape_expr(disc, value)
        if not shape_expr:
            continue
        expr = adapter.and_expr(fam_expr, shape_expr)
        topups += 1
        try:
            extra = await asyncio.to_thread(adapter.sample, asset, expr, SHAPE_TOPUP_LIMIT)
            by_shape.setdefault(value, []).extend(extra)
            all_events.extend(extra)
        except Exception as e:  # noqa: BLE001 — a rare-shape fetch is best-effort
            log.warning("shape top-up failed", extra={"error": f"{type(e).__name__}: {e}"})

    return {
        "family": family,
        "discriminator_field": disc,
        "shapes": [
            {
                "value": value,
                "approx_count": count,
                "samples": len(by_shape.get(value, [])),
                "stats": profiling.field_stats(by_shape.get(value, []), meta_prefixes=adapter.meta_prefixes),
            }
            for value, count in shape_counts[: redactor.MAX_SHAPES_IN_PROFILE]
        ],
    }


async def _collect_samples(
    asset: Asset, adapter: BaseAdapter
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Sample pull, family split, and per-family discriminator + shapes.

    Returns ``(events, families)`` — each family entry is ``{family, discriminator_field,
    shapes: [{value, approx_count, samples, stats}]}``.
    """
    # The base sample is time-stratified across the window so the profile reflects the whole
    # window, not the newest seconds of a firehose; targeted top-ups stay newest-N (they are
    # already filtered to one shape).
    events, _ = await asyncio.to_thread(
        adapter.sample_stratified, asset, "", max(1, SAMPLE_LIMIT // STRATIFIED_BUCKETS)
    )
    if not events:
        return [], []

    known = await _load_known_discriminator(asset.asset_id)
    families = split_families(events, asset.family_key)

    # Rare-family rescue: if the asset's published knowledge names a discriminator that no
    # sampled family carries — a rare family starved out of the head sample by a much larger one
    # — fetch that field's existence directly so published knowledge keeps its seat in the
    # profile.
    if (
        known
        and asset.family_key
        and not any(
            any(profiling.shape_of(ev, known) is not None for ev in evs[:50]) for evs in families.values()
        )
    ):
        expr = adapter.exists_expr(known)
        if expr:
            try:
                rescued = await asyncio.to_thread(adapter.sample, asset, expr, FAMILY_RESCUE_LIMIT)
                if rescued:
                    events.extend(rescued)
                    fam = rescued[0].get(asset.family_key)
                    families[fam if isinstance(fam, str) else None] = rescued
            except Exception as e:  # noqa: BLE001 — rescue is best-effort
                log.warning("family rescue failed", extra={"error": f"{type(e).__name__}: {e}"})

    out: list[dict[str, Any]] = []
    for family, fam_events in families.items():
        fam_known = (
            known
            if known and any(profiling.shape_of(ev, known) is not None for ev in fam_events[:50])
            else None
        )
        result = await _family_shapes(asset, adapter, family, fam_events, fam_known, events)
        if result:
            out.append(result)
    return events, out


async def _propose(
    asset_id: str,
    profile: dict[str, Any],
    discriminator_fields: list[str] | None,
    *,
    field_only: bool = False,
) -> dict[str, Any]:
    from eventlex.discovery import proposer

    return await proposer.propose(asset_id, profile, discriminator_fields, field_only=field_only)


async def _publish(
    asset_id: str, proposals: list[dict[str, Any]], run_id: str | None, **kw: Any
) -> dict[str, Any]:
    from eventlex.discovery import publisher

    return await publisher.write_and_publish(asset_id, proposals, run_id, **kw)


async def profile_asset(event: dict[str, Any]) -> dict[str, Any]:
    asset_id = event["asset_id"]
    run_id = event.get("run_id")
    row = await fetchrow("SELECT * FROM ontology.telemetry_assets WHERE asset_id = $1", asset_id)
    if row is None or row["registry_status"] == "disabled":
        return {"asset_id": asset_id, "skipped": "unknown or disabled asset"}
    asset = Asset.from_row(row)
    if not asset.selector:
        return {"asset_id": asset_id, "skipped": "no selector"}
    adapter = adapter_for(asset)

    events, families = await _collect_samples(asset, adapter)
    if not events:
        await execute(
            "UPDATE ontology.telemetry_assets SET last_discovery_run_id = $2::uuid, "
            "profile_requested_at = NULL, updated_at = now() WHERE asset_id = $1",
            asset_id,
            run_id,
        )
        return {"asset_id": asset_id, "events_sampled": 0, "proposals": 0}

    overall_stats = profiling.field_stats(events, meta_prefixes=adapter.meta_prefixes)
    profile_asset_view = dict(row)
    profile = redactor.compact_profile(
        asset=profile_asset_view,
        overall_stats=overall_stats,
        families=families,
        events_sampled=len(events),
    )
    discriminator_fields = sorted({f["discriminator_field"] for f in families})
    field_only = not families
    # An honest profiling note: when no field reads as an event type, say so on the asset instead
    # of guessing one. The note clears on the next profile that does find one.
    if field_only:
        await execute(
            """
            UPDATE ontology.telemetry_assets
               SET profile_notes = profile_notes || $2::jsonb, updated_at = now()
             WHERE asset_id = $1
            """,
            asset_id,
            json.dumps(
                {
                    "no_discriminator": {
                        "events_sampled": len(events),
                        "run_id": str(run_id) if run_id else None,
                        "note": "No event-type field identified — field mappings only.",
                    }
                }
            ),
        )
    else:
        await execute(
            "UPDATE ontology.telemetry_assets SET profile_notes = profile_notes - 'no_discriminator', "
            "updated_at = now() WHERE asset_id = $1 AND profile_notes ? 'no_discriminator'",
            asset_id,
        )
    proposed = await _propose(asset_id, profile, discriminator_fields, field_only=field_only)
    annotated = await validator.validate_proposals(
        asset=asset,
        families=families,
        overall_stats=overall_stats,
        event_proposals=proposed["event_bindings"],
        field_proposals=proposed["field_bindings"],
    )
    annotated += validator.class_suggestions_to_proposals(proposed["new_class_suggestions"])
    result = await _publish(asset_id, annotated, run_id)

    await execute(
        """
        UPDATE ontology.telemetry_assets SET
            last_discovery_run_id = $2::uuid,
            last_verified_at = now(),
            profile_requested_at = NULL,
            registry_status = CASE WHEN registry_status = 'discovered'
                                   THEN 'catalogued' ELSE registry_status END,
            updated_at = now()
        WHERE asset_id = $1
        """,
        asset_id,
        run_id,
    )
    if run_id:
        await execute(
            "UPDATE ontology.discovery_runs SET assets_touched = assets_touched + 1, "
            "proposals_created = proposals_created + $2 WHERE run_id = $1::uuid",
            run_id,
            result["auto_published"] + result["queued_for_review"],
        )
    return {
        "asset_id": asset_id,
        "events_sampled": len(events),
        "families": {str(f["family"]): f["discriminator_field"] for f in families},
        "shapes": sum(len(f["shapes"]) for f in families),
        **result,
    }
