"""Plain-language explanations for review-queue items.

Every proposal carries a `plain` block written for a junior analyst — what we
found, why it is being proposed or flagged, whether it matters for hunting,
and a suggested decision — so the reviewer reads a conclusion, not the
model's derivation. The model's full rationale stays available behind a
"Details" fold in the UI.

Two producers share the schema:
  - the discovery proposer emits `plain` for every mapping / concept it
    proposes (LLM-written, constrained by PLAIN_SCHEMA);
  - re-verification and outcome feedback build `plain` deterministically from
    their measurements (no LLM) via the helpers here.

A separate backfill step can fill the block on proposals created before this
existed.

Vocabulary rule (enforced in the prompt, checked loosely in tests): never
"discriminator", "binding", "envelope", "shape", "family", "canonical",
"coverage ratio". Say "event type", "field", "category", "data source",
"how often the field is present".
"""

from __future__ import annotations

from typing import Any

HUNTING_VALUES = ("yes", "maybe", "no")
SUGGESTIONS = ("approve", "reject", "review", "keep", "retire")

PLAIN_SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": ["found", "why", "hunting_value", "hunting_reason", "suggested", "suggested_reason"],
    "properties": {
        "found": {
            "type": "string",
            "maxLength": 420,
            "description": "One or two plain sentences: what the data actually shows.",
        },
        "why": {
            "type": "string",
            "maxLength": 420,
            "description": "Why this mapping/category is being proposed (or why it was flagged).",
        },
        "hunting_value": {
            "type": "string",
            "enum": list(HUNTING_VALUES),
            "description": "Would a threat hunter ever want to search for this? yes / maybe / no.",
        },
        "hunting_reason": {"type": "string", "maxLength": 300},
        "suggested": {
            "type": "string",
            "enum": ["approve", "reject", "review"],
            "description": "Your recommendation for the reviewer.",
        },
        "suggested_reason": {"type": "string", "maxLength": 300},
    },
}

PLAIN_STYLE_GUIDE = (
    "PLAIN-LANGUAGE FIELDS (`plain`): write for a junior SOC analyst who has never "
    "seen this pipeline. Short sentences, concrete nouns, no internal jargon. Do NOT "
    "use the words discriminator, binding, envelope, shape, family, canonical or "
    "coverage ratio. Say 'event type', 'field', 'category', 'data source', and 'how "
    "often the field is present'. `found` states what the data shows; `why` states why "
    "this mapping or category is proposed; `hunting_value` is yes/maybe/no with a one-"
    "sentence reason about fraud or security detection; `suggested` is your honest "
    "recommendation with one sentence of justification: approve or reject whenever the facts "
    "point one way; use review only when they are genuinely balanced. A new category rated "
    "'no' for hunting value should be rejected, not reviewed."
)

_WEEKDAY_PLURAL = {
    "Mon": "Mondays",
    "Tue": "Tuesdays",
    "Wed": "Wednesdays",
    "Thu": "Thursdays",
    "Fri": "Fridays",
    "Sat": "Saturdays",
    "Sun": "Sundays",
}


def _pct(v: float | None) -> str:
    return "unknown" if v is None else f"{v * 100:.0f}%"


def _basis_text(basis: str, weekday: str) -> str:
    kind, _, n = basis.partition(":")
    if kind == "same_weekday":
        return f"the last {n} {_WEEKDAY_PLURAL.get(weekday, weekday + 's')}"
    if kind == "recent":
        return f"the last {n} nightly checks"
    if kind == "baseline":
        return "its level when the mapping was published"
    return "no earlier measurements"


def _consumers_text(consumers_pinned: int | None) -> str:
    if not consumers_pinned:
        return "No approved consumer currently depends on this mapping."
    return (
        f"{consumers_pinned} approved consumer version{'s' if consumers_pinned != 1 else ''} "
        f"{'were' if consumers_pinned != 1 else 'was'} compiled using this mapping; "
        "they may be matching less than they should."
    )


def drift_field_plain(
    *,
    canonical_field: str,
    source_path: str,
    measured: float,
    expected: float | None,
    basis: str,
    weekday: str,
    denominator: int,
    streak: int,
    consumers_pinned: int | None,
) -> dict[str, str]:
    return {
        "found": (
            f"On {weekday}, the field '{canonical_field}' (raw path {source_path}) was present in "
            f"{_pct(measured)} of {denominator:,} checked events. We expected about "
            f"{_pct(expected)}, based on {_basis_text(basis, weekday)}."
        ),
        "why": (
            f"It has been well below that level for {streak} nights in a row. This usually means "
            "the source changed how it records the field, or the mix of event types shifted."
        ),
        "hunting_value": "maybe",
        "hunting_reason": _consumers_text(consumers_pinned),
        "suggested": "review",
        "suggested_reason": (
            "Keep if this field is expected to be rare or seasonal here. Retire if the field "
            "no longer exists in this source."
        ),
    }


def drift_event_plain(
    *,
    discriminator_value: str,
    class_key: str,
    window_h: int,
    streak: int,
    consumers_pinned: int | None,
) -> dict[str, str]:
    return {
        "found": (
            f"No events of type '{discriminator_value}' were found in this source over the last "
            f"{window_h // 24} days (checked {streak} nights in a row)."
        ),
        "why": (
            f"The mapping says this event type means '{class_key.replace('_', ' ').replace('.', ': ')}', "
            "but the data no longer shows it."
        ),
        "hunting_value": "maybe",
        "hunting_reason": _consumers_text(consumers_pinned),
        "suggested": "review",
        "suggested_reason": (
            "Keep if this behaviour is genuinely rare (for example account lockouts). Retire if "
            "the event type was renamed or removed."
        ),
    }


def outcome_plain(*, consumers_using: int, total_runs: int, window_days: int) -> dict[str, str]:
    return {
        "found": (
            f"{consumers_using} consumer{'s' if consumers_using != 1 else ''} built on this mapping ran "
            f"{total_runs} times over the last {window_days} days and never matched an event."
        ),
        "why": (
            "Either the behaviour is genuinely absent right now, or the mapping points at data "
            "that never matches reality."
        ),
        "hunting_value": "maybe",
        "hunting_reason": "Consumers that never match produce no alerts — good if the behaviour is absent, bad if the mapping is wrong.",
        "suggested": "review",
        "suggested_reason": (
            "Keep if the hunted behaviour is expected to be rare. Retire if the mapping selects "
            "data that can never match."
        ),
    }


def caveat_plain(caveat: str, class_key: str) -> dict[str, str]:
    """Bootstrap-imported mappings that carried an uncertainty note."""
    return {
        "found": caveat,
        "why": f"The import mapped it to '{class_key}' but was not certain.",
        "hunting_value": "maybe",
        "hunting_reason": "Identity events are the core of account-takeover hunting; a wrong category misroutes them.",
        "suggested": "review",
        "suggested_reason": "Approve if the category is right; reject if this event type means something else.",
    }


def knowledge_plain(
    *,
    kind: str,
    subject: str,
    class_key: str | None,
    title: str,
    citation: str,
    live_count: int | None,
    coverage: float | None,
    caveat: str | None,
    risk_tier: str | None,
    rare_count: int | None = None,
    rare_window_h: int = 168,
    wide_probe_ran: bool = True,
) -> dict[str, str]:
    """Plain-language block for a CITED import — written deterministically.

    Discovery proposals need an LLM to explain themselves because a model
    invented them. An imported fact does not: we know the source of record, the
    behaviour it names, and what the live probe found. Writing this in code
    rather than spending a model call keeps the queue's explanations exactly as
    trustworthy as the citation behind them.
    """
    if kind == "event":
        found = f"{title} says the value “{subject}” on this source means {class_key}."
    else:
        found = f"{title} says {class_key or 'this source'} carries {subject}."

    why_bits = [f"Source: {citation}."]
    days = max(1, round(rare_window_h / 24))
    if live_count:
        why_bits.append(f"A live check found {live_count:,} matching events in the last 24 hours.")
    elif rare_count:
        # Rare is not absent, and rare is where the detection value usually is.
        why_bits.append(
            f"This is RARE but real: nothing in the last 24 hours, and {rare_count:,} "
            f"events over {days} days."
        )
    elif live_count is not None and not wide_probe_ran:
        why_bits.append(
            "Nothing matched in the last 24 hours and the wider check did not"
            " complete, so we do not yet know whether this value appears in our"
            " data at all."
        )
    elif live_count is not None:
        expected_quiet = risk_tier in ("critical", "high")
        why_bits.append(
            f"A live check found NO matching events in {days} days."
            + (
                " For a behaviour this serious, silence is often the healthy state —"
                " nobody has done it. The thing to confirm is that the value is"
                " spelled the way our feed spells it, not that the behaviour"
                " happens."
                if expected_quiet
                else " It may be renamed, or not in our pipeline at all."
            )
        )
    if coverage is not None:
        why_bits.append(f"The field was present on {coverage * 100:.0f}% of sampled events.")
    if caveat:
        why_bits.append(f"Caveat: {caveat}")

    if risk_tier in ("critical", "high"):
        hv, hr = (
            "yes",
            (
                f"The organisation's risk catalog ranks this behaviour {risk_tier} — it is "
                "the kind of activity hunts are written for."
                + (
                    " Rare is expected here: this is a behaviour you want bound BEFORE it happens."
                    if rare_count
                    else ""
                )
            ),
        )
    elif rare_count:
        hv, hr = (
            "yes",
            (
                "Rare, but that is the point — an event nobody triggers daily is still worth "
                "naming, and a hunt cannot match what the ontology cannot name."
            ),
        )
    elif live_count == 0:
        hv, hr = (
            "maybe",
            (
                "The behaviour matters, but nothing matched in the last day — confirm the "
                "value still exists before a consumer depends on it."
            ),
        )
    else:
        hv, hr = "yes", "It gives hunts a verified way to name this behaviour on this source."

    if rare_count:
        sug, sr = (
            "approve",
            (
                f"Confirmed present in our own data ({rare_count:,} events over {days} days) — "
                "the 24-hour window simply did not catch it."
            ),
        )
    elif live_count == 0 and not wide_probe_ran:
        sug, sr = "review", ("Re-run the import to get a conclusive check before ruling on this one.")
    elif live_count == 0 and risk_tier in ("critical", "high"):
        sug, sr = (
            "review",
            (
                f"Nothing matched in {days} days, which for this behaviour may simply mean it "
                "has not happened. Approve once you have confirmed the value name against the "
                "feed — you want this bound BEFORE it fires, not after."
            ),
        )
    elif live_count == 0:
        sug, sr = (
            "review",
            (
                f"Nothing matched in {days} days. Check the value is spelled the way our feed "
                "spells it before approving."
            ),
        )
    elif caveat:
        sug, sr = "review", "Read the caveat first — it changes how this may be used."
    else:
        sug, sr = "approve", "The mapping comes from a cited source of record and matched live data."

    return {
        "found": found,
        "why": " ".join(why_bits),
        "hunting_value": hv,
        "hunting_reason": hr,
        "suggested": sug,
        "suggested_reason": sr,
    }


def normalize_plain(block: dict[str, str], proposal_type: str | None) -> dict[str, str]:
    """Deterministic corrections to a model-written block. Today one rule: a
    NEW CATEGORY the model itself rates "no" for hunting value must not be
    suggested as "review" — nothing a hunter would never search for belongs in
    the catalog, so the honest suggestion is reject. Mappings are left alone:
    low hunting value is not a reason to remove a live mapping."""
    out = dict(block)
    if (
        proposal_type == "new_event_class"
        and out.get("hunting_value") == "no"
        and out.get("suggested") == "review"
    ):
        out["suggested"] = "reject"
        out["suggested_reason"] = (
            "Not useful for hunting, so it should not become a catalog category. "
            + (out.get("suggested_reason") or "")
        ).strip()
    return out


def is_plain(obj: Any) -> bool:
    """Loose validity check for a plain block (schema-shaped, non-empty)."""
    if not isinstance(obj, dict):
        return False
    if not all(isinstance(obj.get(k), str) and obj.get(k) for k in ("found", "why")):
        return False
    return obj.get("hunting_value") in HUNTING_VALUES and obj.get("suggested") in SUGGESTIONS


# ── backfill helpers (pure) ──────────────────────────────────────────────────

EMIT_PLAIN_TOOL: dict[str, Any] = {
    "name": "emit_plain_language",
    "description": "Plain-language explanations for review-queue items, one per proposal_id.",
    "input_schema": {
        "type": "object",
        "required": ["items"],
        "properties": {
            "items": {
                "type": "array",
                "items": {
                    "type": "object",
                    "required": ["proposal_id", "plain"],
                    "properties": {
                        "proposal_id": {"type": "string"},
                        "plain": PLAIN_SCHEMA,
                    },
                },
            }
        },
    },
}

BACKFILL_SYSTEM_PROMPT = (
    "You explain security-data mapping proposals to junior SOC analysts. For each item "
    "you receive the proposal's facts and the original technical rationale. Rewrite each "
    "into the `plain` fields via the emit_plain_language tool. Be faithful to the facts; "
    "do not invent measurements. " + PLAIN_STYLE_GUIDE
)


def describe_for_backfill(row: dict[str, Any]) -> dict[str, Any]:
    """Compact, LLM-facing description of one proposal row (no raw event data)."""
    payload = row.get("payload") or {}
    vr = row.get("validation_result") or {}
    checks = vr.get("checks") or {}
    ptype = row.get("proposal_type")
    facts: dict[str, Any] = {
        "proposal_id": str(row.get("proposal_id")),
        "kind": ptype,
        "data_source": row.get("asset_id"),
        "status": row.get("status"),
    }
    if ptype in ("new_event_binding", "update_event_binding"):
        facts.update(
            {
                "raw_event_type_value": payload.get("discriminator_value"),
                "event_type_field": payload.get("discriminator_field"),
                "proposed_category": payload.get("class_key"),
                "model_confidence": payload.get("confidence"),
                "seen_in_samples": checks.get("grounded"),
                "live_events_24h": checks.get("live_count_24h"),
            }
        )
    elif ptype in ("new_field_binding", "update_field_binding"):
        facts.update(
            {
                "field_role": payload.get("canonical_field"),
                "raw_path": payload.get("source_path"),
                "value_format": payload.get("value_format"),
                "present_in_share_of_events": payload.get("coverage_ratio"),
                "model_confidence": payload.get("confidence"),
                "conflicts_with_published_path": (checks.get("conflict") or {}).get("published_path"),
            }
        )
    elif ptype == "new_event_class":
        facts.update(
            {
                "proposed_category_key": payload.get("class_key"),
                "category_group": payload.get("category"),
                "description": payload.get("description"),
                "raw_event_types_it_would_cover": len(payload.get("matching_discriminator_values") or []),
            }
        )
    facts["technical_rationale"] = (row.get("rationale") or "")[:1200]
    if row.get("status") == "auto_published":
        facts["note"] = (
            "already live: published automatically because every check passed with high confidence"
        )
    return facts


def chunk(items: list[Any], size: int) -> list[list[Any]]:
    return [items[i : i + size] for i in range(0, len(items), size)]


def merge_llm_plain(rows: list[dict[str, Any]], llm_items: Any) -> dict[str, dict[str, str]]:
    """{proposal_id: plain} for items that match a requested row and validate;
    unknown ids and malformed blocks are dropped silently."""
    types = {str(r.get("proposal_id")): r.get("proposal_type") for r in rows}
    out: dict[str, dict[str, str]] = {}
    for item in llm_items or []:
        if not isinstance(item, dict):
            continue
        pid = str(item.get("proposal_id") or "")
        plain = item.get("plain")
        if pid in types and is_plain(plain):
            out[pid] = normalize_plain({k: plain[k] for k in PLAIN_SCHEMA["required"]}, types[pid])
    return out
