"""Sample redaction — what the proposer LLM is allowed to see. Pure, no I/O.

Fail-closed content guard (distinct from ``eventlex.logging``'s fail-closed
LOGGING guard): raw sampled events never reach a prompt. The LLM gets a
compact profile of field names, types, and coverage; example VALUES are
included only when every gate passes:

  - asset sensitivity is low or medium (census-discovered assets default
    'high' until an admin vets them — their profiles are structural only);
  - the field is enum-like (bounded distinct set, short values);
  - the field NAME doesn't look identity-bearing;
  - each VALUE doesn't look identity-bearing (emails, IPs, long digit runs
    masked individually regardless of the field name).

Deliberately stricter than a blocklist has to be: full-crawl discovery means
unvetted indexes, so the default assumption is "this value is somebody's PII".
"""

from __future__ import annotations

import re
from typing import Any

VALUES_ALLOWED_SENSITIVITIES = ("low", "medium")
ENUM_MAX_DISTINCT = 30
ENUM_MAX_VALUE_LEN = 64
MAX_SHAPES_IN_PROFILE = 20
MAX_FIELDS_PER_SHAPE = 40

_SENSITIVE_NAME_RE = re.compile(
    r"(?i)(user|actor|target|email|mail|phone|addr|ssn|card|token|secret|"
    r"passw|credential|cookie|session|display|account|guid|owner|principal)"
)
_IP_FIELD_RE = re.compile(r"(?i)(^|[._\[])ip([._\[\]]|$|address)")
_EMAIL_VALUE_RE = re.compile(r"@")
_IP_VALUE_RE = re.compile(r"^\d{1,3}(\.\d{1,3}){3}$")
_DIGIT_RUN_RE = re.compile(r"\d{8,}")
_SAFE_VALUE_RE = re.compile(r"^[\w.\-:/ ]{1,64}$")


def field_name_sensitive(path: str) -> bool:
    return bool(_SENSITIVE_NAME_RE.search(path) or _IP_FIELD_RE.search(path))


def value_safe(value: str) -> bool:
    return bool(
        len(value) <= ENUM_MAX_VALUE_LEN
        and _SAFE_VALUE_RE.match(value)
        and not _EMAIL_VALUE_RE.search(value)
        and not _IP_VALUE_RE.match(value)
        and not _DIGIT_RUN_RE.search(value)
    )


def redact_field(path: str, st: dict[str, Any], sensitivity: str) -> dict[str, Any]:
    """One field's LLM-facing view: type + coverage always; values only past
    every gate."""
    out: dict[str, Any] = {
        "type": st["type"],
        "coverage": st["coverage"],
        "distinct": st["distinct"],
    }
    enum_like = (
        isinstance(st["distinct"], int)
        and st["distinct"] <= ENUM_MAX_DISTINCT
        and not st.get("high_cardinality")
    )
    if sensitivity in VALUES_ALLOWED_SENSITIVITIES and enum_like and not field_name_sensitive(path):
        shown = [v for v in st.get("values", []) if value_safe(v)]
        if shown:
            out["values"] = shown[:ENUM_MAX_DISTINCT]
            if len(shown) < len(st.get("values", [])):
                out["values_masked"] = len(st["values"]) - len(shown)
    return out


def compact_profile(
    *,
    asset: dict[str, Any],
    overall_stats: dict[str, dict[str, Any]],
    families: list[dict[str, Any]],
    events_sampled: int,
) -> dict[str, Any]:
    """The complete LLM-facing profile document. `families` entries:
    {family, discriminator_field, shapes: [{value, approx_count, samples,
    stats}]} — a scope may carry several record families (e.g. Splunk
    sourcetypes), each with its own discriminator."""
    sensitivity = asset.get("sensitivity") or "high"
    profile: dict[str, Any] = {
        "asset_id": asset["asset_id"],
        "source": asset["source"],
        "scope": asset["scope"],
        "selector": asset.get("required_prefix"),
        "identity_realm": asset.get("identity_realm"),
        "sensitivity": sensitivity,
        "window_hours": 24,
        "events_sampled": events_sampled,
        "record_families": [],
        "common_fields": {
            path: redact_field(path, st, sensitivity)
            for path, st in list(overall_stats.items())[:MAX_FIELDS_PER_SHAPE]
        },
    }
    for fam in families:
        entry: dict[str, Any] = {
            "family": fam.get("family"),
            "discriminator_field": fam["discriminator_field"],
            "event_shapes": [],
        }
        for shape in fam.get("shapes", [])[:MAX_SHAPES_IN_PROFILE]:
            entry["event_shapes"].append(
                {
                    "value": shape["value"],
                    "approx_count_24h": shape.get("approx_count"),
                    "samples_profiled": shape.get("samples", 0),
                    "fields": {
                        path: redact_field(path, st, sensitivity)
                        for path, st in list(shape.get("stats", {}).items())[:MAX_FIELDS_PER_SHAPE]
                    },
                }
            )
        profile["record_families"].append(entry)
    return profile
