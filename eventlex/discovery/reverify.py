"""Continuous re-verification — the job that keeps a published binding honest against live data.

A mapping asserted once and never re-tested rots silently as the source changes shape underneath
it. This job re-measures every PUBLISHED binding against live source data on a cadence
(identity-realm assets daily, everything else weekly, "suspect" assets daily until cleared):

  - clean -> in-place trust refresh: last_verified_at bumped, coverage_ratio set to the latest
    measurement (baseline_coverage is never touched), drift streak reset, any open drift flag
    superseded. NO proposal, NO release.
  - drift -> drift_streak += 1. The FIRST drifted sweep only puts the asset in suspect mode (daily
    re-sweeps for a few days); a reverify_drift proposal is raised at STREAK_TO_FLAG consecutive
    drifted sweeps. The binding stays published until an analyst rules (keep / retire).
  - inconclusive (thin denominator, probe timeout, unsafe value, starved feed, shifted sample
    composition) -> recorded, streak untouched, never counted as drift.

What "drift" means (eventlex.drift): today's coverage against the SAME-WEEKDAY history of
measurements (some sources vary by day of week by design — a workforce tool going quiet on
weekends should not read as a collapse), then recent history, then the publish-time baseline —
never yesterday's number. Samples are time-stratified across the window (several equal slices),
not the newest handful of events off a firehose. Field coverage is measured inside the denominator
the binding actually describes: the class's event types for class-scoped bindings, the
discriminator family for asset-wide bindings on assets with event bindings, and — for assets with
no event bindings at all — the whole sample only when its shape composition matches the previous
sweep's.
"""

from __future__ import annotations

import asyncio
import json
import os
from typing import Any

from eventlex import drift, plain, profiling, redactor
from eventlex import measurements as meas
from eventlex.core import clear_consumer_drift_marks
from eventlex.db import execute, fetch, fetchval, transaction
from eventlex.logging import get_logger
from eventlex.sources.base import STRATIFIED_BUCKETS, Asset, adapter_for
from eventlex.sources.safety import safe_query_value

log = get_logger(__name__)


def _int_env(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, default))
    except ValueError:
        return default


CADENCE_IDENTITY_DAYS = 1
CADENCE_DEFAULT_DAYS = 7
MAX_REVERIFY_ASSETS_PER_RUN = _int_env("EVENTLEX_REVERIFY_MAX_ASSETS", 12)
REVERIFY_SAMPLE = 150
MIN_FAMILY_DENOMINATOR = drift.MIN_DENOMINATOR
MAX_PROBES_PER_ASSET = 15
PROBE_WINDOW_H = 24
DRIFT_WINDOW_H = 168
VOLUME_WINDOW_H = 24

WEEKDAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")

# Re-exported for callers that key on the old location.
evaluate_field = drift.evaluate_field


def family_events(events: list[dict[str, Any]], disc_fields: set[str]) -> list[dict[str, Any]]:
    """Restrict the denominator to records carrying any published discriminator field — the
    family the bindings actually describe. This is a Python-side filter over an already-sampled
    bag of events (by discriminator-field PRESENCE), not a query-time restriction — there is no
    single family value at the asset level for an adapter's family_expr to scope to here."""
    if not disc_fields:
        return events
    return [ev for ev in events if any(profiling.shape_of(ev, f) is not None for f in disc_fields)]


def class_events(events: list[dict[str, Any]], pairs: set[tuple[str, str]]) -> list[dict[str, Any]]:
    """Events whose (discriminator_field, value) is one of `pairs` — the denominator for a
    class-scoped field binding."""
    if not pairs:
        return []
    fields = {f for f, _ in pairs}
    return [ev for ev in events if any((f, profiling.shape_of(ev, f)) in pairs for f in fields)]


async def _mark_ok(
    table: str, binding_id: Any, reverify_note: dict[str, Any], coverage: float | None = None
) -> None:
    # A binding that verifies clean supersedes any open drift flag on it — drift that healed
    # (path corrected, feed resumed) must not linger in the review queue as if still broken.
    tag = await execute(
        "UPDATE ontology.change_proposals SET status = 'superseded', "
        "resolved_at = now(), resolved_by = 'system:reverify (recovered)' "
        "WHERE target_id = $1 AND proposal_type = 'reverify_drift' "
        "AND status = 'pending_review'",
        binding_id,
    )
    if tag and not tag.endswith(" 0"):
        await _clear_consumer_drift(binding_id)
    if table == "field_bindings" and coverage is not None:
        await execute(
            f"UPDATE ontology.{table} SET last_verified_at = now(), coverage_ratio = $2, "  # noqa: S608
            f"drift_streak = 0, "
            f"evidence = evidence || jsonb_build_object('last_reverify', $3::jsonb), "
            f"updated_at = now() WHERE binding_id = $1",
            binding_id,
            coverage,
            json.dumps(reverify_note),
        )
    else:
        await execute(
            f"UPDATE ontology.{table} SET last_verified_at = now(), drift_streak = 0, "  # noqa: S608
            f"evidence = evidence || jsonb_build_object('last_reverify', $2::jsonb), "
            f"updated_at = now() WHERE binding_id = $1",
            binding_id,
            json.dumps(reverify_note),
        )


async def _consumers_pinned(binding_id: Any) -> int | None:
    """Published/pending consumer versions pinned to this binding (for the plain-language impact
    line). Best-effort: None when the query cannot be answered."""
    try:
        n = await fetchval(
            """
            SELECT count(*) FROM ontology.consumer_pins
             WHERE bindings_used @> jsonb_build_array(jsonb_build_object('binding_id', $1::text))
            """,
            str(binding_id),
        )
        return int(n or 0)
    except Exception:  # noqa: BLE001 — best-effort; never let this block a drift flag
        return None


async def _raise_drift(
    *,
    asset_id: str,
    table: str,
    binding_id: Any,
    summary: dict[str, Any],
    rationale: str,
    run_id: Any,
) -> bool:
    """One open drift proposal per binding — re-raising every sweep would spam."""
    row = await fetchval(
        """
        INSERT INTO ontology.change_proposals
            (proposal_type, asset_id, target_table, target_id, payload, rationale,
             risk_tier, validation_result, status, discovery_run_id, review_lane)
        SELECT 'reverify_drift', $1, $2, $3, $4::jsonb, $5,
               'analyst_gated', $4::jsonb, 'pending_review', $6::uuid, 'drift'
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
        json.dumps(summary, default=str),
        rationale,
        run_id,
    )
    if row:
        await _stamp_consumer_drift(binding_id)
    return bool(row)


async def _stamp_consumer_drift(binding_id: Any) -> None:
    """Consumer pins that include this binding (ontology.consumer_pins.bindings_used) get
    drift_detected_at stamped — the hook a drift banner or a recompile prompt keys on.
    Best-effort: a stamp failure must never fail the sweep that found the drift."""
    try:
        tag = await execute(
            """
            UPDATE ontology.consumer_pins
               SET drift_detected_at = now()
             WHERE drift_detected_at IS NULL
               AND bindings_used @> jsonb_build_array(jsonb_build_object('binding_id', $1::text))
            """,
            str(binding_id),
        )
        if tag and not tag.endswith(" 0"):
            log.info("drift stamped onto consumer pins", extra={"binding_id": str(binding_id), "result": tag})
    except Exception as e:  # noqa: BLE001 — best-effort; never let this block a drift flag
        log.warning(
            "consumer drift stamp skipped",
            extra={"binding_id": str(binding_id), "error": f"{type(e).__name__}: {e}"},
        )


async def _clear_consumer_drift(binding_id: Any) -> None:
    """The mirror of _stamp_consumer_drift, delegating to the exact same primitive the analyst
    verdict path uses (eventlex.core.clear_consumer_drift_marks) so a binding that heals through
    re-verification and one an analyst manually "keeps" clear drift under identical rules —
    including the guard that a clear on THIS binding must not hide a neighbour's still-open drift
    flag on the same consumer pin."""
    async with await transaction() as conn:
        await clear_consumer_drift_marks(conn, binding_id)


async def _asset_gates(
    asset: Asset,
    adapter: Any,
    events: list[dict[str, Any]],
    disc_fields: set[str],
    run_id: Any,
    weekday: int,
) -> dict[str, Any]:
    """Asset-level measurements and the two gates that can veto field drift this sweep: a starved
    feed (volume far below the same-weekday norm) and, for assets without event-binding families,
    a sample whose shape composition differs from the previous sweep's."""
    asset_id = asset.asset_id
    volume = await asyncio.to_thread(adapter.count, asset, "", VOLUME_WINDOW_H)
    vol_expected = drift.expected_value(await meas.asset_volume_history(asset_id), weekday, None)
    low_volume = drift.volume_is_low(vol_expected, volume)

    overall_stats = profiling.field_stats(events) if events else {}
    known_disc = sorted(disc_fields)[0] if disc_fields else None
    composition = drift.composition_of(
        overall_stats,
        events,
        sensitive=redactor.field_name_sensitive,
        shape_of=profiling.shape_of,
        prefer=known_disc,
    )
    previous = await meas.previous_asset_composition(asset_id)
    comp_shift = (not disc_fields) and drift.composition_shifted(previous, composition)
    await meas.record_asset_measurement(
        asset_id, volume_24h=volume, sample_size=len(events), composition=composition, run_id=run_id
    )

    if low_volume:
        await meas.note_asset(
            asset_id,
            {
                "feed_low_volume": {
                    "volume_24h": volume,
                    "expected_same_weekday": vol_expected,
                    "weekday": WEEKDAYS[weekday],
                    "run_id": str(run_id),
                }
            },
        )
    else:
        await meas.clear_asset_note(asset_id, "feed_low_volume")
    if comp_shift:
        await meas.note_asset(
            asset_id,
            {
                "composition_shift": {
                    "field": composition.get("field"),
                    "distance": round(
                        drift.js_distance(
                            (previous or {}).get("shares") or {}, composition.get("shares") or {}
                        ),
                        3,
                    ),
                    "run_id": str(run_id),
                }
            },
        )
    else:
        await meas.clear_asset_note(asset_id, "composition_shift")

    return {
        "volume_24h": volume,
        "volume_expected": vol_expected,
        "low_volume": low_volume,
        "composition_shift": comp_shift,
        "field_drift_allowed": not (low_volume or comp_shift),
    }


async def _reverify_asset(row: dict[str, Any], run_id: Any) -> dict[str, Any]:
    asset = Asset.from_row(row)
    adapter = adapter_for(asset)
    asset_id = asset.asset_id
    per_bucket = max(1, REVERIFY_SAMPLE // STRATIFIED_BUCKETS)
    weekday = meas.utc_weekday()

    event_bindings = [
        dict(r)
        for r in await fetch(
            "SELECT binding_id, discriminator_field, discriminator_value, class_key, "
            "last_verified_at, drift_streak FROM ontology.event_bindings "
            "WHERE asset_id = $1 AND status = 'published'",
            asset_id,
        )
    ]
    field_bindings = [
        dict(r)
        for r in await fetch(
            "SELECT binding_id, class_key, canonical_field, source_path, coverage_ratio, "
            "baseline_coverage, drift_streak "
            "FROM ontology.field_bindings WHERE asset_id = $1 AND status = 'published'",
            asset_id,
        )
    ]
    if not event_bindings and not field_bindings:
        return {"asset_id": asset_id, "skipped": "no published bindings"}

    events, base_method = await asyncio.to_thread(adapter.sample_stratified, asset, "", per_bucket)
    method = base_method
    disc_fields = {b["discriminator_field"] for b in event_bindings}
    gates = await _asset_gates(asset, adapter, events, disc_fields, run_id, weekday)

    # Family denominator, with a targeted rescue when the head sample is dominated by another
    # record family.
    denom = family_events(events, disc_fields)
    if disc_fields and len(denom) < MIN_FAMILY_DENOMINATOR:
        disc = sorted(disc_fields)[0]
        expr = adapter.exists_expr(disc)
        if expr:
            try:
                rescued, _ = await asyncio.to_thread(adapter.sample_stratified, asset, expr, per_bucket)
                events.extend(rescued)
                denom = family_events(events, disc_fields)
            except Exception as e:  # noqa: BLE001 — rescue is best-effort
                log.warning("reverify family rescue failed", extra={"error": f"{type(e).__name__}: {e}"})

    # (field, value) pairs per class, for class-scoped field bindings.
    class_pairs: dict[str, set[tuple[str, str]]] = {}
    for b in event_bindings:
        class_pairs.setdefault(b["class_key"], set()).add(
            (b["discriminator_field"], b["discriminator_value"])
        )

    ok = drifted = inconclusive = flagged = 0
    probes_left = MAX_PROBES_PER_ASSET
    stats_cache: dict[str, dict[str, dict[str, Any]]] = {}

    def _stats_for(key: str, den: list[dict[str, Any]], ensure: tuple[str, ...]) -> dict[str, dict[str, Any]]:
        if key not in stats_cache:
            stats_cache[key] = profiling.field_stats(den, ensure=ensure) if den else {}
        return stats_cache[key]

    ensure_paths = tuple(b["source_path"] for b in field_bindings)

    # ── Field bindings ────────────────────────────────────────────────────
    for b in field_bindings:
        if b["class_key"] and class_pairs.get(b["class_key"]):
            den = class_events(events, class_pairs[b["class_key"]])
            stats = _stats_for(f"class:{b['class_key']}", den, ensure_paths)
        else:
            den = denom
            stats = _stats_for("family", den, ensure_paths)
        measured = float((stats.get(b["source_path"]) or {}).get("coverage") or 0.0)
        denominator = len(den)
        history = await meas.binding_history("field_bindings", b["binding_id"])
        baseline = float(b["baseline_coverage"]) if b["baseline_coverage"] is not None else None
        expected, basis = drift.expected_with_basis(history, weekday, baseline)
        method = base_method
        # Rare field: a sample cannot see a field present on a sliver of events; measure presence
        # server-side over the whole window instead (bounded by the probe budget).
        if drift.is_rare(baseline, expected) and probes_left > 0 and gates["volume_24h"]:
            expr = adapter.exists_expr(b["source_path"])
            if expr:
                probes_left -= 1
                present = await asyncio.to_thread(adapter.count, asset, expr, VOLUME_WINDOW_H)
                if present is not None:
                    measured = min(1.0, present / float(gates["volume_24h"]))
                    denominator = int(gates["volume_24h"])
                    method = "count_probe_24h"
        verdict = drift.evaluate_field(expected, measured, denominator)
        veto = None
        if verdict == "drift" and not gates["field_drift_allowed"]:
            verdict = "inconclusive"
            veto = "low_volume" if gates["low_volume"] else "composition_shift"
        await meas.record_binding_measurement(
            "field_bindings",
            b["binding_id"],
            coverage=measured if denominator else None,
            denominator=denominator,
            sample_method=method,
            run_id=run_id,
        )
        if baseline is None and measured > 0:
            await meas.set_baseline_if_missing(b["binding_id"], measured)
        streak = drift.next_streak(verdict, b["drift_streak"] or 0)
        note = {
            "measured_coverage": measured,
            "expected_coverage": expected,
            "denominator": denominator,
            "weekday": WEEKDAYS[weekday],
            "sample_method": method,
            "run_id": str(run_id),
        }
        if veto:
            note["vetoed_by"] = veto
        if verdict == "ok":
            ok += 1
            await _mark_ok("field_bindings", b["binding_id"], note, coverage=measured)
        elif verdict == "drift":
            drifted += 1
            await meas.set_streak("field_bindings", b["binding_id"], streak)
            if streak == 1:
                await meas.mark_suspect(asset_id)
            if streak >= drift.STREAK_TO_FLAG:
                exp_txt = f"{expected:.0%}" if expected is not None else "n/a"
                pinned = await _consumers_pinned(b["binding_id"])
                raised = await _raise_drift(
                    asset_id=asset_id,
                    table="field_bindings",
                    binding_id=b["binding_id"],
                    summary={
                        **note,
                        "drift_streak": streak,
                        "baseline_coverage": baseline,
                        "expected_basis": basis,
                        "history": history[:6],
                        "consumers_pinned": pinned,
                        "canonical_field": b["canonical_field"],
                        "source_path": b["source_path"],
                        "plain": plain.drift_field_plain(
                            canonical_field=b["canonical_field"],
                            source_path=b["source_path"],
                            measured=measured,
                            expected=expected,
                            basis=basis,
                            weekday=WEEKDAYS[weekday],
                            denominator=denominator,
                            streak=streak,
                            consumers_pinned=pinned,
                        ),
                    },
                    rationale=(
                        f"Coverage of {b['canonical_field']} ({b['source_path']}) measured "
                        f"{measured:.0%} on a {WEEKDAYS[weekday]} vs {exp_txt} expected from "
                        f"same-weekday history (baseline at publish "
                        f"{baseline:.0%} — {streak} consecutive sweeps below the drift "
                        "threshold). The path may have moved or the feed shape changed. "
                        "Keep the mapping if this is expected; retire it if the field is gone."
                        if baseline is not None
                        else f"Coverage of {b['canonical_field']} ({b['source_path']}) measured "
                        f"{measured:.0%} on a {WEEKDAYS[weekday]} vs {exp_txt} expected — "
                        f"{streak} consecutive sweeps below the drift threshold."
                    ),
                    run_id=run_id,
                )
                flagged += int(raised)
        else:
            inconclusive += 1

    # ── Event bindings: value seen in sample → ok; else live probes 24h → 7d.
    method = base_method
    seen_counts: dict[tuple[str, str], int] = {}
    for ev in events:
        for f in disc_fields:
            v = profiling.shape_of(ev, f)
            if v is not None:
                seen_counts[(f, v)] = seen_counts.get((f, v), 0) + 1
    for b in event_bindings:
        pair = (b["discriminator_field"], b["discriminator_value"])
        share = (seen_counts.get(pair, 0) / len(events)) if events else None
        note: dict[str, Any] = {
            "run_id": str(run_id),
            "weekday": WEEKDAYS[weekday],
            "sample_method": method,
        }
        await meas.record_binding_measurement(
            "event_bindings",
            b["binding_id"],
            coverage=share,
            denominator=len(events),
            sample_method=method,
            run_id=run_id,
        )
        if seen_counts.get(pair):
            ok += 1
            note["seen_in_sample"] = seen_counts[pair]
            await _mark_ok("event_bindings", b["binding_id"], note)
            continue
        safe = safe_query_value(b["discriminator_value"])
        if not safe or probes_left <= 0:
            inconclusive += 1
            continue
        probes_left -= 1
        expr = adapter.shape_expr(b["discriminator_field"], safe)
        if not expr:
            inconclusive += 1
            continue
        count = await asyncio.to_thread(adapter.count, asset, expr, PROBE_WINDOW_H)
        if count is None:
            inconclusive += 1
            continue
        if count == 0:
            count = await asyncio.to_thread(adapter.count, asset, expr, DRIFT_WINDOW_H)
        if count is None:
            inconclusive += 1
        elif count > 0:
            ok += 1
            note["live_count"] = count
            await _mark_ok("event_bindings", b["binding_id"], note)
        else:
            drifted += 1
            streak = drift.next_streak("drift", b["drift_streak"] or 0)
            await meas.set_streak("event_bindings", b["binding_id"], streak)
            if streak == 1:
                await meas.mark_suspect(asset_id)
            if streak >= drift.STREAK_TO_FLAG:
                pinned = await _consumers_pinned(b["binding_id"])
                raised = await _raise_drift(
                    asset_id=asset_id,
                    table="event_bindings",
                    binding_id=b["binding_id"],
                    summary={
                        "discriminator_field": b["discriminator_field"],
                        "discriminator_value": b["discriminator_value"],
                        "class_key": b["class_key"],
                        "live_count_7d": 0,
                        "drift_streak": streak,
                        "weekday": WEEKDAYS[weekday],
                        "consumers_pinned": pinned,
                        "run_id": str(run_id),
                        "plain": plain.drift_event_plain(
                            discriminator_value=b["discriminator_value"],
                            class_key=b["class_key"],
                            window_h=DRIFT_WINDOW_H,
                            streak=streak,
                            consumers_pinned=pinned,
                        ),
                    },
                    rationale=(
                        f"Event type {b['discriminator_value']!r} "
                        f"({b['discriminator_field']}) returned zero events over "
                        f"{DRIFT_WINDOW_H}h in {streak} consecutive sweeps — feed gone, "
                        "renamed, or genuinely dormant. Keep the mapping if the behavior is "
                        "expected to be rare; retire it if the event type no longer exists."
                    ),
                    run_id=run_id,
                )
                flagged += int(raised)

    return {
        "asset_id": asset_id,
        "ok": ok,
        "drift": drifted,
        "flagged": flagged,
        "inconclusive": inconclusive,
        "denominator": len(denom),
        "sample": len(events),
        "volume_24h": gates["volume_24h"],
        "low_volume": gates["low_volume"],
        "composition_shift": gates["composition_shift"],
    }


async def run(event: dict[str, Any]) -> dict[str, Any]:
    run_id = await fetchval(
        "INSERT INTO ontology.discovery_runs (run_type, status, triggered_by) "
        "VALUES ('reverify', 'running', $1) RETURNING run_id",
        "on_demand" if event.get("triggered_by") == "on_demand" else "scheduled",
    )
    only = event.get("asset_id")
    assets = await fetch(
        """
        SELECT DISTINCT a.asset_id, a.source, a.scope, a.selector, a.family_key,
               a.identity_realm, a.sensitivity
        FROM ontology.telemetry_assets a
        WHERE a.registry_status != 'disabled' AND a.selector IS NOT NULL
          AND ($4::text IS NULL OR a.asset_id = $4)
          AND (
            -- Suspect mode: a first drifted sweep re-sweeps daily until cleared.
            a.reverify_suspect_until > now()
            OR $4::text IS NOT NULL
            -- ::int casts: inside a CASE both placeholders lose their type context and asyncpg
            -- sends text, which make_interval rejects.
            OR EXISTS (SELECT 1 FROM ontology.event_bindings b
                    WHERE b.asset_id = a.asset_id AND b.status = 'published'
                      AND (b.last_verified_at IS NULL OR b.last_verified_at <
                           now() - make_interval(days => CASE WHEN a.identity_realm
                             IS NOT NULL THEN $1::int ELSE $2::int END)))
            OR EXISTS (SELECT 1 FROM ontology.field_bindings b
                    WHERE b.asset_id = a.asset_id AND b.status = 'published'
                      AND (b.last_verified_at IS NULL OR b.last_verified_at <
                           now() - make_interval(days => CASE WHEN a.identity_realm
                             IS NOT NULL THEN $1::int ELSE $2::int END)))
          )
        ORDER BY a.identity_realm NULLS LAST, a.asset_id
        LIMIT $3
        """,
        CADENCE_IDENTITY_DAYS,
        CADENCE_DEFAULT_DAYS,
        MAX_REVERIFY_ASSETS_PER_RUN,
        only,
    )
    results = []
    proposals_total = 0
    for row in assets:
        try:
            r = await _reverify_asset(dict(row), run_id)
        except Exception as e:  # noqa: BLE001 — one asset must not sink the sweep
            log.warning(
                "reverify asset failed",
                extra={"reverify_asset": row["asset_id"], "error": f"{type(e).__name__}: {e}"},
            )
            r = {"asset_id": row["asset_id"], "error": f"{type(e).__name__}"}
        proposals_total += r.get("flagged", 0)
        results.append(r)

    await execute(
        "UPDATE ontology.discovery_runs SET status = 'complete', assets_touched = $2, "
        "proposals_created = $3, finished_at = now() WHERE run_id = $1",
        run_id,
        len(results),
        proposals_total,
    )
    log.info(
        "ontology reverify complete",
        extra={
            "run_id": str(run_id),
            "assets": len(results),
            "flagged": proposals_total,
            "summary": json.dumps(results, default=str)[:4000],
        },
    )
    return {"run_id": str(run_id), "assets": results}
